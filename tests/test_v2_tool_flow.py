"""验证原生后台工具的结果、停止、额度与参考图边界。"""

from __future__ import annotations

import asyncio
import base64
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import mcp.types
import pytest
import pytest_asyncio
from PIL import Image

# 复用现有宿主 stub（mcp / astrbot 桩）、事件假对象与限流器配置。
from tests.test_llm_routing_and_tasks import _context, _Event
from tests.test_rate_limiter import config as limiter_config
from tests.test_rate_limiter import count
from tl import llm_tools
from tl.api_types import APIError
from tl.background_tasks import BackgroundTaskManager
from tl.core.errors import QuotaExceededError
from tl.core.results import GenerationResult
from tl.core.stack import build_generation_stack
from tl.core.states import JobState
from tl.generation_errors import IMAGE_FILE_MISSING_MESSAGE, api_failure_message
from tl.image_generator import ImageGenerator
from tl.llm_tools import GeminiImageBatchTool, GeminiImageGenerationTool
from tl.plugin_config import ProviderCandidate
from tl.rate_limiter import RateLimiter
from tl.reference_image import REFERENCE_IMAGE_CACHE_DIR
from tl.v2_admission import RateLimiterQuota
from tl.v2_bridge import v2_failure_text

UMO = _Event.unified_msg_origin
FULL_UMO = "platform:FriendMessage:user-1"
URL = "https://img.test/out.png"
QUOTA_DENIED = "该会话已达上限"


def png_bytes(color=(9, 8, 7)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (8, 8), color).save(buffer, format="PNG")
    return buffer.getvalue()


class GatedClient:
    """假的 legacy 客户端：记录入参，可停在闸门上，可抛出预设错误。"""

    def __init__(self, *, urls=(URL,), paths=(), text="ok", gate=None, error=None):
        self.urls = list(urls)
        self.paths = list(paths)
        self.text = text
        self.gate = gate
        self.error = error
        self.configs = []
        self.started = asyncio.Event()
        self.cancelled = False

    async def generate_image(self, config, **kwargs):
        self.configs.append(config)
        self.started.set()
        try:
            if self.gate is not None:
                await self.gate.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        if self.error is not None:
            raise self.error
        return list(self.urls), list(self.paths), self.text, None


def texts(call_tool_result) -> str:
    return "\n".join(
        item.text for item in call_tool_result.content if hasattr(item, "text")
    )


class AsyncioView:
    """禁止工具自行启动生成任务，其他 asyncio 调用照常执行。"""

    def __getattr__(self, name):
        if name == "create_task":
            raise AssertionError("v2 分支不得调用 asyncio.create_task")
        return getattr(asyncio, name)


async def eventually(check, timeout=3.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        value = await check()
        if value:
            return value
        if loop.time() > deadline:
            raise AssertionError("条件在限定时间内未成立")
        await asyncio.sleep(0.01)


def make_plugin(tmp_path, service, client, *, allowed_dirs=(), candidates=()):
    return SimpleNamespace(
        api_client=SimpleNamespace(proxy=None),
        cfg=SimpleNamespace(
            provider_candidates=list(candidates),
            preserve_reference_image_size=False,
            llm_tool_reference_path_mode="whitelist",
            llm_tool_reference_allowed_dirs=[str(path) for path in allowed_dirs],
            batch_max_tasks=5,
            batch_max_images_per_task=4,
            batch_concurrency=2,
        ),
        image_generator=ImageGenerator(
            context=None,
            api_client=client,
            filter_valid_fn=lambda images, source: images or [],
        ),
        background_task_manager=BackgroundTaskManager(tmp_path / "bg"),
        image_handler=SimpleNamespace(
            fetch_images_from_event=AsyncMock(return_value=([], []))
        ),
        _ensure_v2_service=Mock(return_value=service),
        avatar_handler=SimpleNamespace(
            download_user_avatar=AsyncMock(return_value="avatar-b64")
        ),
    )


@pytest_asyncio.fixture
async def make_env(tmp_path, monkeypatch):
    """用真实调度栈、临时存储和可控供应商驱动工具。"""

    built = []

    async def build(
        client=None,
        *,
        service_options=None,
        reference_roots=(),
        **plugin_options,
    ):
        client = client or GatedClient()
        service = build_generation_stack(
            client,
            [{"provider": "legacy", "model": "auto"}],
            tmp_path / "store",
            (REFERENCE_IMAGE_CACHE_DIR, *reference_roots),
            **(service_options or {}),
        )
        plugin = make_plugin(tmp_path, service, client, **plugin_options)
        monkeypatch.setattr(llm_tools, "asyncio", AsyncioView())
        built.append((service, plugin))
        return SimpleNamespace(
            client=client,
            service=service,
            plugin=plugin,
            manager=plugin.background_task_manager,
            tool=GeminiImageGenerationTool(plugin=plugin),
            batch_tool=GeminiImageBatchTool(plugin=plugin),
        )

    yield build
    for service, plugin in built:
        await service.close()
        await plugin.background_task_manager.close()


def new_event():
    event = _Event()
    event.get_sender_id = lambda: "sender-1"
    return event


async def call(env, event=None, **kwargs):
    kwargs.setdefault("prompt", "draw a cat")
    return await env.tool.call(_context(event or new_event()), **kwargs)


async def call_batch(env, event=None, **kwargs):
    return await env.batch_tool.call(_context(event or new_event()), **kwargs)


async def stored_jobs(env):
    return await env.service._scheduler.store.list_jobs()


@pytest.mark.asyncio
async def test_native_single_returns_locations_and_task_id(make_env, tmp_path):
    local = tmp_path / "out.png"
    local.write_bytes(png_bytes())
    inline = "data:image/png;base64," + base64.b64encode(png_bytes()).decode()
    signed = URL + "?token=private"
    env = await make_env(
        GatedClient(urls=[URL, signed], paths=[str(local)], text=f"完成 {inline}")
    )
    event = new_event()
    assert env.tool.is_background_task is True
    result = await call(env, event=event, resolution="2K", aspect_ratio="3:2")
    text = texts(result)
    assert all(item.type == "text" for item in result.content)
    assert text.index(str(local)) < text.index(URL)
    assert "完成" in text and "data:" not in text and "token=" not in text
    (record,) = await env.manager.list_for_session(UMO, limit=2)
    assert record["status"] == "succeeded" and record["task_id"] in text
    assert record["message"] == "图片生成已完成，结果已返回主 Agent 处理"
    (config,) = env.client.configs
    assert (
        config.prompt,
        config.resolution,
        config.aspect_ratio,
        config.image_count,
    ) == ("draw a cat", "2K", "3:2", 1)
    env.plugin._ensure_v2_service.assert_called_once_with()
    (job,) = await stored_jobs(env)
    assert job.state is JobState.SUCCEEDED and job.job_id == record["job_id"]
    assert (
        job.request.source == "llm_tool"
        and job.request.metadata["require_images"] is True
    )
    assert env.service._scheduler._deliveries == {} and event.sent == []


@pytest.mark.asyncio
async def test_native_result_includes_archived_history_reference(make_env, tmp_path):
    from tl.generation_tracker import GenerationTracker
    from tl.plugin_config import PluginConfig
    from tl.v2_tracking import TrackerProjection
    from tl.web_studio_service import WebStudioService

    local = tmp_path / "generated.png"
    local.write_bytes(png_bytes())
    tracker = GenerationTracker(tmp_path, 30)
    studio = WebStudioService(None, tracker, PluginConfig(), tmp_path)
    try:
        env = await make_env(
            GatedClient(urls=[], paths=[str(local)]),
            service_options={
                "observers": [TrackerProjection(tracker, studio.archive_images)]
            },
        )
        env.plugin.generation_tracker = tracker
        text = texts(await call(env))
        (job,) = await stored_jobs(env)
        history = tracker.get(job.job_id)
        assert history["status"] == "succeeded"
        (name,) = history["images"]
        assert (studio.gallery_dir / name).is_file()
        assert f"gen:{job.job_id}" in text and "gemini_image_share" in text
    finally:
        await studio.close()
        await tracker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["provider", "no_image"])
