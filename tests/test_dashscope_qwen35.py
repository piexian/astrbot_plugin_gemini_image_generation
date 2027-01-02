from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tl.api.dashscope import DashScopeProvider, dashscope_reference_cap
from tl.api_types import ApiRequestConfig
from tl.provider_capabilities import candidate_reference_limit, dashscope_capability
from tl.provider_hooks import dashscope_edit_capability
from tl.studio_parameters import generation_fields


class _FakeClient:
    dashscope_settings: dict = {}

    async def _normalize_reference_image_input(
        self, image_input: str, *, image_input_mode: str = "force_base64"
    ) -> tuple[str, str]:
        return "image/png", "BASE64"

    def _request_has_proxy(self, request_config) -> bool:  # noqa: ANN001
        return False

    def _request_http_proxy(self, request_config) -> None:  # noqa: ANN001
        return None


class _LogCapture:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def _record(self, message: str, *args: object) -> None:
        self.messages.append(message % args if args else message)

    def info(self, message: str, *args: object) -> None:
        self._record(message, *args)

    def warning(self, message: str, *args: object) -> None:
        self._record(message, *args)

    def debug(self, message: str, *args: object) -> None:
        self._record(message, *args)

    def clear(self) -> None:
        self.messages.clear()

    @property
    def text(self) -> str:
        return "\n".join(self.messages)


@pytest.fixture
def log_capture(monkeypatch) -> _LogCapture:  # noqa: ANN001
    capture = _LogCapture()
    monkeypatch.setattr("tl.api.dashscope.logger", capture)
    return capture


def _make_config(**overrides) -> ApiRequestConfig:
    values: dict = {
        "model": "",
        "prompt": "draw a cat",
        "api_type": "dashscope",
        "api_key": "test-key",
        "resolution": "2K",
        "aspect_ratio": "1:1",
        "provider_settings": {"model": "wan2.7-image-pro"},
    }
    values.update(overrides)
    return ApiRequestConfig(**values)


async def _payload(**overrides) -> dict:
    request = await DashScopeProvider().build_request(
        client=_FakeClient(), config=_make_config(**overrides)
    )
    return request.payload


def _image_count(payload: dict) -> int:
    content = payload["input"]["messages"][0]["content"]
    return len([item for item in content if "image" in item])


def test_qwen35_edit_gate_and_capability_profile() -> None:
    assert dashscope_edit_capability({"model": "qwen-image-3.5"}) is True
    assert dashscope_edit_capability({"model": "Qwen-Image-3.5"}) is True
    assert dashscope_edit_capability({"model": "wan2.7-image-pro"}) is True
    assert dashscope_edit_capability({"model": "z-image-turbo"}) is False

    candidate = SimpleNamespace(
        model="qwen-image-3.5",
        settings={"model": "qwen-image-3.5"},
        supports_image_edit=True,
    )
    profile = dashscope_capability(candidate)
    assert profile["native_batch_limit"] == 6
    assert profile["parameters"]["resolution"]["enum"] == ["1K", "2K"]
    assert "watermark" in profile["parameters"]
    assert "seed" in profile["parameters"]
    assert "negative_prompt" not in profile["parameters"]

    old_profile = dashscope_capability(
        SimpleNamespace(
            model="qwen-image-3.0-pro",
            settings={"model": "qwen-image-3.0-pro"},
            supports_image_edit=True,
        )
    )
    assert "negative_prompt" in old_profile["parameters"]


def test_qwen35_negative_prompt_hidden_in_studio_generation_fields() -> None:
    from tl.plugin_config import ProviderCandidate

    candidate = ProviderCandidate(
        id="dashscope#1",
        api_type="dashscope",
        settings={"model": "qwen-image-3.5"},
        supports_image_edit=True,
    )

    fields = generation_fields(candidate)
    assert "negative_prompt" not in fields
    assert "negative_prompt" not in dashscope_capability(candidate)["parameters"]

    candidate30 = ProviderCandidate(
        id="dashscope#1",
        api_type="dashscope",
        settings={"model": "qwen-image-3.0-pro"},
        supports_image_edit=True,
    )
    assert "negative_prompt" in generation_fields(candidate30)


