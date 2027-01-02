from __future__ import annotations

import pytest

from tl import plugin_config
from tl.api_types import ApiRequestConfig
from tl.openai_image_size import validate_custom_size
from tl.tl_api import GeminiAPIClient


class _DummyLogger:
    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.errors: list[str] = []
        self.infos: list[str] = []

    def warning(self, message: str) -> None:
        self.warnings.append(message)

    def debug(self, message: str) -> None:
        return None

    def info(self, message: str) -> None:
        self.infos.append(message)

    def error(self, message: str) -> None:
        self.errors.append(message)


@pytest.fixture
def logger(monkeypatch):
    stub = _DummyLogger()
    monkeypatch.setattr(plugin_config, "logger", stub)
    monkeypatch.setattr("tl.provider_hooks._logger", lambda: stub)
    return stub


def test_invalid_custom_size_does_not_block_plugin_load(logger) -> None:
    settings = {"size_mode": "custom", "custom_size": "2048×1080"}

    plugin_config._validate_openai_images_settings(settings)

    assert settings["size_mode"] == "custom"
    assert settings["custom_size"] == "2048x1080"
    assert any("16 的倍数" in message for message in logger.warnings)


def test_no_valid_provider_records_error(logger) -> None:
    cfg = plugin_config.ConfigLoader(
        {
            "provider_settings": {
                "provider_polling": ["unknown"],
                "provider_overrides": [
                    {"__template_key": "unknown", "api_keys": ["x"]},
                ],
            }
        }
    ).load()

    assert cfg.provider_candidates == []
    assert any(
        "未找到任何有效供应商配置" in message for message in cfg.provider_config_errors
    )


def test_provider_entries_require_name_model_and_keys(logger) -> None:
    cfg = plugin_config.ConfigLoader(
        {
            "provider_settings": {
                "provider_overrides": [
                    {"api_keys": ["x"], "model": "missing-name"},
                    {"__template_key": "google", "api_keys": ["x"]},
                    {
                        "__template_key": "openai",
                        "model": "missing-keys",
                        "api_keys": [],
                    },
                ]
            }
        }
    ).load()

    joined_errors = "\n".join(cfg.provider_config_errors)
    assert "缺少供应商名称" in joined_errors
    assert "google 第 1 条配置缺少模型" in joined_errors
    assert "openai 第 1 条配置缺少 api_keys" in joined_errors
    assert "未找到任何有效供应商配置" in joined_errors


def test_openai_images_generations_only_marks_candidate_not_edit_capable(
    logger,
) -> None:
    cfg = plugin_config.ConfigLoader(
        {
            "provider_settings": {
                "provider_overrides": [
                    {
                        "__template_key": "openai_images",
                        "api_keys": ["img-key"],
                        "model": "gpt-image-1",
                        "generations_only": True,
                    }
                ]
            }
        }
    ).load()

    assert len(cfg.provider_candidates) == 1
    assert cfg.provider_candidates[0].api_type == "openai_images"
    assert cfg.provider_candidates[0].supports_image_edit is False

    # 新增参数键原样进入候选 settings，不阻断配置加载
    cfg = plugin_config.ConfigLoader(
        {
            "provider_settings": {
                "provider_overrides": [
                    {
                        "__template_key": "openai_images",
                        "api_keys": ["img-key"],
                        "model": "gpt-image-1.5",
                        "complexity": "high",
                        "input_fidelity": "low",
                        "output_format": "gif",
                        "frame_count": 9,
                        "frame_duration_ms": 200,
                        "svg_model": "gpt-image-2.5-flare",
                    }
                ]
            }
        }
    ).load()

    assert len(cfg.provider_candidates) == 1
    new_settings = cfg.provider_candidates[0].settings
    assert new_settings["complexity"] == "high"
    assert new_settings["input_fidelity"] == "low"
    assert new_settings["output_format"] == "gif"
    assert new_settings["frame_count"] == 9
    assert new_settings["frame_duration_ms"] == 200
    assert new_settings["svg_model"] == "gpt-image-2.5-flare"


