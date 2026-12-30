"""v2 命令入口接入与请求形态测试。"""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

# 复用现有宿主 stub 与命令插件装配。
from tests.test_limit_admission import (
    _command_class,
    _config,
    _Event,
    _Limiter,
    _run_quick,
)
from tl.core.errors import CoreError
from tl.core.results import GenerationResult
from tl.core.stack import build_generation_stack
from tl.core.states import JobState
from tl.generation_errors import IMAGE_FILE_MISSING_MESSAGE, api_failure_message
from tl.generation_tracker import GenerationTracker
from tl.image_generator import ImageGenerator, V2Submission
from tl.reference_image import REFERENCE_IMAGE_CACHE_DIR
from tl.v2_bridge import v2_failure_text
from tl.v2_tracking import TrackerProjection

# ===== 命令入口 v2 行为 =====


class _FakeV2Service:
    # 镜像 JobScheduler.result_wait_timeout 的默认公式（observer_timeout=120）。
    OBSERVER_TIMEOUT = 120.0

    def __init__(
        self,
        *,
        state=JobState.SUCCEEDED,
        result=None,
        wait_error=None,
        prepare_error=None,
        submit_error=None,
    ):
        self.state = state
        self.result = result
        self.wait_error = wait_error
        self.prepare_error = prepare_error
        self.submit_error = submit_error
        self.calls: list[tuple] = []

    def result_wait_timeout(self, deadline_seconds):
        return deadline_seconds + 1.0 + 2 * self.OBSERVER_TIMEOUT + 10

    async def prepare_references(self, references, *, requester):
        if self.prepare_error is not None:
            raise self.prepare_error
        self.calls.append(("prepare", tuple(references)))
        return tuple(references)

    async def submit(self, request, *, admission=None):
        if self.submit_error is not None:
            raise self.submit_error
        self.calls.append(("submit", request.prompt, dict(admission or {})))
        return SimpleNamespace(job_id="job-v2-1")

    async def wait(self, job_id, timeout=None):
        self.calls.append(("wait", job_id, timeout))
        if self.wait_error is not None:
            raise self.wait_error
        return SimpleNamespace(state=self.state, result=self.result)

    async def cancel(self, job_id):
        self.calls.append(("cancel", job_id))


def _wire_sender(plugin):
    sent = []

    async def send_results(**kwargs):
        sent.append(kwargs)

    async def duration(*args, **kwargs):
        if False:
            yield None

    async def archive_images(urls, paths, **kwargs):
        return []

    plugin.message_sender = SimpleNamespace(
        send_results_with_stream_retry=send_results, send_api_duration=duration
    )
    plugin.web_studio_service = SimpleNamespace(archive_images=archive_images)
    plugin.generation_tracker = SimpleNamespace(
        begin=AsyncMock(return_value={"job_id": "job-q"}),
        complete=AsyncMock(),
        update=AsyncMock(),
        fail=AsyncMock(),
    )
    return sent


@pytest.mark.asyncio
async def test_quick_generate_v2_skips_entry_tracker_writes(command_plugin):
    plugin = command_plugin
    service = _FakeV2Service(
        result=GenerationResult(
            artifacts=("https://img.test/a.png",),
            text="ok",
            provider="legacy",
            model="auto",
        )
    )
    plugin._ensure_v2_service = lambda: service
    sent = _wire_sender(plugin)

    outputs = await _run_quick(plugin)

    assert "🎨 使用手办化模式生成图像..." in outputs
    assert sent and sent[0]["image_urls"] == ["https://img.test/a.png"]
    # 投影负责历史：入口不再 begin/complete/fail/update。
    plugin.generation_tracker.begin.assert_not_awaited()
    plugin.generation_tracker.complete.assert_not_awaited()
    plugin.generation_tracker.fail.assert_not_awaited()
    plugin.generation_tracker.update.assert_not_awaited()
    # 旧客户端不再被入口直接调用。
    plugin.api_client.generate_image.assert_not_awaited()


@pytest.mark.asyncio
async def test_quick_generate_v2_failure_message_matches_legacy_wording(
    command_plugin,
):
    plugin = command_plugin
    service = _FakeV2Service(state=JobState.FAILED)
    service.result = None

    # wait 返回的 JobResult 形态带 error_code。
    async def wait(job_id, timeout=None):
        return SimpleNamespace(
            state=JobState.FAILED,
            result=None,
            error_code="provider_http_429",
            error_message="限流",
        )

    service.wait = wait
    plugin._ensure_v2_service = lambda: service
    _wire_sender(plugin)

    outputs = await _run_quick(plugin)

    expected = api_failure_message(
        message="限流", status_code=429, error_type=None, total_timeout=120
    )
    assert expected in outputs