async def test_native_single_records_failure_and_returns_task_id(make_env, failure):
    if failure == "provider":
        client = GatedClient(error=APIError("限流", 429, "rate_limit", retryable=False))
        expected = api_failure_message(
            message="限流", status_code=429, error_type=None, total_timeout=120
        )
    else:
        client = GatedClient(urls=[], text="只有文本")
        expected = IMAGE_FILE_MISSING_MESSAGE
    env = await make_env(client)
    event = new_event()
    text = await call(env, event=event)
    (record,) = await env.manager.list_for_session(UMO, limit=2)
    assert record["status"] == "failed" and record["message"] == expected
    assert expected in text and record["task_id"] in text
    (job,) = await stored_jobs(env)
    assert job.state is JobState.FAILED and record["job_id"] == job.job_id
    assert event.sent == []


@pytest.mark.asyncio
async def test_scheduler_cancellation_marks_native_record_interrupted(make_env):
    env = await make_env(GatedClient(gate=asyncio.Event()))
    task = asyncio.create_task(call(env))
    await asyncio.wait_for(env.client.started.wait(), 2)
    (job,) = await stored_jobs(env)
    await env.service.cancel(job.job_id)
    text = await asyncio.wait_for(task, 2)
    (record,) = await env.manager.list_for_session(UMO, limit=2)
    assert record["status"] == "interrupted" and record["job_id"] == job.job_id
    assert record["task_id"] in text


@pytest.mark.asyncio
async def test_record_creation_failure_releases_waiting_delivery(make_env, monkeypatch):
    gate = asyncio.Event()
    env = await make_env(GatedClient(gate=gate))
    monkeypatch.setattr(
        env.manager, "create", AsyncMock(side_effect=OSError("disk full"))
    )
    with pytest.raises(OSError, match="disk full"):
        await call(env)
    gate.set()
    (job,) = await stored_jobs(env)
    assert (await env.service.wait(job.job_id, timeout=2)).state is JobState.SUCCEEDED
    assert await env.manager.list_for_session(UMO, limit=2) == []


class ScriptedService:
    """脚本化的 v2 服务：wait 依次返回或抛出预设结果，并记录调用顺序。"""

    def __init__(self, waits, *, attach=True, submit_error=None):
        self.waits = list(waits)
        self.attach = attach
        self.submit_error = submit_error
        self.calls: list[tuple] = []

    def result_wait_timeout(self, deadline_seconds):
        return deadline_seconds + 50

    async def prepare_references(self, references, *, requester, trusted_local=False):
        return tuple(references)

    async def submit(self, request, *, admission=None, delivery=None):
        if self.submit_error is not None:
            raise self.submit_error
        self.calls.append(("submit", request.metadata.get("quota"), admission))
        return SimpleNamespace(job_id="job-fake-1")

    def attach_delivery(self, job_id, delivery):
        self.calls.append(("attach", job_id))
        return self.attach

    async def wait(self, job_id, timeout=None):
        self.calls.append(("wait", timeout))
        outcome = self.waits.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def cancel(self, job_id):
        self.calls.append(("cancel", job_id))


def finished_job(state=JobState.SUCCEEDED, **fields):
    return SimpleNamespace(
        state=state,
        result=GenerationResult(artifacts=(URL,), text="ok")
        if state is JobState.SUCCEEDED
        else None,
        error_code=fields.get("error_code"),
        error_message=fields.get("error_message"),
        job_id=fields.get("job_id"),
    )


@pytest.fixture
def scripted(tmp_path):
    """控制等待和登记的先后顺序，验证终态竞态。"""

    def build(service, **plugin_options):
        client = GatedClient()
        plugin = make_plugin(tmp_path, service, client, **plugin_options)
        return SimpleNamespace(
            service=service,
            plugin=plugin,
            manager=plugin.background_task_manager,
            tool=GeminiImageGenerationTool(plugin=plugin),
        )

    yield build


@pytest.mark.asyncio
async def test_native_terminal_failure_after_failed_attach_records_error(scripted):
    service = ScriptedService(
        [
            finished_job(
                JobState.FAILED, job_id="job-fake-1", error_code="provider_no_image"
            )
        ],
        attach=False,
    )
    env = scripted(service)
    result = await call(env)
    (record,) = await env.manager.list_for_session(UMO, limit=2)
    assert record["status"] == "failed"
    assert record["job_id"] == "job-fake-1"
    assert IMAGE_FILE_MISSING_MESSAGE in result and record["task_id"] in result
    assert [entry[0] for entry in service.calls] == ["submit", "attach", "wait"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "status"),
    [(JobState.SUCCEEDED, "succeeded"), (JobState.FAILED, "failed")],
)
async def test_native_terminal_record_settles_when_cancelled_during_create(
    scripted, monkeypatch, state, status
):
    job = finished_job(state, job_id="job-fake-1", error_code="provider_error")
    service = ScriptedService([job], attach=False)
    env = scripted(service)
    create_entered = asyncio.Event()
    create_release = asyncio.Event()
    original_create = env.manager.create

    async def gated_create(*args, **kwargs):
        create_entered.set()
        await create_release.wait()
        return await original_create(*args, **kwargs)

    monkeypatch.setattr(env.manager, "create", gated_create)
    event = new_event()
    extras: dict[str, object] = {}
    event.get_extra = extras.get
    event.set_extra = extras.__setitem__
    tool_task = asyncio.create_task(call(env, event=event))
    try:
        await asyncio.wait_for(create_entered.wait(), timeout=2)
        tool_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await tool_task
    finally:
        create_release.set()

    async def settled():
        records = list(env.manager._records.values())
        return len(records) == 1 and records[0]["status"] == status

    await eventually(settled)
    (record,) = env.manager._records.values()
    assert record["job_id"] == job.job_id
    assert [entry[0] for entry in service.calls] == ["submit", "attach", "wait"]
    assert record["items"][0]["delivery_success"] is False
    assert "结果已返回主 Agent 处理" not in record["message"]
    if state is JobState.SUCCEEDED:
        assert "关闭回灌" in record["message"]
        assert record["items"][0]["image_urls"] == [URL]