@pytest.mark.asyncio
async def test_qwen35_n_is_capped_at_six(log_capture) -> None:  # noqa: ANN001
    assert (await _payload(provider_settings={"model": "qwen-image-3.5", "n": 10}))[
        "parameters"
    ]["n"] == 6
    assert (await _payload(provider_settings={"model": "qwen-image-3.5", "n": 4}))[
        "parameters"
    ]["n"] == 4
    assert (await _payload(provider_settings={"model": "qwen-image-3.5", "n": 1}))[
        "parameters"
    ]["n"] == 1
    assert "越界" in log_capture.text


@pytest.mark.asyncio
async def test_reference_caps_match_dashscope_models() -> None:
    refs = [f"https://example.test/ref_{index}.png" for index in range(12)]
    cases = (
        ("qwen-image-3.5", 10),
        ("qwen-image-2.1-pro", 10),
        ("qwen-image-3.0-pro", 3),
        ("wan2.7-image-pro", 9),
    )
    for model, expected in cases:
        payload = await _payload(
            reference_images=refs,
            image_input_mode="auto",
            provider_settings={"model": model, "max_reference_images": 10},
        )
        assert _image_count(payload) == expected
        assert dashscope_reference_cap(model) == expected


@pytest.mark.asyncio
async def test_qwen35_reference_cap_uses_ten_by_default() -> None:
    refs = [f"https://example.test/ref_{index}.png" for index in range(12)]
    payload = await _payload(
        reference_images=refs,
        image_input_mode="auto",
        provider_settings={"model": "qwen-image-3.5"},
    )
    assert _image_count(payload) == 10


@pytest.mark.parametrize(
    ("model", "configured", "expected"),
    [
        ("qwen-image-3.5", 10, 10),
        ("qwen-image-2.1-pro", 10, 10),
        ("qwen-image-3.0-pro", 10, 3),
        ("wan2.7-image-pro", 10, 9),
    ],
)
def test_candidate_reference_limits_match_provider_caps(
    model: str, configured: int, expected: int
) -> None:
    candidate = SimpleNamespace(
        api_type="dashscope",
        model=model,
        settings={"model": model, "max_reference_images": configured},
        supports_image_edit=True,
    )
    assert candidate_reference_limit(candidate) == expected


def test_dashscope_schema_defaults_and_hints() -> None:
    schema = json.loads(
        (Path(__file__).parents[1] / "_conf_schema.json").read_text(encoding="utf-8")
    )
    items = schema["provider_settings"]["items"]["provider_overrides"]["templates"][
        "dashscope"
    ]["items"]
    assert items["model"]["default"] == "wan2.7-image-pro"
    assert items["max_reference_images"]["default"] == 10
    assert items["force_rgba"]["default"] is False
    assert items["consistent_edit"]["default"] is False
    for key in (
        "model",
        "negative_prompt",
        "prompt_extend",
        "prompt_extend_mode",
        "enable_thinking",
        "max_reference_images",
        "force_rgba",
        "consistent_edit",
    ):
        hint = items[key]["hint"]
        assert "qwen-image-" not in hint
        assert "wan2." not in hint


@pytest.mark.asyncio
async def test_negative_prompt_is_gated_for_qwen35_but_not_qwen30(log_capture) -> None:  # noqa: ANN001
    qwen35 = await _payload(
        provider_settings={
            "model": "qwen-image-3.5",
            "negative_prompt": "low quality",
        }
    )
    assert "negative_prompt" not in qwen35["parameters"]
    assert "不支持 negative_prompt" in log_capture.text

    log_capture.clear()
    qwen30 = await _payload(
        provider_settings={
            "model": "qwen-image-3.0-pro",
            "negative_prompt": "low quality",
        }
    )
    assert qwen30["parameters"]["negative_prompt"] == "low quality"
    assert "不支持 negative_prompt" not in log_capture.text


