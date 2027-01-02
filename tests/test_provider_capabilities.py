from __future__ import annotations

from types import SimpleNamespace

import pytest

from tl.api_types import ApiRequestConfig
from tl.plugin_config import ConfigLoader, ProviderCandidate
from tl.provider_capabilities import (
    IMAGE_TO_IMAGE,
    apply_request_overrides,
    candidate_capability,
    routing_mode,
    select_candidates,
)


def _candidate(
    api_type: str,
    model: str,
    *,
    alias: str | None = None,
    supports_edit: bool = True,
    **settings,
) -> ProviderCandidate:
    model_field = "endpoint_id" if api_type == "doubao" else "model"
    values = {model_field: model, "api_keys": ["key"], **settings}
    return ProviderCandidate(
        id=f"{api_type}#1",
        api_type=api_type,
        settings=values,
        supports_image_edit=supports_edit,
        model_alias=alias,
    )


def test_select_candidates_preserves_polling_order_for_shared_alias() -> None:
    candidates = [
        _candidate("xai", "grok-imagine-image", alias="fast"),
        _candidate("openai_images", "gpt-image-1", alias="fast"),
        _candidate("sensenova", "sensenova-u1-fast", supports_edit=False),
    ]

    selected = select_candidates(candidates, model="fast")

    assert [candidate.api_type for candidate in selected] == ["xai", "openai_images"]
    assert routing_mode(model="fast") == "model_polling"


def test_reference_images_and_runtime_parameters_filter_capabilities() -> None:
    candidates = [
        _candidate("sensenova", "sensenova-u1-fast", supports_edit=False),
        _candidate("xai", "grok-imagine-image"),
        _candidate("dashscope", "qwen-image-2.0"),
    ]

    edit_candidates = select_candidates(candidates, has_reference_images=True)
    negative_candidates = select_candidates(
        candidates,
        required_parameters={"negative_prompt"},
    )

    assert [candidate.api_type for candidate in edit_candidates] == ["xai", "dashscope"]
    assert [candidate.api_type for candidate in negative_candidates] == ["dashscope"]
    assert IMAGE_TO_IMAGE not in candidate_capability(candidates[0])["generation_modes"]


def test_request_overrides_use_provider_specific_fields_and_native_limit() -> None:
    candidate = _candidate(
        "minimax",
        "image-01",
        n=2,
        aigc_watermark=True,
    )
    config = ApiRequestConfig(
        model="",
        prompt="test",
        image_count=20,
        watermark=False,
    )

    settings, effective_count = apply_request_overrides(
        config,
        candidate,
        candidate.settings,
    )

    assert effective_count == 9
    assert settings["n"] == 9
    assert settings["aigc_watermark"] is False
    assert candidate.settings["n"] == 2


def test_config_loader_parses_alias_and_batch_limits() -> None:
    config = ConfigLoader(
        {
            "provider_settings": {
                "provider_overrides": [
                    {
                        "__template_key": "xai",
                        "api_keys": ["key"],
                        "model": "grok-imagine-image",
                        "model_alias": "fast",
                    }
                ]
            },
            "image_generation_settings": {
                "batch_max_images_per_task": 12,
                "batch_max_tasks": 30,
                "batch_concurrency": 4,
                "background_task_retention_hours": 48,
            },
        }
    ).load()

    assert config.provider_candidates[0].model_alias == "fast"
    assert config.batch_max_images_per_task == 12
    assert config.batch_max_tasks == 30
    assert config.batch_concurrency == 4
    assert config.background_task_retention_hours == 48


@pytest.mark.parametrize(
    ("candidate", "expected_limit"),
    [
        (_candidate("xai", "grok-imagine-image"), 10),
        (_candidate("minimax", "image-01"), 9),
        (
            _candidate(
                "sensenova",
                "sensenova-u1-fast",
                supports_edit=False,
            ),
            1,
        ),
        (
            _candidate(
                "doubao",
                "doubao-seedream",
                sequential_image_generation="auto",
                sequential_max_images=12,
            ),
            12,
        ),
        (
            _candidate(
                "doubao",
                "doubao-seedream-5.0-pro",
                sequential_image_generation="auto",
                sequential_max_images=12,
            ),
            1,
        ),
        (
            _candidate(
                "doubao",
                "ep-20260628-seedream-pro",
                model_capability="seedream_5_pro",
                sequential_image_generation="auto",
                sequential_max_images=12,
            ),
            1,
        ),
        (_candidate("dashscope", "wan2.7-image"), 4),
        (
            _candidate(
                "dashscope",
                "wan2.7-image-pro",
                enable_sequential=True,
            ),
            12,
        ),
        (_candidate("dashscope", "qwen-image-2.0"), 6),
        (_candidate("dashscope", "other-image-model"), 1),
        (_candidate("google", "gemini-image"), 1),
    ],
)
def test_native_batch_limits(candidate, expected_limit: int) -> None:
    assert candidate_capability(candidate)["native_batch_limit"] == expected_limit