@pytest.mark.asyncio
async def test_native_terminal_record_corrected_when_cancel_races_create_completion(
    scripted, monkeypatch
):
    service = ScriptedService([finished_job(job_id="job-fake-1")], attach=False)
    env = scripted(service)
    finalize_completed = asyncio.Event()
    original_finalize = llm_tools.NativeToolDelivery.deliver

    async def observed_finalize(self, job, result):
        await original_finalize(self, job, result)
        finalize_completed.set()

    monkeypatch.setattr(llm_tools.NativeToolDelivery, "deliver", observed_finalize)
    event = new_event()
    extras: dict[str, object] = {}
    event.get_extra = extras.get
    event.set_extra = extras.__setitem__
    tool_task = asyncio.create_task(call(env, event=event))
    await asyncio.wait_for(finalize_completed.wait(), timeout=2)

    # 受保护工作已经完成，但 shield 的外层等待尚未恢复时取消。
    tool_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tool_task

    async def stopped_record_settled():
        records = list(env.manager._records.values())
        return (
            len(records) == 1
            and records[0]["status"] == "succeeded"
            and "关闭回灌" in records[0]["message"]
            and records[0]["items"][0]["delivery_success"] is False
        )

    await eventually(stopped_record_settled)
    (record,) = env.manager._records.values()
    assert record["message"] == (
        "图片生成已完成，已按停止请求关闭回灌；可查询任务获取图片 URL/路径"
    )
    assert record["items"][0]["delivery_success"] is False
    assert record["items"][0]["image_urls"] == [URL]


@pytest.mark.asyncio
async def test_native_terminal_record_corrected_when_cancelled_during_update(
    scripted, monkeypatch
):
    service = ScriptedService([finished_job(job_id="job-fake-1")], attach=False)
    env = scripted(service)
    update_entered = asyncio.Event()
    update_release = asyncio.Event()
    original_update = env.manager.update

    async def gated_update(task_id, **kwargs):
        if kwargs.get("message") == "图片生成已完成，结果已返回主 Agent 处理":
            update_entered.set()
            await update_release.wait()
        return await original_update(task_id, **kwargs)

    monkeypatch.setattr(env.manager, "update", gated_update)
    event = new_event()
    extras: dict[str, object] = {}
    event.get_extra = extras.get
    event.set_extra = extras.__setitem__
    tool_task = asyncio.create_task(call(env, event=event))
    await asyncio.wait_for(update_entered.wait(), timeout=2)

    # 取消发生在正常结果已经组装、记录尚未写入的时刻。
    tool_task.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await tool_task
    finally:
        update_release.set()

    async def stopped_record_settled():
        records = list(env.manager._records.values())
        return (
            len(records) == 1
            and records[0]["status"] == "succeeded"
            and "关闭回灌" in records[0]["message"]
            and records[0]["items"][0]["delivery_success"] is False
        )

    await eventually(stopped_record_settled)
    (record,) = env.manager._records.values()
    assert record["message"] == (
        "图片生成已完成，已按停止请求关闭回灌；可查询任务获取图片 URL/路径"
    )
    assert record["items"][0]["delivery_success"] is False
    assert record["items"][0]["image_urls"] == [URL]


@pytest.mark.asyncio
async def test_native_wait_timeout_or_stop_after_failed_attach_leaves_no_running_record(
    scripted,
):
    native_service = ScriptedService([asyncio.TimeoutError()], attach=False)
    native_env = scripted(native_service)

    native_result = await call(native_env)

    assert native_result == api_failure_message(
        message="生成等待超时",
        status_code=None,
        error_type="timeout",
        total_timeout=120,
    )
    assert ("cancel", "job-fake-1") not in native_service.calls
    assert native_env.manager._records == {}

    cancelled_service = ScriptedService([asyncio.CancelledError()], attach=False)
    cancelled_env = scripted(cancelled_service)
    with pytest.raises(asyncio.CancelledError):
        await call(cancelled_env)
    assert ("cancel", "job-fake-1") not in cancelled_service.calls
    assert cancelled_env.manager._records == {}


@pytest.mark.asyncio
async def test_native_attach_after_scheduler_decision_settles_record(
    make_env, monkeypatch
):
    env = await make_env()
    original_submit = env.plugin.image_generator.submit_v2

    async def submit_finished(**kwargs):
        submission = await original_submit(**kwargs)
        await env.service.wait(submission.handle.job_id, timeout=2)
        return submission

    monkeypatch.setattr(env.plugin.image_generator, "submit_v2", submit_finished)
    event = new_event()
    result = await call(env, event=event)
    (job,) = await stored_jobs(env)
    (record,) = await env.manager.list_for_session(UMO, limit=2)
    assert record["job_id"] == job.job_id
    assert record["status"] == "succeeded"
    assert record["task_id"] in texts(result)
    assert event.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("deliver", ["user", "return", "forum"])
async def test_stopping_native_tool_does_not_cancel_accepted_job(make_env, deliver):
    native_gate = asyncio.Event()
    native_env = await make_env(GatedClient(gate=native_gate))
    event = new_event()
    extras: dict[str, object] = {}
    event.get_extra = extras.get
    event.set_extra = extras.__setitem__

    native_task = asyncio.create_task(call(native_env, event=event, deliver=deliver))
    await asyncio.wait_for(native_env.client.started.wait(), 2)
    # 宿主停止：先置停止标记，再取消原生后台任务（call）。
    extras["agent_stop_requested"] = True
    native_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await native_task

    (job,) = await stored_jobs(native_env)
    native_job_id = job.job_id
    assert not native_env.client.cancelled
    native_gate.set()

    async def native_settled():
        jobs = await stored_jobs(native_env)
        job = next(job for job in jobs if job.job_id == native_job_id)
        records = list(native_env.manager._records.values())
        return (
            job.state is JobState.SUCCEEDED
            and len(records) == 1
            and records[0]["status"] == "succeeded"
        )

    await eventually(native_settled)
    record = next(iter(native_env.manager._records.values()))
    assert record["job_id"] == native_job_id
    assert "关闭回灌" in record["message"]
    assert event.sent == []
    assert record["items"][0]["delivery_success"] is False