def _two_phase_generator(handle=None, **submission):
    """submit_v2 / wait_v2 / generate_image_core 的探针；wait 总是失败以截断后续流程。"""

    return SimpleNamespace(
        submit_v2=AsyncMock(return_value=V2Submission(handle=handle, **submission)),
        wait_v2=AsyncMock(return_value=(False, "wait failed")),
        keyword_reference_paths=lambda *_: [],
        get_request_stats=lambda: {},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "args"), [("quick_sticker", ("draw",)), ("change_style", ("ink",))]
)
async def test_sticker_and_style_submit_then_wait_through_v2(
    command_plugin, name, args
):
    plugin = command_plugin
    plugin.cfg.enable_sticker_split = True
    sentinel = object()
    handle = SimpleNamespace(job_id="job-v2-1")
    plugin._ensure_v2_service = lambda: sentinel
    plugin.image_generator = _two_phase_generator(handle=handle)
    event = _Event()
    event.message_str = ""
    outputs = [result async for result in getattr(plugin, name)(event, *args)]
    generator = plugin.image_generator
    kwargs = generator.submit_v2.await_args.kwargs
    assert kwargs["v2_service"] is sentinel
    # 额度由调度器在 submit 内扣：入口只传准入上下文和 quota 元数据。
    assert kwargs["admission"] == {"event": event}
    assert kwargs["quota"] == {"cost": 1}
    wait_kwargs = generator.wait_v2.await_args.kwargs
    assert wait_kwargs["v2_service"] is sentinel
    assert wait_kwargs["handle"] is handle
    assert "wait failed" in outputs
    assert plugin.rate_limiter.calls == []


# ===== ImageGenerator v2 分支 =====


def _make_generator(api_client=None):
    return ImageGenerator(
        context=None,
        api_client=api_client if api_client is not None else object(),
        filter_valid_fn=lambda images, source: images or [],
    )


@pytest.mark.asyncio
async def test_image_generator_v2_success_returns_split_artifacts():
    result = GenerationResult(
        artifacts=("https://img.test/a.png", __file__),
        text="ok",
        provider="legacy",
        model="auto",
        candidate_id="cand-1",
        stats={"retry_count": 2, "successful_model_alias": "别名"},
    )
    service = _FakeV2Service(result=result)
    generator = _make_generator()

    success, data = await generator.generate_image_core(
        event=SimpleNamespace(unified_msg_origin="u"),
        prompt="draw",
        reference_images=["data:image/png;base64,xx"],
        avatar_reference=[],
        v2_service=service,
    )

    assert success is True
    urls, paths, text, thought = data
    assert urls == ["https://img.test/a.png"]
    assert paths == [__file__]
    assert text == "ok"
    assert thought is None
    stats = generator.get_request_stats()
    assert stats["successful_provider"] == "legacy"
    assert stats["successful_model"] == "auto"
    assert stats["successful_candidate_id"] == "cand-1"
    assert stats["retry_count"] == 2
    assert stats["successful_model_alias"] == "别名"
    # 等待上限取调度器的 result_wait_timeout（含观察者钩子时间）。
    submit_timeout = [call[2] for call in service.calls if call[0] == "wait"][0]
    assert submit_timeout == service.result_wait_timeout(generator.total_timeout)


async def _save_inline_image(_data, image_format="png"):
    path = Path(__file__).with_suffix(f".inline.{image_format}")
    path.write_bytes(b"saved")
    return str(path)


@pytest.mark.asyncio
async def test_image_generator_v2_saves_inline_base64_artifact(monkeypatch):
    import base64

    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\ninline").decode()
    monkeypatch.setattr("tl.image_outputs.save_base64_image", _save_inline_image)
    result = GenerationResult(
        artifacts=(f"data:image/png;base64,{png_b64}",),
        text=None,
        provider="legacy",
        model="auto",
    )
    generator = _make_generator()
    success, data = await generator.generate_image_core(
        event=SimpleNamespace(unified_msg_origin="u"),
        prompt="draw",
        reference_images=[],
        avatar_reference=[],
        v2_service=_FakeV2Service(result=result),
    )

    assert success is True
    urls, paths, _text, _thought = data
    assert len(paths) == 1
    assert paths[0].endswith(".png")
    assert urls == []