def test_provider_specific_optional_parameter_capabilities() -> None:
    minimax = candidate_capability(_candidate("minimax", "image-01"))
    dashscope_wan = candidate_capability(_candidate("dashscope", "wan2.7-image-pro"))
    dashscope_qwen = candidate_capability(_candidate("dashscope", "qwen-image-2.0"))
    doubao_pro = candidate_capability(
        _candidate(
            "doubao",
            "doubao-seedream-5.0-pro",
            sequential_image_generation="auto",
        )
    )

    assert doubao_pro["parameters"]["image_count"]["native_request_maximum"] == 1
    assert doubao_pro["native_batch_limit"] == 1
    assert "watermark" in minimax["parameters"]
    assert "negative_prompt" not in dashscope_wan["parameters"]
    assert "negative_prompt" in dashscope_qwen["parameters"]


def test_dashscope_zimage_omits_watermark_capability() -> None:
    """z-image 纯文生图最小参数集：不声明 watermark，显式 watermark 请求不可路由。"""
    zimage = candidate_capability(_candidate("dashscope", "z-image-turbo"))
    assert "watermark" not in zimage["parameters"]
    assert "watermark" not in zimage["request_setting_map"]
    assert "negative_prompt" not in zimage["parameters"]

    wan = candidate_capability(_candidate("dashscope", "wan2.7-image-pro"))
    assert "watermark" in wan["parameters"]

    candidates = [_candidate("dashscope", "z-image-turbo")]
    assert select_candidates(candidates, required_parameters={"watermark"}) == []


def test_gemini_image_capability_family_layering() -> None:
    """Google 系图像模型按家族声明能力分层，不支持的参数进 unsupported_settings。"""
    from tl.provider_capabilities import gemini_image_capability

    def _cap(model):
        candidate = SimpleNamespace(
            id="google#1",
            api_type="google",
            model=model,
            supports_image_edit=True,
            settings={"model": model, "api_keys": ["k"]},
        )
        return gemini_image_capability(candidate)

    lite = _cap("gemini-3.1-flash-lite-image")
    assert lite["parameters"]["resolution"]["enum"] == ["1K"]
    assert lite["unsupported_settings"] == {
        "enable_grounding",
        "image_search",
        "background",
    }

    flash31 = _cap("gemini-3.1-flash-image")
    assert flash31["parameters"]["resolution"]["enum"] == ["1K", "2K", "4K"]
    assert flash31["unsupported_settings"] == {"background"}

    pro = _cap("gemini-3-pro-image")
    assert pro["parameters"]["resolution"]["enum"] == ["1K", "2K", "4K"]

    assert pro["unsupported_settings"] == {"background", "thinking_level"}
    legacy = _cap("gemini-2.5-flash-image")
    # base 合并会保留 resolution 键：隐藏由 generation_fields 按 unsupported_settings 实现
    assert "resolution" in legacy["unsupported_settings"]
    assert legacy["unsupported_settings"] == {
        "resolution",
        "enable_grounding",
        "image_search",
        "background",
        "thinking_level",
    }


def test_generation_fields_hides_unsupported_settings(tmp_path) -> None:
    """lite 候选的工作台字段不含 enable_grounding/image_search，分辨率仅 1K。"""
    from tl.plugin_config import ProviderCandidate
    from tl.studio_parameters import (
        generation_fields,
        validate_generation_settings,
    )

    candidate = ProviderCandidate(
        id="vertex#1",
        api_type="vertex",
        settings={
            "api_keys": ["k"],
            "model": "gemini-3.1-flash-lite-image",
            "resolution": "1K",
            "enable_grounding": False,
        },
    )
    fields = generation_fields(candidate)

    assert "enable_grounding" not in fields
    assert "image_search" not in fields
    assert fields["resolution"]["enum"] == ["1K"]

    with pytest.raises(ValueError, match="不允许临时覆盖参数"):
        validate_generation_settings(candidate, {"enable_grounding": True})