# ===== deliver=return =====


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "failure", "text_only"])
async def test_return_text_formats_each_outcome(tmp_path, make_env, outcome):
    local = tmp_path / "return-out.png"
    local.write_bytes(png_bytes())
    error = APIError("限流", 429, "rate_limit", retryable=False)

    def client():
        if outcome == "success":
            return GatedClient(urls=[URL], paths=[str(local)], text="森林里的小狐狸")
        if outcome == "text_only":
            return GatedClient(urls=[], text="只有文本")
        return GatedClient(error=error)

    env = await make_env(client())
    text = await call(env, deliver="return")

    if outcome == "success":
        assert "[图像生成完成 - 未发送给用户]" in text
        assert URL in text and str(local) in text
        assert "森林里的小狐狸" in text
    else:
        assert "[图像生成完成 - 未发送给用户]" not in text
        assert text.startswith("❌ ")


# ===== 额度与准入 =====


class RecordingQuota:
    def __init__(self):
        self.calls = []

    async def reserve(self, request, admission):
        self.calls.append(
            (request.metadata.get("quota"), dict(request.requester), admission)
        )
        return None


@pytest.mark.asyncio
async def test_quota_is_reserved_at_submit_with_event_and_cost_one(make_env):
    quota = RecordingQuota()
    env = await make_env(service_options={"quota": quota})
    event = _Event()

    await call(env, event)

    ((quota_option, requester, admission),) = quota.calls
    assert quota_option == {"cost": 1}
    assert requester["umo"] == UMO
    assert admission == {"event": event}


@pytest.mark.asyncio
async def test_real_limiter_charges_once_and_denial_uses_its_message(make_env):
    limiter = RateLimiter(limiter_config(session_max=1))
    env = await make_env(service_options={"quota": RateLimiterQuota(lambda: limiter)})
    # 真实限流器要求完整 UMO（platform:MessageType:session）。
    event = _Event()
    event.unified_msg_origin = FULL_UMO
    try:
        first = await call(env, event)
        second = await call(env, event)

        assert isinstance(first, mcp.types.CallToolResult)
        assert "已达上限" in second
        assert count(limiter, FULL_UMO) == 1
        assert len(env.client.configs) == 1
    finally:
        await limiter.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (QuotaExceededError(QUOTA_DENIED, details={"silent": False}), QUOTA_DENIED),
        # 群名单静默拒绝没有消息，沿用旧路径的兜底文案。
        (QuotaExceededError("", details={"silent": True}), "请求过于频繁，请稍后再试"),
    ],
)
async def test_quota_rejection_text_matches_legacy(scripted, error, expected):
    service = ScriptedService([], submit_error=error)
    env = scripted(service)

    result = await call(env)

    assert result == expected
    assert service.calls == []


# ===== 参考图 =====


@pytest.mark.asyncio
async def test_reference_image_paths_are_ingested_as_trusted_local(make_env, tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    source = allowed / "ref.png"
    payload = png_bytes((1, 2, 3))
    source.write_bytes(payload)
    env = await make_env(allowed_dirs=[allowed])

    await call(env, references=[str(source)])

    (config,) = env.client.configs
    (reference,) = config.reference_images
    # PathPolicy 只放行参考图缓存目录：本地图经 trusted_local 换成句柄后落到缓存。
    assert reference != str(source)
    assert reference.startswith(str(REFERENCE_IMAGE_CACHE_DIR))
    with open(reference, "rb") as handle:
        assert handle.read() == payload
    tmp_store = env.service._reference_service._stores["tmp"]
    assert len(tmp_store._entries) == 1


@pytest.mark.asyncio
async def test_oversized_local_reference_fails_before_any_job(make_env, tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    source = allowed / "ref.png"
    source.write_bytes(png_bytes())
    env = await make_env(
        allowed_dirs=[allowed], service_options={"max_reference_bytes": 8}
    )

    result = await call(env, references=[str(source)])

    assert result == v2_failure_text(
        "reference_too_large", "参考图超过 8 字节上限", total_timeout=120
    )
    assert env.client.configs == []
    assert await stored_jobs(env) == []


@pytest.mark.asyncio
async def test_event_inline_reference_still_becomes_a_handle(make_env):
    env = await make_env()
    data_uri = "data:image/png;base64," + base64.b64encode(png_bytes()).decode()
    env.plugin.image_handler.fetch_images_from_event.return_value = ([data_uri], [])

    await call(env, references=["current"])

    (config,) = env.client.configs
    assert config.reference_images[0].startswith(str(REFERENCE_IMAGE_CACHE_DIR))


# ===== 校验先于 v2 分支 =====


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("missing_reference", "当前消息没有图片"),
        ("missing_avatar", "头像"),
        ("no_candidate", "无法识别 model"),
    ],
)
async def test_existing_validation_precedes_v2_and_charges_nothing(
    make_env, case, expected
):
    quota = RecordingQuota()
    candidates = [
        ProviderCandidate(
            id="google#1",
            api_type="google",
            settings={"api_keys": ["key"], "model": "image-model"},
            supports_image_edit=True,
        )
    ]
    env = await make_env(
        service_options={"quota": quota},
        candidates=candidates if case == "no_candidate" else (),
    )
    env.plugin.image_generator.submit_v2 = AsyncMock()
    kwargs = {}
    if case == "missing_reference":
        kwargs = {"references": ["current"]}
    elif case == "missing_avatar":
        env.plugin.avatar_handler.download_user_avatar.return_value = None
        kwargs = {"references": ["avatar:sender"]}
    else:
        kwargs = {"model": "unknown"}

    result = await call(env, **kwargs)

    assert expected in result
    # 先于 v2 分支：不碰服务、不提交、不扣额度。
    env.plugin._ensure_v2_service.assert_not_called()
    env.plugin.image_generator.submit_v2.assert_not_awaited()
    assert quota.calls == []
    assert await stored_jobs(env) == []


@pytest.mark.asyncio
async def test_explicit_size_overrides_reference_size_config(make_env):
    env = await make_env()
    env.plugin.cfg.preserve_reference_image_size = True
    data_uri = "data:image/png;base64," + base64.b64encode(png_bytes()).decode()
    env.plugin.image_handler.fetch_images_from_event.return_value = ([data_uri], [])

    await call(env, references=["current"], resolution="1K")

    config = env.client.configs[0]
    assert config.resolution == "1K"
    assert config.suppress_resolution is False


@pytest.mark.asyncio
async def test_batch_explicit_size_overrides_reference_size_config(make_env):
    env = await make_env()
    env.plugin.cfg.preserve_reference_image_size = True
    data_uri = "data:image/png;base64," + base64.b64encode(png_bytes()).decode()
    env.plugin.image_handler.fetch_images_from_event.return_value = ([data_uri], [])

    prepared, error = await llm_tools._prepare_batch_tasks(
        env.plugin,
        _Event(),
        [
            {
                "name": "a",
                "prompt": "a",
                "image_count": 1,
                "provider": "legacy",
                "use_reference_images": True,
                "resolution": "1K",
            }
        ],
    )

    assert error is None
    assert prepared[0]["suppress_resolution"] is False
    assert prepared[0]["resolution"] == "1K"