@pytest.mark.asyncio
async def test_image_generator_v2_failure_uses_shared_wording():
    async def wait(job_id, timeout=None):
        return SimpleNamespace(
            state=JobState.FAILED,
            result=None,
            error_code="provider_network",
            error_message="网络异常",
        )

    service = _FakeV2Service()
    service.wait = wait
    generator = _make_generator()

    success, message = await generator.generate_image_core(
        event=SimpleNamespace(unified_msg_origin="u"),
        prompt="draw",
        reference_images=[],
        avatar_reference=[],
        v2_service=service,
    )

    assert success is False
    assert message == api_failure_message(
        message="网络异常", status_code=None, error_type="network", total_timeout=120
    )


@pytest.mark.asyncio
async def test_image_generator_v2_cancel_shields_job_cancel():
    service = _FakeV2Service()
    service.wait_error = asyncio.CancelledError()
    generator = _make_generator()

    with pytest.raises(asyncio.CancelledError):
        await generator.generate_image_core(
            event=SimpleNamespace(unified_msg_origin="u"),
            prompt="draw",
            reference_images=[],
            avatar_reference=[],
            v2_service=service,
        )

    # 调用方取消时先取消 Job 再抛出。
    assert ("cancel", "job-v2-1") in service.calls


@pytest.mark.asyncio
async def test_image_generator_without_v2_service_reports_unavailable():
    generator = ImageGenerator(context=None, api_client=object())
    success, message = await generator.generate_image_core(
        event=None, prompt="draw", reference_images=[], avatar_reference=[]
    )
    assert success is False
    assert message == "❌ 生成服务尚未初始化"


# ===== legacy 与 v2 请求形态对比 =====


def _png_data_uri() -> str:
    buffer = BytesIO()
    Image.new("RGB", (8, 8), (9, 8, 7)).save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


class _ConfigRecordingClient:
    def __init__(self):
        self.configs = []

    async def generate_image(self, config, **kwargs):
        self.configs.append(config)
        return (["https://img.test/out.png"], [], "ok", None)


def _assert_config_shape(
    config,
    *,
    prompt,
    resolution=None,
    aspect_ratio=None,
    requested_provider=None,
    requested_model=None,
):
    assert config.prompt == prompt
    assert config.resolution == resolution
    assert config.aspect_ratio == aspect_ratio
    assert config.suppress_resolution is False
    assert config.requested_provider == requested_provider
    assert config.requested_model == requested_model
    assert config.enable_smart_retry is True
    assert config.image_input_mode == "force_base64"
    assert config.image_count == 1


def _assert_reference_bytes(config, data_uri):
    """v2 把内联参考图落盘为文件路径，字节必须与入口 data URI 一致。"""
    (reference,) = config.reference_images
    assert not reference.startswith("data:")
    assert Path(reference).is_file()
    assert base64.b64decode(data_uri.split(",", 1)[1]) == Path(reference).read_bytes()


def _make_plugin():
    """与 test_limit_admission.command_plugin 同款装配的独立实例。"""

    plugin = _command_class()()
    plugin.cfg = _config()
    plugin.cfg.preserve_reference_image_size = False
    plugin.cfg.enable_smart_retry = True
    plugin.cfg.enable_sticker_split = False
    plugin.cfg.sticker_grid_rows = plugin.cfg.sticker_grid_cols = 4
    plugin.cfg.quick_mode_overrides = {}
    plugin.rate_limiter = _Limiter()
    plugin.api_client = SimpleNamespace(
        generate_image=AsyncMock(side_effect=RuntimeError("provider failed"))
    )
    plugin._ensure_api_client = lambda: plugin.api_client is not None
    plugin.avatar_handler = SimpleNamespace(
        should_use_avatar=AsyncMock(return_value=False),
        should_use_avatar_for_prompt=AsyncMock(return_value=False),
    )
    plugin.image_handler = SimpleNamespace(
        fetch_images_from_event=AsyncMock(return_value=(["ref.png"], [])),
        filter_valid_reference_images=lambda values, **kwargs: list(values),
    )
    plugin.image_generator = SimpleNamespace(get_request_stats=lambda: {})
    plugin.generation_tracker = SimpleNamespace(
        begin=AsyncMock(return_value={"job_id": "job-q"}),
        complete=AsyncMock(),
        update=AsyncMock(),
        fail=AsyncMock(),
    )

    async def duration(*args, **kwargs):
        if False:
            yield None

    plugin.message_sender = SimpleNamespace(send_api_duration=duration)
    return plugin


@pytest.fixture
def command_plugin():
    return _make_plugin()