def test_gemini_nano_banana_family_capabilities_and_studio_validation() -> None:
    from tl.provider_capabilities import gemini_image_capability, gemini_image_family
    from tl.studio_parameters import validate_generation_settings

    assert gemini_image_family("gemini-nano-banana-3") == "nb3"
    assert gemini_image_family("gemini-nano-banana-3-preview") == "nb3"
    assert gemini_image_family("gemini-nano-banana-30") == "unknown"
    assert gemini_image_family("gemini-nano-banana-3.1") == "unknown"
    assert gemini_image_family("gemini-nano-banana-2.1") == "nb21"
    assert gemini_image_family("gemini-nano-banana-2.1-preview") == "nb21"
    assert gemini_image_family("gemini-nano-banana-2.10") == "unknown"
    assert gemini_image_family("gemini-3.1-flash-image") == "flash31"
    assert gemini_image_family("gemini-3.1-flash-lite-image") == "lite"
    assert gemini_image_family("gemini-3-pro-image") == "pro"
    assert gemini_image_family("gemini-2.5-flash-image") == "legacy2_5"

    def _cap(model: str) -> dict:
        candidate = SimpleNamespace(
            id="google#1",
            api_type="google",
            model=model,
            supports_image_edit=True,
            settings={"model": model, "api_keys": ["k"]},
        )
        return gemini_image_capability(candidate)

    nb3 = _cap("gemini-nano-banana-3-preview")
    assert nb3["parameters"]["resolution"]["enum"] == ["1K", "2K", "4K", "8K"]
    assert "0.5K" not in nb3["parameters"]["resolution"]["enum"]
    assert len(nb3["parameters"]["aspect_ratio"]["enum"]) == 14
    assert {"1:4", "1:8", "4:1", "8:1"}.issubset(
        nb3["parameters"]["aspect_ratio"]["enum"]
    )
    assert "unsupported_settings" not in nb3

    nb21 = _cap("gemini-nano-banana-2.1")
    assert nb21["parameters"]["resolution"]["enum"] == ["1K", "2K", "4K"]
    assert "8K" not in nb21["parameters"]["resolution"]["enum"]
    assert len(nb21["parameters"]["aspect_ratio"]["enum"]) == 14
    assert nb21["unsupported_settings"] == {"background"}

    lite = _cap("gemini-3.1-flash-lite-image")
    assert lite["parameters"]["resolution"]["enum"] == ["1K"]
    assert lite["unsupported_settings"] == {
        "enable_grounding",
        "image_search",
        "background",
    }
    legacy = _cap("gemini-2.5-flash-image")
    assert legacy["unsupported_settings"] == {
        "resolution",
        "enable_grounding",
        "image_search",
        "background",
        "thinking_level",
    }
    pro = _cap("gemini-3-pro-image")
    assert pro["parameters"]["resolution"]["enum"] == ["1K", "2K", "4K"]
    assert len(pro["parameters"]["aspect_ratio"]["enum"]) == 14
    assert {"1:4", "1:8", "4:1", "8:1"}.issubset(
        pro["parameters"]["aspect_ratio"]["enum"]
    )
    assert pro["unsupported_settings"] == {"background", "thinking_level"}
    flash31 = _cap("gemini-3.1-flash-image")
    assert flash31["parameters"]["resolution"]["enum"] == ["1K", "2K", "4K"]
    assert len(flash31["parameters"]["aspect_ratio"]["enum"]) == 14
    assert flash31["unsupported_settings"] == {"background"}

    nb3_candidate = _candidate("google", "gemini-nano-banana-3")
    assert validate_generation_settings(
        nb3_candidate, {"resolution": "8K", "background": "transparent"}
    ) == {"resolution": "8K", "background": "transparent"}
    with pytest.raises(ValueError):
        validate_generation_settings(nb3_candidate, {"resolution": "0.5K"})
    with pytest.raises(ValueError):
        validate_generation_settings(
            _candidate("google", "gemini-nano-banana-2.1"), {"resolution": "8K"}
        )
    with pytest.raises(ValueError):
        validate_generation_settings(nb3_candidate, {"background": "invalid"})