@pytest.mark.asyncio
async def test_qwen35_agent_mode_works_for_text_and_edit(log_capture) -> None:  # noqa: ANN001
    text = await _payload(
        provider_settings={
            "model": "qwen-image-3.5",
            "prompt_extend": True,
            "prompt_extend_mode": "agent",
            "enable_thinking": False,
        }
    )
    assert text["parameters"]["prompt_extend_mode"] == "agent"
    assert text["parameters"]["enable_thinking"] is False
    assert "agent 改写仅文生图支持" not in log_capture.text

    log_capture.clear()
    edit = await _payload(
        reference_images=["https://example.test/ref.png"],
        image_input_mode="auto",
        provider_settings={
            "model": "qwen-image-3.5",
            "prompt_extend": True,
            "prompt_extend_mode": "agent",
            "enable_thinking": False,
        },
    )
    assert edit["parameters"]["prompt_extend_mode"] == "agent"
    assert edit["parameters"]["enable_thinking"] is False
    assert "agent 改写仅文生图支持" not in log_capture.text


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["qwen-image-3.0-pro", "qwen-image-2.1-pro"])
async def test_old_qwen_agent_mode_falls_back_for_edit(model: str, log_capture) -> None:  # noqa: ANN001
    params = (
        await _payload(
            reference_images=["https://example.test/ref.png"],
            image_input_mode="auto",
            provider_settings={
                "model": model,
                "prompt_extend": True,
                "prompt_extend_mode": "agent",
            },
        )
    )["parameters"]
    assert params["prompt_extend_mode"] == "direct"
    assert "agent 改写仅文生图支持" in log_capture.text


@pytest.mark.asyncio
async def test_force_rgba_is_sent_without_prompt_extend() -> None:
    params = (
        await _payload(
            provider_settings={
                "model": "qwen-image-3.5",
                "prompt_extend": False,
                "force_rgba": True,
            }
        )
    )["parameters"]
    assert params["prompt_extend"] is False
    assert params["force_rgba"] is True
    assert "consistent_edit" not in params
    assert "prompt_extend_mode" not in params
    assert "enable_thinking" not in params

    defaults = (await _payload(provider_settings={"model": "qwen-image-3.5"}))[
        "parameters"
    ]
    assert "force_rgba" not in defaults
    assert "consistent_edit" not in defaults


@pytest.mark.asyncio
async def test_consistent_edit_requires_reference_and_is_mutually_exclusive(
    log_capture,
) -> None:  # noqa: ANN001
    edit = (
        await _payload(
            reference_images=["https://example.test/ref.png"],
            image_input_mode="auto",
            provider_settings={
                "model": "qwen-image-3.5",
                "consistent_edit": True,
            },
        )
    )["parameters"]
    assert edit["consistent_edit"] is True
    assert "force_rgba" not in edit

    log_capture.clear()
    no_reference = (
        await _payload(
            provider_settings={
                "model": "qwen-image-3.5",
                "consistent_edit": True,
            }
        )
    )["parameters"]
    assert "consistent_edit" not in no_reference
    assert "consistent_edit 必须搭配参考图" in log_capture.text

    log_capture.clear()
    both = (
        await _payload(
            reference_images=["https://example.test/ref.png"],
            image_input_mode="auto",
            provider_settings={
                "model": "qwen-image-3.5",
                "force_rgba": True,
                "consistent_edit": True,
            },
        )
    )["parameters"]
    assert both["force_rgba"] is True
    assert "consistent_edit" not in both
    assert "互斥" in log_capture.text


@pytest.mark.asyncio
async def test_consistent_edit_is_ignored_when_references_are_skipped(
    monkeypatch,
) -> None:
    async def _empty_values(*args, **kwargs) -> list[str]:  # noqa: ANN002, ANN003
        return []

    monkeypatch.setattr("tl.api.dashscope.resolve_reference_api_values", _empty_values)
    params = (
        await _payload(
            reference_images=["https://example.test/ref.png"],
            image_input_mode="auto",
            provider_settings={
                "model": "qwen-image-3.5",
                "consistent_edit": True,
            },
        )
    )["parameters"]
    assert "consistent_edit" not in params