# ===== 灰度之外与提交阶段参数 =====


@pytest.mark.asyncio
async def test_without_v2_service_rejects_and_generates_nothing(tmp_path):
    plugin = make_plugin(tmp_path, None, GatedClient())
    plugin.image_generator.submit_v2 = AsyncMock()
    plugin._ensure_v2_service = Mock(return_value=None)

    result = await GeminiImageGenerationTool(plugin=plugin).call(
        _context(_Event()), prompt="draw", deliver="return"
    )

    assert result == "❌ 无法生成图像：生成服务尚未初始化"
    plugin._ensure_v2_service.assert_called_once_with()
    plugin.image_generator.submit_v2.assert_not_awaited()
    await plugin.background_task_manager.close()


class StrictService(ScriptedService):
    """prepare_references 不带 trusted_local 形参的旧式服务实现。"""

    def __init__(self):
        super().__init__([])
        self.prepare_kwargs = []

    async def prepare_references(self, references, *, requester):
        self.prepare_kwargs.append({})
        return tuple(references)


class TrustingService(ScriptedService):
    def __init__(self):
        super().__init__([])
        self.prepare_kwargs = []

    async def prepare_references(self, references, *, requester, trusted_local=False):
        self.prepare_kwargs.append({"trusted_local": trusted_local})
        return tuple(references)


@pytest.mark.asyncio
async def test_submit_v2_passes_trusted_local_only_when_requested():
    generator = ImageGenerator(
        context=None,
        api_client=object(),
        filter_valid_fn=lambda images, source: images or [],
    )
    strict, trusting = StrictService(), TrustingService()

    for service, trusted in ((strict, False), (trusting, False), (trusting, True)):
        submission = await generator.submit_v2(
            event=SimpleNamespace(unified_msg_origin="u"),
            v2_service=service,
            prompt="draw",
            reference_images=["data:image/png;base64,xx"],
            avatar_reference=[],
            trusted_local=trusted,
        )
        assert submission.handle is not None

    # 默认不传该参数（旧式服务实现照常工作），需要时才显式传 True。
    assert strict.prepare_kwargs == [{}]
    assert trusting.prepare_kwargs == [
        {"trusted_local": False},
        {"trusted_local": True},
    ]


def test_forbid_guard_detects_create_task(monkeypatch):
    # 守卫自检：v2 用例里的 asyncio 视图确实会拒绝 create_task。
    view = AsyncioView()
    with pytest.raises(AssertionError, match="create_task"):
        getattr(view, "create_task")
    assert view.wait_for is asyncio.wait_for


# ===== 批量入口 =====


class BatchClient:
    """每轮最多返回一张新图，让多项与补足轮次都可核对。"""

    def __init__(self):
        self.configs = []

    async def generate_image(self, config, **kwargs):
        self.configs.append(config)
        serial = sum(item.prompt == config.prompt for item in self.configs)
        return [f"https://img.test/{config.prompt}-{serial}.png"], [], "ok", None


def batch_candidates():
    return [
        ProviderCandidate(
            id="legacy#1",
            api_type="legacy",
            settings={"api_keys": ["key"], "model": "auto"},
            supports_image_edit=True,
        )
    ]


def batch_tasks():
    return [
        {"name": "a", "prompt": "a", "image_count": 1, "provider": "legacy"},
        {"name": "b", "prompt": "b", "image_count": 2, "provider": "legacy"},
    ]


@pytest.mark.asyncio
async def test_native_batch_returns_one_summary_for_all_children(make_env):
    quota = RecordingQuota()
    client = BatchClient()
    env = await make_env(
        client,
        service_options={"quota": quota},
        candidates=batch_candidates(),
    )
    event = _Event()
    assert env.batch_tool.is_background_task is True
    text = await call_batch(env, event, tasks=batch_tasks())
    (record,) = await env.manager.list_for_session(UMO, limit=2)
    assert record["kind"] == "batch"
    assert record["status"] == "succeeded"
    assert (record["completed_items"], record["succeeded_items"]) == (2, 2)
    assert record["failed_items"] == 0
    assert record["job_id"]
    assert record["task_id"] in text
    assert "成功 2/2 项" in text
    for url in ("a-1.png", "b-1.png", "b-2.png"):
        assert text.count(url) == 1
    assert [item["name"] for item in record["items"]] == ["a", "b"]
    assert event.sent == []
    jobs = await stored_jobs(env)
    assert len(jobs) == 3
    parent = next(job for job in jobs if job.request.metadata.get("batch_parent"))
    children = [job for job in jobs if job.parent_job_id == parent.job_id]
    assert len(children) == 2
    assert parent.job_id == record["job_id"]
    assert parent.state is JobState.SUCCEEDED
    assert parent.deadline_at is None
    assert parent.request.metadata["quota"] == {"cost": 2}
    assert parent.request.prompt == "批量生图：a、b"
    assert [child.request.source for child in children] == ["llm_batch"] * 2
    assert all(child.request.metadata["quota"] is False for child in children)
    assert all(child.request.metadata["fill_image_count"] is True for child in children)
    assert all(child.deadline_at is not None for child in children)
    assert {child.request.metadata["deadline_seconds"] for child in children} == {
        120,
        240,
    }

    ((quota_option, requester, admission),) = quota.calls
    assert quota_option == {"cost": 2}
    assert requester["umo"] == UMO
    assert admission == {"event": event}
    assert [
        config.image_count for config in client.configs if config.prompt == "b"
    ] == [2, 1]


@pytest.mark.asyncio
async def test_batch_v2_quota_denial_creates_no_job_or_record(make_env):
    limiter = RateLimiter(limiter_config(session_max=1))
    client = BatchClient()
    env = await make_env(
        client,
        service_options={"quota": RateLimiterQuota(lambda: limiter)},
        candidates=batch_candidates(),
    )
    event = _Event()
    event.unified_msg_origin = FULL_UMO

    result = await call_batch(env, event, tasks=batch_tasks())

    assert "超过当前会话单周期额度 1" in result
    assert await stored_jobs(env) == []
    assert env.manager._records == {}
    assert client.configs == []


def _png_data_uri() -> str:
    return "data:image/png;base64," + base64.b64encode(png_bytes()).decode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "explicit",
    [{"resolution": "1K"}, {"aspect_ratio": "3:4"}],
)
async def test_v2_explicit_dimension_beats_preserve_and_ignores_size(
    make_env, explicit
):
    env = await make_env()
    env.plugin.cfg.preserve_reference_image_size = True
    env.plugin.image_handler.fetch_images_from_event.return_value = (
        [_png_data_uri()],
        [],
    )

    await call(env, references=["current"], size="1024x1024", **explicit)

    config = env.client.configs[0]
    assert config.suppress_resolution is False
    assert config.resolution == explicit.get("resolution")
    assert config.aspect_ratio == explicit.get("aspect_ratio")