def test_gemini_interactions_generation_fields_for_nano_banana() -> None:
    from tl.studio_parameters import generation_fields, validate_generation_settings

    nb3 = _candidate("gemini_interactions", "gemini-nano-banana-3")
    fields = generation_fields(nb3)
    assert fields["thinking_level"]["enum"] == ["", "minimal", "medium", "high"]
    assert "background" in fields
    assert validate_generation_settings(
        nb3, {"thinking_level": "medium", "background": "transparent"}
    ) == {"thinking_level": "medium", "background": "transparent"}

    nb21 = _candidate("gemini_interactions", "gemini-nano-banana-2.1")
    fields = generation_fields(nb21)
    assert fields["thinking_level"]["enum"] == ["", "minimal", "medium", "high"]
    assert validate_generation_settings(nb21, {"thinking_level": "medium"}) == {
        "thinking_level": "medium"
    }
    assert "background" not in fields
    with pytest.raises(ValueError):
        validate_generation_settings(nb21, {"background": "transparent"})


@pytest.mark.parametrize(
    "model",
    [
        "gemini-3.1-flash-image",
        "gemini-3.1-flash-lite-image",
    ],
)
def test_gemini_interactions_generation_fields_limit_legacy_models(model: str) -> None:
    from tl.studio_parameters import generation_fields, validate_generation_settings

    candidate = _candidate("gemini_interactions", model)
    fields = generation_fields(candidate)
    assert fields["thinking_level"]["enum"] == ["", "minimal", "high"]
    with pytest.raises(ValueError):
        validate_generation_settings(candidate, {"thinking_level": "medium"})
    assert validate_generation_settings(candidate, {"thinking_level": "high"}) == {
        "thinking_level": "high"
    }
    assert "background" not in fields
    with pytest.raises(ValueError):
        validate_generation_settings(candidate, {"background": "transparent"})


def test_gemini_generation_fields_follow_template_and_unknown_family() -> None:
    from tl.provider_capabilities import gemini_image_family
    from tl.studio_parameters import generation_fields

    google_nb3 = generation_fields(_candidate("google", "gemini-nano-banana-3"))
    assert "thinking_level" not in google_nb3
    assert "background" in google_nb3

    google_pro = generation_fields(_candidate("google", "gemini-3-pro-image"))
    assert "background" not in google_pro

    custom = _candidate("google", "custom-model-x")
    assert gemini_image_family(custom.settings["model"]) == "unknown"
    assert "background" not in generation_fields(custom)


@pytest.mark.parametrize("api_type", ["google", "vertex", "gemini_interactions"])
def test_gemini_pro_channel_parameter_capabilities(api_type: str) -> None:
    from tl.provider_capabilities import candidate_capability
    from tl.studio_parameters import generation_fields, validate_generation_settings

    candidate = _candidate(api_type, "gemini-3-pro-image")
    capability = candidate_capability(candidate)

    assert "thinking_level" not in capability["parameters"]
    assert capability["unsupported_settings"] == {"background", "thinking_level"}
    ratios = capability["parameters"]["aspect_ratio"]["enum"]
    if api_type == "gemini_interactions":
        # 与 gemini_interactions 运行时仅放行 3.1 系 / Nano Banana 极端比例保持一致
        assert len(ratios) == 10
        assert "1:4" not in ratios
        fields = generation_fields(candidate)
        assert "thinking_level" not in fields
        with pytest.raises(ValueError):
            validate_generation_settings(candidate, {"thinking_level": "high"})
    else:
        assert len(ratios) == 14
        assert {"1:4", "1:8", "4:1", "8:1"}.issubset(ratios)


def test_minimax_capability_model_aware() -> None:
    from tl.provider_capabilities import minimax_capability

    def _cap(model):
        candidate = SimpleNamespace(
            id="minimax#1",
            api_type="minimax",
            model=model,
            supports_image_edit=False,
            settings={"model": model, "api_keys": ["k"]},
        )
        return minimax_capability(candidate)

    assert "21:9" in _cap("image-01")["parameters"]["aspect_ratio"]["enum"]
    assert "21:9" not in _cap("image-01-live")["parameters"]["aspect_ratio"]["enum"]
    assert _cap("image-01-live")["parameters"]["resolution"]["enum"] == ["1K"]