@pytest.mark.asyncio
async def test_quick_command_request_shape(tmp_path):
    data_uri = _png_data_uri()
    client = _ConfigRecordingClient()
    service = build_generation_stack(
        client,
        [{"provider": "legacy", "model": "auto"}],
        tmp_path / "store",
        (REFERENCE_IMAGE_CACHE_DIR,),
    )
    plugin = _make_plugin()
    plugin._ensure_v2_service = lambda: service
    plugin.api_client = SimpleNamespace(generate_image=client.generate_image)
    plugin._ensure_api_client = lambda: True
    plugin.image_handler = SimpleNamespace(
        fetch_images_from_event=AsyncMock(return_value=([data_uri], [])),
        filter_valid_reference_images=lambda values, **kwargs: list(values),
    )
    _wire_sender(plugin)
    try:
        await _run_quick(plugin)
        assert len(client.configs) == 1
        config = client.configs[0]
        _assert_config_shape(config, prompt="draw", resolution="2K", aspect_ratio="3:2")
        _assert_reference_bytes(config, data_uri)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_sticker_generate_core_request_shape(tmp_path):
    data_uri = _png_data_uri()
    client = _ConfigRecordingClient()
    service = build_generation_stack(
        client,
        [{"provider": "legacy", "model": "auto"}],
        tmp_path / "store",
        (REFERENCE_IMAGE_CACHE_DIR,),
    )
    generator = ImageGenerator(
        context=None,
        api_client=client,
        filter_valid_fn=lambda images, source: images or [],
    )
    try:
        success, data = await generator.generate_image_core(
            event=None,
            prompt="表情包网格",
            reference_images=[data_uri],
            avatar_reference=[],
            v2_service=service,
        )
        assert success is True
        assert data[0] == ["https://img.test/out.png"]
        config = client.configs[0]
        _assert_config_shape(config, prompt="表情包网格")
        _assert_reference_bytes(config, data_uri)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_quick_generate_v2_cancel_shields_job_cancel(command_plugin):
    plugin = command_plugin
    service = _FakeV2Service()
    service.wait_error = asyncio.CancelledError()
    plugin._ensure_v2_service = lambda: service
    _wire_sender(plugin)
    event = _Event()
    event.message_str = ""

    with pytest.raises(asyncio.CancelledError):
        async for _ in plugin._quick_generate_image(event, "draw"):
            pass

    # 等待期被取消：先取消 Job 再抛出；tracker 由投影负责，入口不写。
    assert ("cancel", "job-v2-1") in service.calls
    plugin.generation_tracker.update.assert_not_awaited()


@pytest.mark.asyncio
async def test_image_generator_v2_prepare_core_error_returns_shared_wording():
    """prepare_references 抛 CoreError：不外抛，按错误码给旧路径同措辞提示。"""

    service = _FakeV2Service(
        prepare_error=CoreError(
            "参考图过大", code="reference_too_large", retryable=False
        )
    )
    generator = _make_generator()

    success, message = await generator.generate_image_core(
        event=SimpleNamespace(unified_msg_origin="u"),
        prompt="draw",
        reference_images=["data:image/png;base64,xx"],
        avatar_reference=[],
        v2_service=service,
    )

    assert success is False
    assert message == v2_failure_text(
        "reference_too_large", "参考图过大", total_timeout=120
    )
    # 提交未发生，也没有可取消的 Job。
    assert ("cancel", "job-v2-1") not in service.calls


@pytest.mark.asyncio
async def test_image_generator_v2_wait_timeout_cancels_job_and_times_out():
    """wait 超时：先取消 Job，再返回旧路径同款超时提示。"""

    service = _FakeV2Service(wait_error=asyncio.TimeoutError())
    generator = _make_generator()

    success, message = await generator.generate_image_core(
        event=SimpleNamespace(unified_msg_origin="u"),
        prompt="draw",
        reference_images=[],
        avatar_reference=[],
        v2_service=service,
    )

    assert success is False
    assert message == api_failure_message(
        message="生成等待超时",
        status_code=None,
        error_type="timeout",
        total_timeout=120,
    )
    assert ("cancel", "job-v2-1") in service.calls


@pytest.mark.asyncio
async def test_image_generator_v2_wait_unknown_error_cancels_job():
    """wait 未知异常：先取消 Job，再按旧路径措辞返回，不外抛。"""

    service = _FakeV2Service(wait_error=ValueError("boom"))
    generator = _make_generator()

    success, message = await generator.generate_image_core(
        event=SimpleNamespace(unified_msg_origin="u"),
        prompt="draw",
        reference_images=[],
        avatar_reference=[],
        v2_service=service,
    )

    assert success is False
    assert message == "❌ 生成图像时发生错误: boom"
    assert ("cancel", "job-v2-1") in service.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "model", "expected_mode"),
    [
        ("gemini", "gemini-2.5-flash-image", "provider_model_retry"),
        ("gemini", None, "provider_retry"),
        (None, "gpt-image-2", "model_polling"),
        (None, None, "full_polling"),
    ],
)
async def test_image_generator_v2_routing_mode_follows_request(
    provider, model, expected_mode
):
    """routing_mode 与旧客户端同函数计算，不写死 full_polling。"""

    service = _FakeV2Service(
        result=GenerationResult(artifacts=("https://img.test/a.png",), text="ok")
    )
    generator = _make_generator()

    success, _ = await generator.generate_image_core(
        event=SimpleNamespace(unified_msg_origin="u"),
        prompt="draw",
        reference_images=[],
        avatar_reference=[],
        requested_provider=provider,
        requested_model=model,
        v2_service=service,
    )

    assert success is True
    assert generator.get_request_stats()["routing_mode"] == expected_mode