@pytest.mark.asyncio
async def test_non_qwen35_models_ignore_new_parameters(log_capture) -> None:  # noqa: ANN001
    params = (
        await _payload(
            reference_images=["https://example.test/ref.png"],
            image_input_mode="auto",
            provider_settings={
                "model": "wan2.7-image-pro",
                "force_rgba": True,
                "consistent_edit": True,
            },
        )
    )["parameters"]
    assert "force_rgba" not in params
    assert "consistent_edit" not in params
    assert "仅 qwen-image-3.5 支持" in log_capture.text

    qwen30 = (
        await _payload(
            provider_settings={"model": "qwen-image-3.0-pro", "force_rgba": True}
        )
    )["parameters"]
    assert "force_rgba" not in qwen30


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model", ["qwen-image-3.5", "qwen-image-3.0-pro", "qwen-image-2.1-pro"]
)
@pytest.mark.parametrize("resolution", ["1K", "2K"])
@pytest.mark.parametrize(
    "ratio",
    [
        "1:1",
        "16:9",
        "4:3",
        "3:2",
        "9:16",
        "4:5",
        "5:4",
        "21:9",
        "3:4",
        "2:3",
        "3:1",
        "4:1",
        "8:1",
        "1:3",
        "1:4",
        "1:8",
    ],
)
async def test_qwen_verified_preset_sizes_stay_within_official_bounds(
    model: str, resolution: str, ratio: str
) -> None:
    params = (
        await _payload(
            resolution=resolution,
            aspect_ratio=ratio,
            provider_settings={"model": model},
        )
    )["parameters"]
    width, height = (int(value) for value in params["size"].split("*"))
    assert width % 16 == 0
    assert height % 16 == 0
    assert 512 * 512 <= width * height <= 2048 * 2048
    assert width <= height * 8
    assert height <= width * 8


@pytest.mark.asyncio
async def test_qwen35_4k_resolution_downgrades_and_suppression() -> None:
    square = (
        await _payload(
            resolution="4K",
            aspect_ratio="1:1",
            provider_settings={"model": "qwen-image-3.5"},
        )
    )["parameters"]
    assert square["size"] == "2048*2048"

    wide = (
        await _payload(
            resolution="4K",
            aspect_ratio="16:9",
            reference_images=["https://example.test/ref.png"],
            image_input_mode="auto",
            provider_settings={"model": "qwen-image-3.5"},
        )
    )["parameters"]
    assert wide["size"] == "2688*1536"

    suppressed = (
        await _payload(
            suppress_resolution=True,
            provider_settings={"model": "qwen-image-3.5"},
        )
    )["parameters"]
    assert "size" not in suppressed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "custom_size", "expected"),
    [
        ("qwen-image-3.5", "2K", "2048*2048"),
        ("qwen-image-3.5", "4K", "2048*2048"),
        ("wan2.7-image-pro", "2K", "2K"),
        ("qwen-image-3.5", "4096*4096", "2048*2048"),
        ("qwen-image-3.5", "256*256", "2048*2048"),
        ("qwen-image-3.5", "4096*512", "4096*512"),
        ("qwen-image-3.5", "2048*1024", "2048*1024"),
        ("qwen-image-2.0", "4096*4096", "4096*4096"),
    ],
)
async def test_dashscope_custom_size_rules(
    model: str, custom_size: str, expected: str
) -> None:
    params = (
        await _payload(
            provider_settings={
                "model": model,
                "size_mode": "custom",
                "custom_size": custom_size,
            }
        )
    )["parameters"]
    assert params["size"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "model",
        "reference_images",
        "enable_sequential",
        "custom_size",
        "expected",
        "expect_downgrade",
    ),
    [
        ("wan2.7-image", None, False, "4K", "2K", True),
        ("wan2.7-image-pro", ["https://example.test/ref.png"], False, "4K", "2K", True),
        ("wan2.7-image-pro", None, True, "4K", "2K", True),
        ("wan2.7-image-pro", None, False, "4K", "4K", False),
        ("wan2.7-image", None, False, "2K", "2K", False),
    ],
)
async def test_wan27_shorthand_respects_max_tier(
    model: str,
    reference_images: list[str] | None,
    enable_sequential: bool,
    custom_size: str,
    expected: str,
    expect_downgrade: bool,
    log_capture,
) -> None:  # noqa: ANN001
    overrides: dict[str, object] = {
        "provider_settings": {
            "model": model,
            "size_mode": "custom",
            "custom_size": custom_size,
            "enable_sequential": enable_sequential,
        }
    }
    if reference_images:
        overrides["reference_images"] = reference_images
        overrides["image_input_mode"] = "auto"

    params = (await _payload(**overrides))["parameters"]

    assert params["size"] == expected
    if expect_downgrade:
        assert "分辨率上限为 2K，已从 4K 降档" in log_capture.text