def test_retired_stepfun_provider_silently_ignored(logger) -> None:
    """旧配置里的 stepfun 条目更新后静默跳过，不报错也不产生候选。"""
    cfg = plugin_config.ConfigLoader(
        {
            "provider_settings": {
                "provider_polling": ["google", "stepfun"],
                "provider_overrides": [
                    {
                        "__template_key": "google",
                        "api_keys": ["x"],
                        "model": "gemini-2.5-flash-image",
                    },
                    {
                        "__template_key": "stepfun",
                        "api_keys": ["y"],
                        "model": "step-image-edit-2",
                    },
                ],
            }
        }
    ).load()

    assert [c.api_type for c in cfg.provider_candidates] == ["google"]
    assert not any("stepfun" in m for m in cfg.provider_config_errors)
    assert not any("未知供应商" in m for m in cfg.provider_config_errors)
    assert logger.errors == []
    assert any("已下线" in m for m in logger.infos)


def test_validate_custom_size_reports_real_constraint_after_normalization() -> None:
    with pytest.raises(ValueError, match="16 的倍数"):
        validate_custom_size("2048×1080")


def test_build_candidate_config_drops_reference_images_when_disabled() -> None:
    candidate = type(
        "Candidate",
        (),
        {
            "id": "google#1",
            "api_type": "google",
            "model": "gemini-3-pro-image-preview",
            "api_base": "",
            "settings": {"max_reference_images": 0},
        },
    )()
    client = GeminiAPIClient(["key"])
    config = ApiRequestConfig(
        model="",
        prompt="test",
        api_type="",
        reference_images=["a", "b"],
    )

    candidate_config = client._build_candidate_config(config, candidate)

    assert candidate_config.reference_images is None


def test_all_entries_disabled_produces_no_candidates() -> None:
    raw = {
        "provider_settings": {
            "provider_overrides": [
                {
                    "__template_key": "google",
                    "priority": 0,
                    "api_keys": ["test-key"],
                    "model": "gemini-3-pro-image-preview",
                    "enabled": False,
                },
                {
                    "__template_key": "google",
                    "priority": 0,
                    "api_keys": ["test-key"],
                    "model": "another",
                    "enabled": False,
                },
            ]
        }
    }
    config = plugin_config.ConfigLoader(raw).load()

    assert config.provider_candidates == []
    assert any("未找到任何有效供应商配置" in e for e in config.provider_config_errors)


def test_disabled_entry_same_provider_type_keeps_channel_active() -> None:
    """同渠道下禁用一条不影响另一条。"""
    raw = {
        "provider_settings": {
            "provider_overrides": [
                {
                    "__template_key": "google",
                    "priority": 10,
                    "api_keys": ["test-key"],
                    "model": "high-prio-disabled",
                    "enabled": False,
                },
                {
                    "__template_key": "google",
                    "priority": 0,
                    "api_keys": ["test-key"],
                    "model": "low-prio-enabled",
                    "enabled": True,
                },
            ]
        }
    }
    config = plugin_config.ConfigLoader(raw).load()

    assert len(config.provider_candidates) == 1
    assert config.provider_candidates[0].model == "low-prio-enabled"
    assert "google" in config.provider_polling


def test_retired_senseaudio_provider_silently_ignored(logger) -> None:
    """旧配置里的 senseaudio 条目更新后静默跳过，不报错也不产生候选。"""
    cfg = plugin_config.ConfigLoader(
        {
            "provider_settings": {
                "provider_polling": ["google", "senseaudio"],
                "provider_overrides": [
                    {
                        "__template_key": "google",
                        "api_keys": ["x"],
                        "model": "gemini-2.5-flash-image",
                    },
                    {
                        "__template_key": "senseaudio",
                        "api_keys": ["y"],
                        "model": "senseaudio-image-2.0-260319",
                    },
                ],
            }
        }
    ).load()

    assert [c.api_type for c in cfg.provider_candidates] == ["google"]
    assert not any("senseaudio" in m for m in cfg.provider_config_errors)
    assert not any("未知供应商" in m for m in cfg.provider_config_errors)
    assert logger.errors == []
    assert any("senseaudio" in m and "已下线" in m for m in logger.infos)
