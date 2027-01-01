"""提示词模板库：校验、渲染、存储、包、协议，以及快速命令接线。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from tests.test_limit_admission import _command_class, _Event, _Limiter
from tests.test_v2_command_paths import _FakeV2Service, _wire_sender
from tests.test_web_studio_service import _config
from tl.core.errors import QuotaExceededError
from tl.core.results import GenerationResult
from tl.help_renderer import render_text
from tl.image_generator import ImageGenerator
from tl.keyword_trigger import Expansion, KeywordTriggerService
from tl.prompt_templates import (
    PromptTemplateStore,
    TemplateValidationError,
    builtin_template,
    export_package,
    parse_package,
    render_template,
    validate_source_url,
    validate_template_data,
)
from tl.prompt_templates import store as store_module

STAMP = "2026-01-01T00:00:00Z"
FIXTURE = Path(__file__).parent / "fixtures" / "gemini_image_templates.json"


def _item(**overrides):
    data = {
        "id": "local-1",
        "name": "名称",
        "content": "正文",
        "created_at": STAMP,
        "updated_at": STAMP,
    }
    data.update(overrides)
    return data


def _assert_field(payload, field):
    with pytest.raises(TemplateValidationError) as caught:
        validate_template_data(payload)
    assert field in str(caught.value)
    assert "正文" not in str(caught.value) or field == "content"


def test_field_boundaries():
    assert validate_template_data(_item(name="字" * 40)).name == "字" * 40
    _assert_field(_item(name="字" * 41), "name")
    _assert_field(_item(name="  "), "name")
    _assert_field(_item(id="Bad"), "id")
    _assert_field(_item(id="a" * 49), "id")
    cleaned = validate_template_data(
        _item(ai_description="说\n明\u0000", author="作\u0001者\t", name="名\n称")
    )
    assert cleaned.ai_description == "说明"
    assert cleaned.author == "作者"
    assert cleaned.name == "名称"
    assert validate_template_data(_item(content="a" * 8000)).content
    _assert_field(_item(content="a" * 8001), "content")
    _assert_field(_item(content="   "), "content")
    _assert_field(_item(content="有\u0000控制符"), "content")
    for bad in ("{{ input }}", "{{user_input}}", "{{}}", "{{未闭合"):
        _assert_field(_item(content=bad), "content")
    assert validate_template_data(_item(content="{{rows}}x{{cols}} {{input}}")).content
    _assert_field(_item(defaults={"size": "2K"}), "defaults")
    _assert_field(_item(defaults="2K"), "defaults")
    _assert_field(_item(defaults={"resolution": "2k"}), "defaults")
    _assert_field(_item(defaults={"aspect_ratio": "16x9"}), "defaults")
    ok = validate_template_data(
        _item(defaults={"resolution": "12K", "aspect_ratio": "16:9"})
    )
    assert ok.defaults == {"resolution": "12K", "aspect_ratio": "16:9"}
    for value in ("none", "optional", "required"):
        assert validate_template_data(_item(reference=value)).reference == value
    _assert_field(_item(reference="sometimes"), "reference")
    tags = validate_template_data(_item(tags=["a", "a", " b "])).tags
    assert tags == ["a", "b"]
    _assert_field(_item(tags=[str(i) for i in range(11)]), "tags")
    _assert_field(_item(tags=["字" * 21]), "tags")
    assert validate_template_data(_item(tags=["字" * 20])).tags == ["字" * 20]
    _assert_field(_item(nsfw=True), "nsfw")
    assert validate_template_data(_item(nsfw=False, extra=1)).id == "local-1"


@pytest.mark.parametrize(
    "value",
    [
        "http://example.com/",
        "javascript:alert(1)",
        "data:text/html,x",
        "ftp://example.com/",
        "//example.com",
        "example.com",
        "https://",
        "https://localhost/",
        "https://127.0.0.1/",
        "https://[::1]/",
        "https://2130706433/",
        "https://0x7f.1/",
        "https://user:pw@example.com/",
        "https://exa mple.com/",
        "https://example.com/a\tb",
        "https://example.com/a\nb",
        "https://example.com/a\u0000b",
        "https://example.com/" + "a" * 281,
        "https://example.com/" + "字" * 200,
        "https://[::1",
        "https://example.com:99999/",
        "https://example.com:abc/",
        "https://1.2.3.4.5/",
        "https://example.123/",
    ],
)
def test_source_url_rejects(value):
    with pytest.raises(TemplateValidationError) as caught:
        validate_source_url(value)
    message = str(caught.value)
    assert "source_url" in message
    assert value not in message
    assert "pw" not in message


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("   ", None),
        ("\u3000", None),
        (
            "https://ai.google.dev/gemini-api/docs/image-generation?hl=zh-cn#prompting",
            "https://ai.google.dev/gemini-api/docs/image-generation?hl=zh-cn#prompting",
        ),
        ("https://AI.Google.DEV/Docs/Image", "https://ai.google.dev/Docs/Image"),
        ("HTTPS://Example.com/a", "https://example.com/a"),
        ("https://example.com", "https://example.com/"),
        ("  https://example.com/a \n", "https://example.com/a"),
        ("https://中文.中国/", "https://xn--fiq228c.xn--fiqs8s/"),
        ("https://example.com/路径", "https://example.com/%E8%B7%AF%E5%BE%84"),
        ("https://example.com/" + "a" * 280, "https://example.com/" + "a" * 280),
    ],
)
def test_source_url_normalizes(value, expected):
    assert validate_source_url(value) == expected


def test_render_replaces_placeholders_once():
    template = validate_template_data(_item(content="网格{{rows}}*{{cols}}\n{{input}}"))
    rendered = render_template(template, "看到{{rows}}", rows=6, cols=4)
    assert rendered == "网格6*4\n看到{{rows}}"
    plain = validate_template_data(_item(content="只要画面"))
    assert render_template(plain, "") == "只要画面"
    assert render_template(plain, " 一只猫 ") == "只要画面\n用户需求：一只猫"


def test_builtin_figure_templates_require_reference_images():
    assert builtin_template("figure-pvc").reference == "required"
    assert builtin_template("figure-gk").reference == "required"
    for template_id in ("avatar", "poster", "wallpaper", "card", "mobile"):
        assert builtin_template(template_id).reference == "optional"


def test_text_help_marks_figure_reference_requirement():
    rendered = render_text({"total_timeout": 120})
    assert "手办化（需附参考图）" in rendered


@pytest.mark.asyncio
async def test_store_roundtrip_override_and_limits(tmp_path, monkeypatch):
    store = PromptTemplateStore(tmp_path)
    created = await store.create({"name": "海报", "content": "自定义海报"})
    assert (
        created.id
        == "t-" + __import__("hashlib").sha256("海报".encode()).hexdigest()[:8]
    )
    assert created.origin == "local"
    loaded = PromptTemplateStore(tmp_path)
    assert loaded.get(created.id).content == "自定义海报"
    assert [item.id for item in loaded.list_templates()][:9] == [
        item.id for item in loaded.list_templates() if item.origin == "builtin"
    ]
    updated = await store.update(
        "poster", {"content": "覆盖后的海报", "defaults": {"resolution": "4K"}}
    )
    assert updated.content == "覆盖后的海报"
    assert updated.defaults["resolution"] == "4K"
    assert updated.defaults["aspect_ratio"] == "16:9"
    assert store.builtin_override("poster")["defaults"] == {"resolution": "4K"}
    restored = await store.restore_builtin("poster")
    assert restored.content == builtin_template("poster").content
    assert store.builtin_override("poster") == {}
    with pytest.raises(TemplateValidationError):
        await store.delete("poster")
    with pytest.raises(TemplateValidationError):
        await store.create({"id": "poster", "name": "冲突", "content": "x"})
    disabled = await store.set_ai_enabled(created.id, False)
    assert disabled.ai_enabled is False

    monkeypatch.setattr(store_module, "_MAX_LOCAL", 1)
    with pytest.raises(TemplateValidationError, match="1000"):
        await store.create({"name": "另一条", "content": "y"})
    monkeypatch.setattr(store_module, "_MAX_LOCAL", 1000)
    monkeypatch.setattr(store_module, "_MAX_BYTES", 32)
    with pytest.raises(TemplateValidationError, match="8 MB"):
        await store.update(created.id, {"content": "仍然很短但超过测试上限"})
    assert PromptTemplateStore(tmp_path).get(created.id).ai_enabled is False


@pytest.mark.asyncio
async def test_required_builtin_reference_cannot_be_disabled_by_override(tmp_path):
    path = tmp_path / "prompt_templates.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "templates": [],
                "builtin_overrides": {
                    "figure-pvc": {"reference": "optional"},
                    "poster": {"reference": "optional"},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    store = PromptTemplateStore(tmp_path)
    assert store.get("figure-pvc").reference == "required"
    listed = {item.id: item for item in store.list_templates()}
    assert listed["figure-pvc"].reference == "required"
    assert store.get("poster").reference == "optional"

    local = await store.create(
        {"name": "本地模板", "content": "正文", "reference": "optional"}
    )
    assert store.get(local.id).reference == "optional"

    updated = await store.update("figure-pvc", {"reference": "optional"})
    assert updated.reference == "required"
    assert store.builtin_override("figure-pvc")["reference"] == "optional"
    reloaded = PromptTemplateStore(tmp_path)
    assert reloaded.get("figure-pvc").reference == "required"
    assert {item.id: item for item in reloaded.list_templates()}[
        "figure-pvc"
    ].reference == "required"


@pytest.mark.asyncio
async def test_corrupt_file_is_kept_and_newer_schema_is_not_overwritten(tmp_path):
    path = tmp_path / "prompt_templates.json"
    path.write_text("{", encoding="utf-8")
    store = PromptTemplateStore(tmp_path)
    assert store.get("avatar").name == "头像"
    renamed = list(tmp_path.glob("prompt_templates.json.corrupt-*"))
    assert len(renamed) == 1
    assert not path.exists()

    path.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "templates": [_item(content="不能丢")],
                "builtin_overrides": {"poster": {"content": "不能丢"}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    original = path.read_bytes()
    readonly = PromptTemplateStore(tmp_path)
    assert readonly.get("poster").content == builtin_template("poster").content
    with pytest.raises(TemplateValidationError, match="版本过新"):
        await readonly.create({"name": "新", "content": "x"})
    assert path.read_bytes() == original


@pytest.mark.asyncio
async def test_invalid_record_is_skipped_and_concurrent_creates_keep_every_row(
    tmp_path,
):
    path = tmp_path / "prompt_templates.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "templates": [_item(id="good", content="好的"), {"id": "bad"}],
                "builtin_overrides": {"poster": {"content": ""}, "missing": {}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    store = PromptTemplateStore(tmp_path)
    assert store.get("good").content == "好的"
    assert store.get("bad") is None
    assert store.builtin_override("poster") == {}

    fresh = PromptTemplateStore(tmp_path / "concurrent")

    async def create(index):
        return await fresh.create({"name": f"item-{index}", "content": f"c{index}"})

    created = await asyncio.gather(*(create(index) for index in range(20)))
    assert len({item.id for item in created}) == 20
    assert len(PromptTemplateStore(tmp_path / "concurrent").list_templates()) == 29


def test_package_roundtrip_and_item_errors():
    package = json.loads(FIXTURE.read_text(encoding="utf-8"))
    package["templates"][0]["preview"] = "cover.png"
    package["templates"][0]["ai_enabled"] = False
    package["templates"][0]["origin"] = "remote"
    package["templates"][0]["unknown"] = {"ignored": True}
    accepted, errors = parse_package(package)
    assert errors == []
    assert accepted[0].reference == "required"
    assert "{{rows}}" in accepted[0].content and "{{cols}}" in accepted[0].content
    assert accepted[0].author == "示例作者"
    assert accepted[0].source_url.startswith("https://ai.google.dev/")
    assert accepted[0].preview is None
    assert accepted[0].ai_enabled is True
    assert accepted[0].origin == "local"
    exported = export_package(accepted)
    again, again_errors = parse_package(exported)
    assert again_errors == []
    assert [item.content for item in again] == [item.content for item in accepted]
    assert "preview" not in exported["templates"][0]
    assert "ai_enabled" not in exported["templates"][0]

    broken = json.loads(FIXTURE.read_text(encoding="utf-8"))
    broken["templates"][1]["source_url"] = "http://example.com/"
    broken["templates"].append({"name": "缺字段"})
    accepted, errors = parse_package(broken)
    assert [item.id for item in accepted] == [
        "line-sticker",
        "avatar-plain",
        "figure-note",
    ]
    assert [item.index for item in errors] == [1, 4]
    assert "source_url" in errors[0].message
    with pytest.raises(TemplateValidationError):
        parse_package({"format": "other", "version": 1, "templates": []})
    with pytest.raises(TemplateValidationError):
        parse_package(
            {"format": "gemini-image-templates", "version": 1, "templates": [{}] * 501}
        )


@pytest.mark.asyncio
async def test_import_assigns_ids_unless_kept(tmp_path):
    store = PromptTemplateStore(tmp_path)
    package = json.loads(FIXTURE.read_text(encoding="utf-8"))
    package["templates"].append(
        {
            "id": "poster",
            "name": "冲突",
            "content": "x",
            "created_at": STAMP,
            "updated_at": STAMP,
        }
    )
    assigned = await store.import_package(package)
    assert [item["ok"] for item in assigned] == [True, True, True, True, True]
    assert all(
        item["id"] not in {row["id"] for row in package["templates"]}
        for item in assigned
        if item["ok"]
    )
    kept = await store.import_package(package, keep_ids=True)
    assert kept[0]["ok"] is True and kept[0]["id"] == "line-sticker"
    assert kept[-1]["ok"] is False


def _command_plugin(tmp_path):
    plugin = _command_class()()
    plugin.cfg = _config()
    plugin.cfg.preserve_reference_image_size = False
    plugin.cfg.enable_smart_retry = True
    plugin.cfg.enable_sticker_split = False
    plugin.cfg.sticker_grid_rows = plugin.cfg.sticker_grid_cols = 4
    plugin.cfg.quick_mode_overrides = {}
    plugin.rate_limiter = _Limiter()
    plugin.prompt_templates = PromptTemplateStore(tmp_path)
    plugin._ensure_api_client = lambda: plugin.api_client is not None
    plugin.avatar_handler = type("A", (), {})()
    plugin.avatar_handler.should_use_avatar = _async_false
    plugin.avatar_handler.should_use_avatar_for_prompt = _async_false
    plugin.image_handler = type("H", (), {})()
    plugin.image_handler.fetch_images_from_event = _async_refs
    plugin.image_handler.filter_valid_reference_images = lambda values, **kwargs: list(
        values
    )
    plugin._test_v2_service = _CaptureService()
    plugin._ensure_v2_service = lambda: plugin._test_v2_service
    return plugin


async def _async_false(*args, **kwargs):
    return False


async def _async_refs(*args, **kwargs):
    return (["ref.png"], [])


class _CaptureService(_FakeV2Service):
    def __init__(self):
        super().__init__(
            result=GenerationResult(artifacts=("https://img.test/a.png",), text="ok")
        )
        self.request = None

    async def submit(self, request, *, admission=None):
        self.request = request
        return await super().submit(request, admission=admission)


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["一只猫", "2 一只猫", ""])
async def test_quick_figure_without_reference_is_rejected_before_submission(
    tmp_path, prompt
):
    plugin = _command_plugin(tmp_path)
    plugin.api_client = object()
    plugin.image_handler.fetch_images_from_event = AsyncMock(return_value=([], []))
    plugin._check_command_generation_limit = AsyncMock(return_value=(True, None))
    event = _Event()
    event.message_str = ""

    outputs = await _collect(plugin.quick_figure(event, prompt))

    assert len(outputs) == 1
    assert sum("参考图" in item and "手办化" in item for item in outputs) == 1
    assert not any("使用手办化模式生成图像" in item for item in outputs)
    assert plugin._test_v2_service.request is None
    plugin._check_command_generation_limit.assert_not_awaited()


@pytest.mark.asyncio
async def test_quick_figure_keeps_reference_requirement_after_template_override(
    tmp_path,
):
    plugin = _command_plugin(tmp_path)
    plugin.api_client = object()
    plugin.image_handler.fetch_images_from_event = AsyncMock(return_value=([], []))
    plugin._check_command_generation_limit = AsyncMock(return_value=(True, None))
    await plugin.prompt_templates.update("figure-pvc", {"reference": "optional"})
    event = _Event()
    event.message_str = ""

    outputs = await _collect(plugin.quick_figure(event, "一只猫"))

    assert any("参考图" in item and "手办化" in item for item in outputs)
    assert plugin._test_v2_service.request is None
    plugin._check_command_generation_limit.assert_not_awaited()


@pytest.mark.asyncio
async def test_quick_figure_with_reference_submits_additional_text(tmp_path):
    plugin = _command_plugin(tmp_path)
    plugin.api_client = object()
    _wire_sender(plugin)
    event = _Event()
    event.message_str = ""

    outputs = await _collect(plugin.quick_figure(event, "2 一只猫"))

    request = plugin._test_v2_service.request
    assert request is not None
    assert request.reference_images
    assert request.metadata["template_id"] == "figure-gk"
    assert "一只猫" in request.prompt
    assert outputs[0] == "🎨 使用手办化模式生成图像..."
    assert any("生成中" in item for item in outputs)


@pytest.mark.asyncio
async def test_quick_figure_buffers_keyword_notice_before_reference_rejection(tmp_path):
    plugin = _command_plugin(tmp_path)
    plugin.api_client = object()
    plugin.image_handler.fetch_images_from_event = AsyncMock(return_value=([], []))
    plugin.keyword_trigger = KeywordTriggerService(lambda _: None)
    plugin.keyword_trigger.refresh(
        {
            "mode": "auto",
            "bindings": [
                {
                    "words": ["缺图"],
                    "ref_ids": ["ref-aaaaaaaaaaaa"],
                    "prompt_append": "",
                }
            ],
        }
    )
    event = _Event()
    event.message_str = ""

    outputs = await _collect(plugin.quick_figure(event, "缺图"))

    assert not any("使用手办化模式生成图像" in item for item in outputs)
    assert any("⚠️ 关键词注入" in item for item in outputs)
    assert any("参考图" in item and "手办化" in item for item in outputs)
    assert plugin._test_v2_service.request is None


@pytest.mark.asyncio
async def test_quick_figure_keeps_keyword_notice_before_generation(tmp_path):
    plugin = _command_plugin(tmp_path)
    plugin.api_client = object()
    plugin.image_handler.fetch_images_from_event = AsyncMock(return_value=([], []))
    plugin.keyword_trigger = KeywordTriggerService(lambda _: None)
    expansion = Expansion(
        refs=[{"missing": False, "path": "kw.png"}],
        dropped=[{"binding": "绑定", "id": "ref-bbbbbbbbbbbb"}],
    )
    plugin.keyword_trigger.expand_auto = lambda *_args: expansion
    _wire_sender(plugin)
    event = _Event()
    event.message_str = ""

    outputs = await _collect(plugin.quick_figure(event, "一只猫"))

    request = plugin._test_v2_service.request
    assert request is not None
    assert outputs[0] == "🎨 使用手办化模式生成图像..."
    assert "⚠️ 关键词注入" in outputs[1]
    assert any("生成中" in item for item in outputs[2:])


@pytest.mark.asyncio
async def test_quick_figure_limit_rejection_does_not_emit_progress_prompt(tmp_path):
    plugin = _command_plugin(tmp_path)
    plugin.api_client = object()
    plugin._check_command_generation_limit = AsyncMock(
        return_value=(False, "额度已用完提示")
    )
    event = _Event()
    event.message_str = ""

    outputs = await _collect(plugin.quick_figure(event, "一只猫"))

    assert outputs == ["额度已用完提示"]
    assert not any("使用手办化模式生成图像" in item for item in outputs)
    assert plugin._test_v2_service.request is None


@pytest.mark.asyncio
async def test_quick_figure_silent_quota_rejection_is_empty(tmp_path):
    plugin = _command_plugin(tmp_path)
    plugin.api_client = object()
    plugin._test_v2_service.submit = AsyncMock(
        side_effect=QuotaExceededError("", details={"silent": True})
    )
    event = _Event()
    event.message_str = ""

    outputs = await _collect(plugin.quick_figure(event, "一只猫"))

    assert outputs == []
    assert not any("使用手办化模式生成图像" in item for item in outputs)
    plugin._test_v2_service.submit.assert_awaited_once()


@pytest.mark.asyncio
async def test_quick_figure_keeps_preset_size_when_preserving_reference_size(tmp_path):
    plugin = _command_plugin(tmp_path)
    plugin.api_client = object()
    plugin.cfg.preserve_reference_image_size = True
    _wire_sender(plugin)
    event = _Event()
    event.message_str = ""

    await _collect(plugin.quick_figure(event, "一只猫"))

    request = plugin._test_v2_service.request
    assert request is not None
    assert request.resolution == "2K"
    assert request.aspect_ratio == "3:2"
    assert request.metadata["suppress_resolution"] is False


@pytest.mark.asyncio
async def test_quick_modification_still_preserves_reference_size_config(tmp_path):
    plugin = _command_plugin(tmp_path)
    plugin.api_client = object()
    plugin.cfg.preserve_reference_image_size = True
    _wire_sender(plugin)
    event = _Event()
    event.message_str = ""

    await _collect(
        plugin._quick_generate_image(
            event,
            "一只猫",
            is_modification=True,
            override_resolution="2K",
            override_aspect_ratio="3:2",
        )
    )

    request = plugin._test_v2_service.request
    assert request is not None
    assert request.resolution is None
    assert request.aspect_ratio is None
    assert request.metadata["suppress_resolution"] is True


@pytest.mark.asyncio
async def test_quick_figure_accepts_keyword_reference_without_message_image(tmp_path):
    plugin = _command_plugin(tmp_path)
    plugin.api_client = object()
    candidate = plugin.cfg.provider_candidates[0]
    plugin.cfg.provider_candidates = [
        replace(
            candidate,
            settings={**candidate.settings, "max_reference_images": 6},
        )
    ]
    plugin.image_handler.fetch_images_from_event = AsyncMock(return_value=([], []))
    keyword_image = tmp_path / "keyword.png"
    keyword_image.write_bytes(b"fixture")
    plugin.keyword_trigger = KeywordTriggerService(
        lambda _: {"path": str(keyword_image), "label": "参考图"}
    )
    plugin.keyword_trigger.refresh(
        {
            "mode": "auto",
            "bindings": [
                {
                    "words": ["绑定"],
                    "ref_ids": ["ref-aaaaaaaaaaaa"],
                    "prompt_append": "",
                }
            ],
        }
    )
    _wire_sender(plugin)
    event = _Event()
    event.message_str = ""

    await _collect(plugin.quick_figure(event, "绑定"))

    request = plugin._test_v2_service.request
    assert request is not None
    assert str(keyword_image) in request.reference_images
    assert request.metadata["template_id"] == "figure-pvc"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "prompt", "template_id", "rows", "cols"),
    [
        ("quick_avatar", "一只猫", "avatar", 4, 4),
        ("quick_poster", "一只猫", "poster", 4, 4),
        ("quick_wallpaper", "", "wallpaper", 4, 4),
        ("quick_card", "一只猫", "card", 4, 4),
        ("quick_mobile", "一只猫", "mobile", 4, 4),
        ("quick_figure", "一只猫", "figure-pvc", 4, 4),
        ("quick_figure", "2 一只猫", "figure-gk", 4, 4),
        ("quick_sticker", "一只猫", "sticker", 6, 4),
        ("quick_sticker", "简单 一只猫", "sticker-simple", 6, 4),
    ],
)
async def test_quick_commands_render_templates_on_v2_path(
    tmp_path, method, prompt, template_id, rows, cols
):
    plugin = _command_plugin(tmp_path)
    plugin.cfg.sticker_grid_rows, plugin.cfg.sticker_grid_cols = rows, cols
    plugin.api_client = object()
    _wire_sender(plugin)
    event = _Event()
    event.message_str = ""
    outputs = [item async for item in getattr(plugin, method)(event, prompt)]

    assert any("生成" in item for item in outputs)
    rendered_input = "一只猫" if "一只猫" in prompt else ""
    expected = render_template(
        builtin_template(template_id), rendered_input, rows=rows, cols=cols
    )
    request = plugin._test_v2_service.request
    assert request.metadata["template_id"] == template_id
    assert request.prompt == expected
    plugin.generation_tracker.begin.assert_not_awaited()


@pytest.mark.asyncio
async def test_quick_dimensions_follow_override_then_config_then_builtin(tmp_path):
    plugin = _command_plugin(tmp_path)
    plugin.api_client = object()
    _wire_sender(plugin)
    event = _Event()
    event.message_str = ""

    def request_size():
        request = plugin._test_v2_service.request
        return request.resolution, request.aspect_ratio

    await _collect(plugin.quick_avatar(event, "一只猫"))
    assert request_size() == ("1K", "1:1")

    plugin.cfg.quick_mode_overrides = {"avatar": ("2K", "9:16")}
    await _collect(plugin.quick_avatar(event, "一只猫"))
    assert request_size() == ("2K", "9:16")

    await plugin.prompt_templates.update("avatar", {"defaults": {"resolution": "4K"}})
    await _collect(plugin.quick_avatar(event, "一只猫"))
    assert request_size() == ("4K", "9:16")


@pytest.mark.asyncio
@pytest.mark.parametrize("split", [False, True])
async def test_sticker_requires_reference_for_text_only_provider(tmp_path, split):
    plugin = _command_plugin(tmp_path)
    plugin.cfg.enable_sticker_split = split
    candidate = plugin.cfg.provider_candidates[0]
    plugin.cfg.provider_candidates = [replace(candidate, supports_image_edit=False)]
    plugin.api_client = object()
    plugin.image_handler.fetch_images_from_event = AsyncMock(return_value=([], []))
    plugin.keyword_trigger = KeywordTriggerService(lambda _: None)
    binding = {"words": ["线稿"], "prompt_append": "误触"}
    plugin.keyword_trigger.refresh({"mode": "auto", "bindings": [binding]})
    plugin.image_generator = ImageGenerator(
        context=None,
        api_client=plugin.api_client,
        keyword_trigger=plugin.keyword_trigger,
    )
    await plugin.prompt_templates.update("sticker", {"content": "线稿{{input}}"})
    _wire_sender(plugin)
    event = _Event()
    event.message_str = ""
    for prompt in ("一只猫", ""):
        outputs = await _collect(plugin.quick_sticker(event, prompt))
        assert len(outputs) == 2
        assert outputs[0] == "🎨 使用表情包模式生成图像..."
        assert "参考图" in outputs[1]
        assert "生成中" not in outputs[1]
        assert plugin._test_v2_service.request is None


@pytest.mark.asyncio
@pytest.mark.parametrize("split", [False, True])
async def test_sticker_admission_accounts_for_keyword_reference_images(tmp_path, split):
    plugin = _command_plugin(tmp_path)
    plugin.cfg.enable_sticker_split = split
    candidate = plugin.cfg.provider_candidates[0]
    plugin.cfg.provider_candidates = [
        replace(
            candidate,
            supports_image_edit=False,
            settings={**candidate.settings, "max_reference_images": 6},
        )
    ]
    plugin.api_client = object()
    plugin.image_handler.fetch_images_from_event = AsyncMock(
        return_value=(["ref.png"], [])
    )
    keyword_image = tmp_path / "keyword.png"
    keyword_image.write_bytes(b"fixture")
    plugin.keyword_trigger = KeywordTriggerService(
        lambda _: {"path": str(keyword_image), "label": "参考"}
    )
    plugin.keyword_trigger.refresh(
        {
            "mode": "auto",
            "bindings": [
                {
                    "words": ["线稿"],
                    "ref_ids": ["ref-aaaaaaaaaaaa"],
                    "prompt_append": "",
                }
            ],
        }
    )
    plugin.image_generator = ImageGenerator(
        context=None,
        api_client=plugin.api_client,
        keyword_trigger=plugin.keyword_trigger,
    )
    await plugin.prompt_templates.update("sticker", {"content": "线稿{{input}}"})
    _wire_sender(plugin)
    event = _Event()
    event.message_str = ""
    outputs = await _collect(plugin.quick_sticker(event, "线稿猫"))
    assert any("没有匹配本次请求能力的供应商或模型" in item for item in outputs)
    assert not any("生成中" in item for item in outputs)
    assert plugin._test_v2_service.request is None


@pytest.mark.asyncio
async def test_sticker_reference_rule_and_corrupt_store(tmp_path):
    plugin = _command_plugin(tmp_path)

    async def no_images(*args, **kwargs):
        return ([], [])

    plugin.image_handler.fetch_images_from_event = no_images
    event = _Event()
    event.message_str = ""
    outputs = await _collect(plugin.quick_sticker(event, "一只猫"))
    assert "请附上一张清晰的角色参考图（如头像或原表情）后再试。" in outputs[1]

    await plugin.prompt_templates.update("sticker", {"reference": "optional"})
    plugin.api_client = object()
    _wire_sender(plugin)
    outputs = await _collect(plugin.quick_sticker(event, "一只猫"))
    assert "参考图" in outputs[1]
    assert plugin._test_v2_service.request is None

    broken = tmp_path / "broken"
    (broken / "prompt_templates.json").parent.mkdir()
    (broken / "prompt_templates.json").write_text("{", encoding="utf-8")
    plugin.prompt_templates = PromptTemplateStore(broken)
    plugin.api_client = object()
    _wire_sender(plugin)
    plugin.image_handler.fetch_images_from_event = _async_refs
    await _collect(plugin.quick_poster(event, "一只猫"))
    assert plugin._test_v2_service.request.prompt == render_template(
        builtin_template("poster"), "一只猫"
    )


@pytest.mark.asyncio
async def test_sticker_full_image_reuses_filtered_references(tmp_path):
    plugin = _command_plugin(tmp_path)
    plugin.avatar_handler.should_use_avatar = AsyncMock(return_value=True)
    plugin.image_handler.fetch_images_from_event = AsyncMock(
        return_value=(["message.png"], ["avatar.png"])
    )
    filtered = []

    def filter_references(values, *, source):
        filtered.append((source, list(values)))
        return list(values)

    plugin.image_handler.filter_valid_reference_images = filter_references
    plugin.api_client = object()
    _wire_sender(plugin)
    event = _Event()
    event.message_str = ""

    await _collect(plugin.quick_sticker(event, "一只猫"))

    assert plugin.image_handler.fetch_images_from_event.await_count == 1
    assert filtered == [
        ("消息图片", ["message.png"]),
        ("头像", ["avatar.png"]),
    ]
    assert list(plugin._test_v2_service.request.reference_images) == [
        "message.png",
        "avatar.png",
    ]


@pytest.mark.asyncio
async def test_sticker_rejects_empty_reference_snapshot(tmp_path):
    plugin = _command_plugin(tmp_path)
    plugin.avatar_handler.should_use_avatar = AsyncMock(return_value=True)
    plugin.image_handler.fetch_images_from_event = AsyncMock(return_value=([], []))
    filtered = []

    def filter_references(values, *, source):
        filtered.append((source, list(values)))
        return list(values)

    plugin.image_handler.filter_valid_reference_images = filter_references
    plugin.api_client = object()
    _wire_sender(plugin)
    event = _Event()
    event.message_str = ""

    outputs = await _collect(plugin.quick_sticker(event, "一只猫"))

    assert plugin.image_handler.fetch_images_from_event.await_count == 1
    assert filtered == [("消息图片", []), ("头像", [])]
    assert "参考图" in outputs[1]
    assert plugin._test_v2_service.request is None


async def _collect(generator):
    return [item async for item in generator]


@pytest.mark.asyncio
async def test_quick_route_is_parsed_only_before_template_render(tmp_path):
    plugin = _command_plugin(tmp_path)
    plugin.api_client = object()
    _wire_sender(plugin)
    event = _Event()
    event.message_str = ""
    await _collect(plugin.quick_poster(event, "google/image-model 一只猫"))
    request = plugin._test_v2_service.request
    assert (request.provider, request.model) == ("google", "image-model")
    assert "google/image-model" not in request.prompt
    assert request.prompt == render_template(builtin_template("poster"), "一只猫")

    await plugin.prompt_templates.update(
        "figure-pvc", {"content": "image-model {{input}}"}
    )
    await _collect(plugin.quick_figure(event, "1 一只猫"))
    request = plugin._test_v2_service.request
    assert (request.provider, request.model) == (None, None)
    assert request.prompt == "image-model 一只猫"


@pytest.mark.asyncio
async def test_avatar_keyword_uses_the_original_text(tmp_path):
    import sys

    utils = sys.modules["tl.tl_utils"]
    utils.AvatarManager = getattr(utils, "AvatarManager", type("AvatarManager", (), {}))
    utils.download_qq_avatar = getattr(utils, "download_qq_avatar", None)
    import tl.avatar_handler as avatar_module

    avatar_module.logger = type(
        "Logger",
        (),
        {
            "info": staticmethod(lambda *args, **kwargs: None),
            "warning": staticmethod(lambda *args, **kwargs: None),
            "debug": staticmethod(lambda *args, **kwargs: None),
        },
    )()
    plugin = _command_plugin(tmp_path)
    plugin.avatar_handler = avatar_module.AvatarHandler(auto_avatar_reference=True)
    flags = []

    async def fetch(event, include_at_avatars=False):
        flags.append(include_at_avatars)
        return ([], [])

    plugin.image_handler.fetch_images_from_event = fetch
    plugin.api_client = object()
    _wire_sender(plugin)
    event = _Event()
    event.message_str = ""
    event.get_messages = lambda: []
    event.get_self_id = lambda: "bot"
    await _collect(plugin.quick_avatar(event, "一只猫"))
    assert flags == [False]
    flags.clear()
    await _collect(plugin.quick_avatar(event, "我的头像"))
    assert flags == [True]


@pytest.mark.asyncio
async def test_import_without_id_or_timestamps_gets_a_local_id(tmp_path):
    store = PromptTemplateStore(tmp_path)
    package = {
        "format": "gemini-image-templates",
        "version": 1,
        "templates": [{"name": "夜色海报", "content": "只要画面"}],
    }
    accepted, errors = parse_package(package)
    assert errors == []
    assert accepted[0].id == "import-0"
    assert accepted[0].created_at.endswith("Z")
    imported = await store.import_package(package)
    assert imported[0]["ok"] is True
    assert imported[0]["id"] not in {None, "import-0"}
    assert store.get(imported[0]["id"]).content == "只要画面"
    kept = await store.import_package(package, keep_ids=True)
    assert kept[0]["ok"] is False
    assert "id" in kept[0]["error"]