@pytest.mark.asyncio
async def test_v2_size_alone_does_not_override_reference_size(make_env):
    env = await make_env()
    env.plugin.cfg.preserve_reference_image_size = True
    env.plugin.image_handler.fetch_images_from_event.return_value = (
        [_png_data_uri()],
        [],
    )

    await call(env, references=["current"], size="9999x1")

    config = env.client.configs[0]
    assert config.resolution is None
    assert config.aspect_ratio is None
    assert config.suppress_resolution is True


@pytest.mark.asyncio
async def test_v2_custom_size_mode_ignores_tool_size(make_env):
    env = await make_env(
        candidates=[
            ProviderCandidate(
                id="openai#1",
                api_type="openai_images",
                settings={
                    "size_mode": "custom",
                    "custom_size": "1536x1024",
                    "api_keys": ["key"],
                    "model": "gpt-image",
                },
            )
        ]
    )

    result = await call(env, deliver="return", size="1024x1024")

    assert "[图像生成完成 - 未发送给用户]" in result
    (config,) = env.client.configs
    assert config.resolution == "1536x1024"
    assert config.aspect_ratio is None


@pytest.mark.asyncio
async def test_v2_batch_ignores_size(make_env):
    client = BatchClient()
    env = await make_env(client, candidates=batch_candidates())
    env.plugin.cfg.preserve_reference_image_size = True
    env.plugin.image_handler.fetch_images_from_event.return_value = (
        [_png_data_uri()],
        [],
    )

    result = await call_batch(
        env,
        tasks=[
            {
                "name": "explicit",
                "prompt": "a",
                "image_count": 1,
                "provider": "legacy",
                "use_reference_images": True,
                "size": "not-a-size",
                "resolution": "4K",
                "aspect_ratio": "1:1",
            },
            {
                "name": "size-only",
                "prompt": "b",
                "image_count": 1,
                "provider": "legacy",
                "use_reference_images": True,
                "size": "2048x2048",
            },
        ],
    )

    assert "成功 2/2 项" in result
    configs = {config.prompt: config for config in client.configs}
    explicit = configs["a"]
    assert explicit.resolution == "4K"
    assert explicit.aspect_ratio == "1:1"
    assert explicit.suppress_resolution is False
    size_only = configs["b"]
    assert size_only.resolution is None
    assert size_only.aspect_ratio is None
    assert size_only.suppress_resolution is True


@pytest.mark.asyncio
async def test_template_applies_prompt_defaults_and_history_metadata(
    make_env, tmp_path
):
    from tl.prompt_templates import (
        PromptTemplateStore,
        builtin_template,
        render_template,
    )

    env = await make_env()
    env.plugin.prompt_templates = PromptTemplateStore(tmp_path / "templates")

    result = await call(env, prompt="一只猫", template="poster")

    assert isinstance(result, mcp.types.CallToolResult)
    config = env.client.configs[0]
    assert config.prompt == render_template(builtin_template("poster"), "一只猫")
    assert config.resolution == "2K"
    assert config.aspect_ratio == "16:9"
    (job,) = await stored_jobs(env)
    assert job.request.metadata["template_id"] == "poster"


@pytest.mark.asyncio
async def test_required_template_rejects_before_quota(make_env, tmp_path):
    from tl.prompt_templates import PromptTemplateStore

    quota = RecordingQuota()
    env = await make_env(service_options={"quota": quota})
    env.plugin.prompt_templates = PromptTemplateStore(tmp_path / "templates")

    result = await call(env, prompt="", template="sticker")

    assert "需要参考图" in result
    assert quota.calls == []
    assert await stored_jobs(env) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("template_id", ["figure-pvc", "figure-gk"])
async def test_figure_templates_reject_without_reference_before_quota(
    make_env, tmp_path, template_id
):
    from tl.prompt_templates import PromptTemplateStore

    quota = RecordingQuota()
    env = await make_env(service_options={"quota": quota})
    env.plugin.prompt_templates = PromptTemplateStore(tmp_path / "templates")

    result = await call(env, prompt="一只猫", template=template_id)

    assert "需要参考图" in result
    assert quota.calls == []
    assert await stored_jobs(env) == []


@pytest.mark.asyncio
async def test_required_figure_template_override_still_rejects_without_reference(
    make_env, tmp_path
):
    from tl.prompt_templates import PromptTemplateStore

    quota = RecordingQuota()
    env = await make_env(service_options={"quota": quota})
    store = PromptTemplateStore(tmp_path / "templates")
    env.plugin.prompt_templates = store
    await store.update("figure-pvc", {"reference": "optional"})

    result = await call(env, prompt="一只猫", template="figure-pvc")

    assert store.get("figure-pvc").reference == "required"
    assert "需要参考图" in result
    assert quota.calls == []
    assert await stored_jobs(env) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("template_id", ["figure-pvc", "figure-gk"])
async def test_figure_templates_accept_current_reference(
    make_env, tmp_path, template_id
):
    from tl.prompt_templates import PromptTemplateStore

    env = await make_env()
    env.plugin.prompt_templates = PromptTemplateStore(tmp_path / "templates")
    env.plugin.image_handler.fetch_images_from_event = AsyncMock(
        return_value=(
            ["data:image/png;base64," + base64.b64encode(png_bytes()).decode()],
            [],
        )
    )

    await call(
        env,
        prompt="一只猫",
        template=template_id,
        references=["current"],
    )

    (config,) = env.client.configs
    assert config.reference_images
    assert "一只猫" in config.prompt
    assert await stored_jobs(env)


def _openai_quality_candidates():
    """legacy + openai_images：后者能力表声明 quality，用于跑通 options 白名单。"""

    return [
        *batch_candidates(),
        ProviderCandidate(
            id="openai_images#1",
            api_type="openai_images",
            settings={"api_keys": ["key"], "model": "auto"},
            supports_image_edit=True,
        ),
    ]