@pytest.mark.asyncio
async def test_quick_generate_v2_wait_timeout_yields_message_and_cancels(
    command_plugin,
):
    plugin = command_plugin
    service = _FakeV2Service(wait_error=asyncio.TimeoutError())
    plugin._ensure_v2_service = lambda: service
    _wire_sender(plugin)
    event = _Event()
    event.message_str = ""

    outputs = await _run_quick(plugin)

    expected = api_failure_message(
        message="生成等待超时",
        status_code=None,
        error_type="timeout",
        total_timeout=120,
    )
    assert expected in outputs
    assert ("cancel", "job-v2-1") in service.calls
    # 超时后直接结束，不再发送结果。
    plugin.generation_tracker.complete.assert_not_awaited()


class _TextOnlyClient:
    """供应商只返回文本、没有任何图片 URL/路径。"""

    def __init__(self, text="只有文本"):
        self.text = text
        self.configs = []

    async def generate_image(self, config, **kwargs):
        self.configs.append(config)
        return [], [], self.text, None


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["只有文本", None])
async def test_core_path_text_only_result_fails(tmp_path, text):
    event = SimpleNamespace(unified_msg_origin="platform:FriendMessage:user-1")
    tracker = GenerationTracker(tmp_path / "v2", 30)
    client = _TextOnlyClient(text)

    async def archive_nothing(urls, paths, **kwargs):
        return []

    service = build_generation_stack(
        client,
        [{"provider": "legacy", "model": "auto"}],
        tmp_path / "store",
        (REFERENCE_IMAGE_CACHE_DIR,),
        observers=[TrackerProjection(tracker, archive_nothing)],
    )
    try:
        generator = ImageGenerator(
            context=None,
            api_client=client,
            filter_valid_fn=lambda images, source: images or [],
        )
        result = await generator.generate_image_core(
            event=event,
            prompt="draw",
            reference_images=[],
            avatar_reference=[],
            v2_service=service,
        )

        # 入口声明 require_images：没有图片就是失败且不可重试。
        assert result == (False, IMAGE_FILE_MISSING_MESSAGE)
        (job,) = await service._scheduler.store.list_jobs()
        assert job.state is JobState.FAILED
        assert job.error_code == "provider_no_image"
        assert job.request.metadata["require_images"] is True
        assert len(client.configs) == 1
        (record,) = tracker.records_snapshot()
        assert record["status"] == "failed"
        assert record["requester"]["umo"] == event.unified_msg_origin
        assert record["error"] == "供应商未返回图片"
        assert record["generated_images"] == 0 and record["images"] == []
    finally:
        await service.close()
        await tracker.close()


@pytest.mark.asyncio
async def test_quick_command_path_keeps_text_only_result_as_success(tmp_path):
    client = _TextOnlyClient("仅文本")
    service = build_generation_stack(
        client,
        [{"provider": "legacy", "model": "auto"}],
        tmp_path / "store",
        (REFERENCE_IMAGE_CACHE_DIR,),
    )
    plugin = _make_plugin()
    plugin._ensure_v2_service = lambda: service
    plugin.api_client = SimpleNamespace(generate_image=client.generate_image)
    plugin._ensure_api_client = lambda: True
    plugin.image_handler.fetch_images_from_event = AsyncMock(return_value=([], []))
    sent = _wire_sender(plugin)
    try:
        outputs = await _run_quick(plugin)

        # 快捷命令的请求不带 require_images：只有文本仍照常发送，不当失败。
        assert len(sent) == 1
        assert sent[0]["image_urls"] == [] and sent[0]["image_paths"] == []
        assert sent[0]["text_content"] == "仅文本"
        assert not any("图像文件未找到" in str(item) for item in outputs)
        (job,) = await service._scheduler.store.list_jobs()
        assert job.state is JobState.SUCCEEDED
        assert "require_images" not in job.request.metadata
    finally:
        await service.close()