@pytest.mark.asyncio
async def test_batch_top_level_defaults_apply_and_tasks_override(
    make_env, monkeypatch, tmp_path
):
    """顶层 template/尺寸/options 作为默认值下发，条目内同名覆盖。"""

    from tl.prompt_templates import PromptTemplateStore

    client = BatchClient()
    env = await make_env(client, candidates=_openai_quality_candidates())
    env.plugin.prompt_templates = PromptTemplateStore(tmp_path / "templates")
    await call_batch(
        env,
        template="poster",
        resolution="2K",
        aspect_ratio="16:9",
        options={"quality": "low", "output_format": "webp"},
        tasks=[
            {
                "name": "inherit",
                "prompt": "inh",
                "image_count": 1,
                "provider": "legacy",
            },
            {
                "name": "override",
                "prompt": "ovr",
                "image_count": 1,
                "provider": "legacy",
                "resolution": "4K",
                "aspect_ratio": "1:1",
                "options": {"quality": "high", "output_format": "jpeg"},
            },
        ],
    )

    configs = {config.prompt: config for config in client.configs}
    # 模板渲染进 prompt；顶层默认尺寸/质量落到未覆盖的条目。
    inherited = next(cfg for prompt, cfg in configs.items() if "inh" in prompt)
    assert inherited.resolution == "2K"
    assert inherited.aspect_ratio == "16:9"
    assert inherited.quality == "low"
    assert inherited.output_format == "webp"
    overridden = next(cfg for prompt, cfg in configs.items() if "ovr" in prompt)
    assert overridden.resolution == "4K"
    assert overridden.aspect_ratio == "1:1"
    assert overridden.quality == "high"
    assert overridden.output_format == "jpeg"


@pytest.mark.asyncio
async def test_batch_template_id_reaches_child_request(make_env, tmp_path):
    """批量条目的模板 ID 随子请求一起保存。"""

    from tl.prompt_templates import PromptTemplateStore

    client = BatchClient()
    env = await make_env(client, candidates=batch_candidates())
    env.plugin.prompt_templates = PromptTemplateStore(tmp_path / "templates")

    await call_batch(
        env,
        tasks=[
            {
                "name": "tpl",
                "prompt": "cat",
                "image_count": 1,
                "provider": "legacy",
                "template": "poster",
            }
        ],
    )

    (child,) = [
        job
        for job in await stored_jobs(env)
        if not job.request.metadata.get("batch_parent")
    ]
    assert child.request.metadata["template_id"] == "poster"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options,expected",
    [
        (
            {
                "quality": None,
                "watermark": None,
                "negative_prompt": None,
                "output_format": None,
            },
            (None, None, None, None),
        ),
        (
            {
                "quality": "low",
                "watermark": False,
                "negative_prompt": "noise",
                "output_format": "webp",
            },
            ("low", False, "noise", "webp"),
        ),
        (
            {
                "quality": "",
                "watermark": False,
                "negative_prompt": "",
                "output_format": "",
            },
            ("", False, "", ""),
        ),
    ],
)
async def test_optional_options_keep_null_as_provider_default(
    make_env, options, expected
):
    from copy import deepcopy

    env = await make_env(
        candidates=[
            *_openai_quality_candidates(),
            ProviderCandidate(
                id="watermark", api_type="minimax", settings={"model": "image-01"}
            ),
            ProviderCandidate(
                id="negative",
                api_type="dashscope",
                settings={"model": "qwen-image-2.0"},
            ),
        ]
    )
    original = deepcopy(options)
    request, error = await llm_tools._prepare_single_request(
        env.plugin, new_event(), {"options": options}, "draw"
    )
    assert error is None
    assert (
        request.quality,
        request.watermark,
        request.negative_prompt,
        request.output_format,
    ) == expected
    assert options == original
    assert await stored_jobs(env) == []


@pytest.mark.asyncio
async def test_batch_null_options_clear_defaults_without_mutating_inputs(make_env):
    from copy import deepcopy

    env = await make_env(
        candidates=[
            *_openai_quality_candidates(),
            ProviderCandidate(
                id="watermark", api_type="minimax", settings={"model": "image-01"}
            ),
            ProviderCandidate(
                id="negative",
                api_type="dashscope",
                settings={"model": "qwen-image-2.0"},
            ),
        ]
    )
    defaults = {
        "options": {
            "quality": "high",
            "watermark": True,
            "negative_prompt": "noise",
            "output_format": "webp",
        }
    }
    tasks = [
        {"name": "default", "prompt": "first", "image_count": 1},
        {
            "name": "clear",
            "prompt": "second",
            "image_count": 1,
            "options": {
                "quality": None,
                "watermark": None,
                "negative_prompt": None,
                "output_format": None,
            },
        },
    ]
    original = deepcopy((defaults, tasks))
    requests, error = await llm_tools._prepare_batch_tasks(
        env.plugin, new_event(), tasks, defaults
    )
    assert error is None
    assert [
        (
            request["quality"],
            request["watermark"],
            request["negative_prompt"],
            request["output_format"],
        )
        for request in requests
    ] == [
        ("high", True, "noise", "webp"),
        (None, None, None, None),
    ]
    assert (defaults, tasks) == original
    assert await stored_jobs(env) == []


def _keyword_trigger_stub(ref_path, *, mode="auto", addresses=()):
    from tl.keyword_trigger import KeywordTriggerService

    def resolve(ref_id):
        if ref_id == "ref-aaaaaaaaaaaa":
            return {"path": str(ref_path), "label": "画风参考"}
        return None

    trigger = KeywordTriggerService(
        resolve, resolve_address=lambda address: {"path": address}
    )
    trigger.refresh(
        {
            "mode": mode,
            "max_refs": 3,
            "bindings": [
                {
                    "name": "画风",
                    "words": ["水彩"],
                    "ref_ids": ["ref-aaaaaaaaaaaa"],
                    "ref_addresses": list(addresses),
                    "prompt_append": "转为水彩风格",
                    "enabled": True,
                }
            ],
        }
    )
    return trigger


@pytest.mark.asyncio
async def test_keyword_auto_preserves_remote_addresses(make_env, tmp_path):
    env = await make_env()
    image = tmp_path / "画风 1.png"
    addresses = ["http://img.test/a.png", "https://img.test/b.png?size=2"]
    env.plugin.keyword_trigger = _keyword_trigger_stub(image, addresses=addresses)
    request, error = await llm_tools._prepare_single_request(
        env.plugin, new_event(), {}, "画一张水彩风格的猫"
    )
    assert error is None
    assert list(request.reference_images) == [image.as_uri(), *addresses]


@pytest.mark.asyncio
async def test_keyword_injection_gated_off_in_command_mode(make_env, tmp_path):
    env = await make_env()
    env.plugin.keyword_trigger = _keyword_trigger_stub(
        tmp_path / "a.png", mode="command"
    )
    request, error = await llm_tools._prepare_single_request(
        env.plugin, new_event(), {}, "画一张水彩风格的猫"
    )
    assert error is None
    assert list(request.reference_images) == []
    assert request.config_value_notice is None


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["llm_tool", "llm_batch"])
async def test_keyword_local_reference_reaches_provider(make_env, tmp_path, source):
    with patch.dict(
        "sys.modules",
        {
            "astrbot.api.message_components": SimpleNamespace(
                At=object, Image=object, Reply=object
            ),
            "tl.tl_utils": SimpleNamespace(
                AvatarManager=object,
                encode_file_to_base64=Mock(),
                is_valid_base64_image_str=lambda value: False,
            ),
        },
    ):
        from tl.image_handler import ImageHandler

    library = tmp_path / "references"
    library.mkdir()
    image = library / "画风 1.png"
    payload = png_bytes()
    image.write_bytes(payload)
    env = await make_env(reference_roots=[library])
    env.plugin.keyword_trigger = _keyword_trigger_stub(image)
    env.plugin.image_generator = ImageGenerator(
        context=None,
        api_client=env.client,
        filter_valid_fn=ImageHandler().filter_valid_reference_images,
        keyword_trigger=env.plugin.keyword_trigger,
    )

    if source == "llm_tool":
        notice = texts(await call(env, prompt="水彩猫"))
        assert "关键词注入" in notice and "画风" in notice
        assert "base64" not in notice.lower() and "data:" not in notice.lower()
    else:
        await call_batch(
            env, tasks=[{"name": "a", "prompt": "水彩猫", "image_count": 1}]
        )

    (job,) = [
        job
        for job in await stored_jobs(env)
        if not job.request.metadata.get("batch_parent")
    ]
    assert job.request.source == source
    assert len(job.request.reference_images) == 1
    (config,) = env.client.configs
    assert config.prompt.endswith("转为水彩风格")
    (reference,) = config.reference_images
    with open(reference, "rb") as handle:
        assert handle.read() == payload


@pytest.mark.asyncio
async def test_cancel_preserve_settled_keeps_result_ready_observer_intact(make_env):
    observer_entered = asyncio.Event()
    observer_release = asyncio.Event()

    class BlockingObserver:
        async def job_result(self, job, result):
            observer_entered.set()
            await observer_release.wait()

    env = await make_env(service_options={"observers": [BlockingObserver()]})
    req = await env.plugin.image_generator.prepare_v2_request(
        event=new_event(),
        v2_service=env.service,
        prompt="a cat",
        reference_images=[],
        avatar_reference=[],
        deadline_seconds=30,
    )
    handle = await env.service.submit(req)
    await asyncio.wait_for(observer_entered.wait(), timeout=2)

    snapshot = await env.service.cancel(handle.job_id, preserve_settled=True)
    assert snapshot.state is JobState.RESULT_READY

    observer_release.set()
    result = await env.service.wait(handle.job_id, timeout=2)
    assert result.state is JobState.SUCCEEDED


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["single", "batch"])
async def test_background_record_survives_cancellation_during_create(make_env, kind):
    gen_gate = asyncio.Event()
    client = GatedClient(gate=gen_gate)
    env = await make_env(client, candidates=batch_candidates())

    create_entered = asyncio.Event()
    create_release = asyncio.Event()
    original_create = env.manager.create

    async def gated_create(*args, **kwargs):
        create_entered.set()
        await create_release.wait()
        return await original_create(*args, **kwargs)

    env.manager.create = gated_create
    event = new_event()
    extras: dict[str, object] = {}
    event.get_extra = extras.get
    event.set_extra = extras.__setitem__

    coro = (
        call(env, event=event)
        if kind == "single"
        else call_batch(
            env,
            event=event,
            tasks=[
                {"name": "a", "prompt": "a", "image_count": 1, "provider": "legacy"}
            ],
        )
    )
    tool_task = asyncio.create_task(coro)
    await asyncio.wait_for(create_entered.wait(), timeout=2)

    tool_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tool_task

    create_release.set()
    gen_gate.set()

    async def settled():
        jobs = await stored_jobs(env)
        records = list(env.manager._records.values())
        return (
            bool(jobs)
            and all(job.state is JobState.SUCCEEDED for job in jobs)
            and len(records) == 1
            and records[0]["status"] == "succeeded"
        )

    await eventually(settled)
    assert event.sent == []
    record = next(iter(env.manager._records.values()))
    assert record["kind"] == kind
    assert "关闭回灌" in record["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "retry_after", "expected_wait"),
    [
        (429, 30.0, "30 秒"),
        (503, 18.2, "19 秒"),
    ],
)
async def test_native_single_failure_includes_upstream_retry_after(
    make_env, status, retry_after, expected_wait
):
    client = GatedClient(
        error=APIError("upstream cooldown", status, "quota", retry_after=retry_after)
    )
    env = await make_env(client)

    result = await call(env)

    assert expected_wait in result
    assert "冷却期内请勿立即重复调用" in result
    (record,) = await env.manager.list_for_session(UMO, limit=2)
    assert record["status"] == "failed"
    assert expected_wait in record["message"]


@pytest.mark.asyncio
async def test_native_batch_partial_and_all_failed_include_retry_after(make_env):
    class _PartialRateLimitClient:
        def __init__(self) -> None:
            self.configs = []

        async def generate_image(self, config, **kwargs):
            self.configs.append(config)
            if config.prompt == "b":
                raise APIError("rate limited", 429, "quota", retry_after=33.0)
            return [f"https://img.test/{config.prompt}.png"], [], None, None

    partial_env = await make_env(
        _PartialRateLimitClient(), candidates=batch_candidates()
    )
    partial_result = await call_batch(
        partial_env,
        tasks=[
            {"name": "a", "prompt": "a", "image_count": 1, "provider": "legacy"},
            {"name": "b", "prompt": "b", "image_count": 1, "provider": "legacy"},
        ],
    )
    assert "成功 1/2 项" in partial_result
    assert "33 秒" in partial_result
    assert "冷却期内请勿立即重复调用" in partial_result

    all_failed_env = await make_env(
        GatedClient(error=APIError("rate limited", 429, "quota", retry_after=40.0)),
        candidates=batch_candidates(),
    )
    all_failed_result = await call_batch(
        all_failed_env,
        tasks=[
            {"name": "a", "prompt": "a", "image_count": 1, "provider": "legacy"},
            {"name": "b", "prompt": "b", "image_count": 1, "provider": "legacy"},
        ],
    )
    assert "40 秒" in all_failed_result
    assert "冷却期内请勿立即重复调用" in all_failed_result


@pytest.mark.asyncio
async def test_quota_fallback_includes_retry_after_for_single_and_batch(scripted):
    error = QuotaExceededError("", details={"scope": "session", "retry_after": 27})
    single_env = scripted(ScriptedService([], submit_error=error))
    single_result = await call(single_env)
    assert "27 秒" in single_result
    assert "冷却期内请勿立即重复调用" in single_result

    batch_service = ScriptedService([], submit_error=error)

    async def fail_submit_batch(*args, **kwargs):
        raise error

    batch_service.submit_batch = fail_submit_batch
    batch_env = scripted(batch_service)
    batch_env.plugin.cfg.provider_candidates = batch_candidates()
    batch_tool = GeminiImageBatchTool(plugin=batch_env.plugin)
    batch_result = await batch_tool.call(
        _context(new_event()),
        tasks=[{"name": "a", "prompt": "a", "image_count": 1, "provider": "legacy"}],
    )
    assert "27 秒" in batch_result
    assert "冷却期内请勿立即重复调用" in batch_result
