"""在隔离的 AstrBot 4.30.4 上安装发布包并验证切图命令和跨插件调用。"""

import asyncio
import base64
import json
import os
import shutil
import zlib
from importlib import import_module
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image, ImageOps

PLUGIN = "astrbot_plugin_gemini_image_generation"
PROVIDER = f"piexian/{PLUGIN}"
CONSUMER = "image_service_consumer"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / CONSUMER


def _invoke_command(ctx, plugin_name, name, text, components):
    from astrbot.api.event import AstrMessageEvent
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata
    from astrbot.core.star.filter.command import CommandFilter
    from astrbot.core.star.star_manager import star_handlers_registry

    plugin = ctx.get_registered_star(plugin_name)
    handlers = star_handlers_registry.get_handlers_by_module_name(plugin.module_path)
    handler = next(item for item in handlers if item.handler_name == name)
    command = next(f for f in handler.event_filters if isinstance(f, CommandFilter))
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.sender = MessageMember(user_id="tester", nickname="tester")
    message.self_id = "bot"
    message.message = components
    event = AstrMessageEvent(
        text, message, PlatformMetadata("probe", "probe", "probe"), "test"
    )
    event.is_at_or_wake_command = True
    assert command.filter(event, ctx.get_config())
    return event, handler.handler(event, **event.get_extra("parsed_params"))


async def _command_result(ctx, text):
    _, results = _invoke_command(ctx, CONSUMER, "draw", text, [])
    return (await anext(results)).get_plain_text()


async def _callback_record(service, task_id):
    async with asyncio.timeout(5):
        while True:
            record = await service.get_task(task_id, plugin_id=CONSUMER)
            if record["callback_status"] not in {"pending", "running"}:
                return record
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_install_call_callback_and_reload(tmp_path, monkeypatch):
    upload = tmp_path / "plugin.zip"
    shutil.copyfile(os.environ["GEMINI_PLUGIN_ZIP"], upload)
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    monkeypatch.setenv("ASTRBOT_DISABLE_METRICS", "1")
    monkeypatch.setenv("HOME", str(tmp_path))

    from astrbot.api.message_components import File, Nodes
    from astrbot.api.message_components import Image as AstrImage
    from astrbot.api.star import ServiceUnavailableError
    from astrbot.core import astrbot_config, db_helper
    from astrbot.core.config.default import VERSION
    from astrbot.core.core_lifecycle import AstrBotCoreLifecycle
    from astrbot.core.log import LogBroker
    from astrbot.core.utils import llm_metadata

    assert VERSION == "4.30.4"
    astrbot_config["log_level"] = "WARNING"
    entered, release = asyncio.Event(), asyncio.Event()
    png = BytesIO()
    Image.new("RGB", (16, 16), "green").save(png, "PNG")
    prompts = []

    async def generate(request):
        body = await request.json()
        prompts.append(body["prompt"])
        entered.set()
        await release.wait()
        return web.json_response(
            {"data": [{"b64_json": base64.b64encode(png.getvalue()).decode()}]}
        )

    async def models(request):
        return web.json_response({})

    app = web.Application()
    app.router.add_post("/v1/images/generations", generate)
    app.router.add_get("/models", models)
    async with TestServer(app) as server, asyncio.timeout(120):
        monkeypatch.setattr(
            llm_metadata, "LLM_METADATA_URLS", (str(server.make_url("/models")),)
        )
        host = AstrBotCoreLifecycle(LogBroker(), db_helper)
        await host.initialize()
        try:
            manager, ctx = host.plugin_manager, host.star_context
            await manager.install_plugin_from_file(str(upload))
            first = await ctx.service.require(PROVIDER, "image-generation", timeout=0)
            assert ctx.get_registered_star(PLUGIN).services == ["image-generation"]
            assert (await first.get_status())["reason"] == "not_configured"
            assert not hasattr(ctx.get_registered_star(PLUGIN).star_cls, "get_service")

            config_path = tmp_path / "data" / "config" / f"{PLUGIN}_config.json"
            config = json.loads(config_path.read_text(encoding="utf-8-sig"))
            config["provider_settings"]["provider_overrides"] = [
                {
                    "__template_key": "openai_images",
                    "model": "gpt-image-1",
                    "api_keys": ["local-fixture"],
                    "api_base": str(server.make_url("/v1")),
                }
            ]
            config["image_generation_settings"].update(
                generation_max_concurrency=1, generation_max_queue_size=1
            )
            config_path.write_text(json.dumps(config), encoding="utf-8-sig")
            assert await manager.reload(PLUGIN) == (True, None)
            with pytest.raises(ServiceUnavailableError):
                await first.get_status()
            service = await ctx.service.require(PROVIDER, "image-generation", timeout=0)
            assert (await service.wait_ready(timeout=3))["accepting_tasks"]
            assert (await service.capabilities())["candidates"][0][
                "model"
            ] == "gpt-image-1"

            plugin = ctx.get_registered_star(PLUGIN).star_cls

            sheet = Image.new("RGB", (400, 400), "white")
            colors = [(50 + 8 * i, 180, 160) for i in range(16)]
            for i, color in enumerate(colors):
                x, y = 100 * (i % 4) + 50, 100 * (i // 4) + 50
                sheet.paste(color, (x - 16, y - 16, x + 16, y + 16))
            artwork = sheet.copy()
            artwork.paste((255, 210, 90), (0, 0, 400, 24))
            for grid in (sheet, artwork):
                for edge in (100, 200, 300):
                    grid.paste("black", (edge - 4, 0, edge + 4, 400))
                    grid.paste("black", (0, edge - 4, 400, edge + 4))
            framed = ImageOps.expand(sheet, border=12, fill="black")
            thick_frame = ImageOps.expand(sheet.crop((24, 24, 376, 376)), 24, "black")

            def encode(image, fmt, **options):
                buffer = BytesIO()
                image.save(buffer, fmt, **options)
                return buffer.getvalue()

            def split(text, image=sheet):
                data = image if isinstance(image, bytes) else encode(image, "PNG")
                images = [AstrImage.fromBytes(data)]
                event, results = _invoke_command(
                    ctx, PLUGIN, "split_image_command", text, images
                )
                event.send = AsyncMock()
                return event, results

            _, results = _invoke_command(
                ctx, PLUGIN, "split_image_command", "切图 2 13", []
            )
            (error,) = [result async for result in results]
            assert "最多 25 张" in error.get_plain_text()

            def check_zip(chain, count, *, top_left=None):
                (archive,) = chain
                assert isinstance(archive, File) and archive.name.endswith(".zip")
                with ZipFile(archive.file) as package:
                    assert len(package.namelist()) == count
                    assert package.testzip() is None
                    if top_left is not None:
                        for i, name in enumerate(package.namelist()):
                            with Image.open(BytesIO(package.read(name))) as tile:
                                center = tile.width // 2, tile.height // 2
                                assert tile.getpixel(center) == colors[i]
                                if i == 0:
                                    assert tile.getpixel((0, 0)) == top_left
                                corner = tile.width - 1, tile.height - 1
                                assert tile.getpixel(corner) == white

            white = (255, 255, 255)
            for image in (
                sheet,
                framed,
                thick_frame,
                ImageOps.expand(sheet, 48, "black"),
                artwork,
            ):
                event, results = split("切图", image)
                outputs = [result async for result in results]
                assert len(outputs) == 2
                event.send.assert_awaited_once()
                check_zip(
                    event.send.await_args.args[0].chain,
                    16,
                    top_left=(255, 210, 90) if image is artwork else white,
                )

            dashed = Image.new("RGB", (800, 800), "white")
            for i, color in enumerate(colors):
                x, y = 200 * (i % 4) + 100, 200 * (i // 4) + 100
                dashed.paste(color, (x - 24, y - 24, x + 24, y + 24))
            for edge in (200, 400, 600):
                for start in range(0, 800, 40):
                    stop = min(start + 20, 800)
                    dashed.paste("black", (edge - 2, start, edge + 2, stop))
                    dashed.paste("black", (start, edge - 2, stop, edge + 2))
            dashed = ImageOps.expand(dashed, border=24, fill="black")
            dashed_source = tmp_path / "dashed-grid.png"
            dashed.save(dashed_source)
            image_splitter = import_module("tl.image_splitter")
            dashed_files = image_splitter.split_image(
                str(dashed_source),
                output_dir=str(tmp_path / "dashed-grid-output"),
            )
            assert len(dashed_files) == 16
            for index, file_path in enumerate(dashed_files):
                with Image.open(file_path) as tile:
                    rgb = tile.convert("RGB")
                    center = rgb.width // 2, rgb.height // 2
                    assert rgb.getpixel(center) == colors[index]
                    if index == 0:
                        corners = (
                            (0, 0),
                            (rgb.width - 1, 0),
                            (0, rgb.height - 1),
                            (rgb.width - 1, rgb.height - 1),
                        )
                        assert all(rgb.getpixel(point) == white for point in corners)
                        assert all(
                            rgb.getpixel((x, 0)) == white for x in range(rgb.width)
                        )
                        assert all(
                            rgb.getpixel((0, y)) == white for y in range(rgb.height)
                        )

            noise = Image.new("RGB", (960, 720), (16, 20, 28))
            for index in range(320):
                x = (index * 173 + index * index * 29 + 41) % 956
                y = (index * 251 + index * index * 13 + 17) % 716
                size = 2 + (index * 7) % 7
                color = (
                    72 + (index * 47) % 184,
                    64 + (index * 67) % 192,
                    80 + (index * 83) % 176,
                )
                noise.paste(
                    color,
                    (x, y, min(x + size, 960), min(y + size, 720)),
                )
            noise_counts = []
            for name, image in (
                ("plain", noise),
                ("framed", ImageOps.expand(noise, border=24, fill="black")),
            ):
                noise_source = tmp_path / f"{name}-noise.png"
                image.save(noise_source)
                noise_files = image_splitter.split_image(
                    str(noise_source),
                    output_dir=str(tmp_path / f"{name}-noise-output"),
                )
                noise_counts.append(len(noise_files))
            assert noise_counts[0] == noise_counts[1]
            assert noise_counts[0] != 16

            for fmt, suffix in (
                ("JPEG", b""),
                ("JPEG", b"extra metadata"),
                ("PNG", b""),
                ("WEBP", b""),
                ("GIF", b""),
                ("GIF", b"\x00" * 8),
            ):
                data = encode(sheet, fmt) + suffix
                event, results = split("切图 2 2", data)
                progress, _ = [result async for result in results]
                assert "2x2" in progress.get_plain_text()
                event.send.assert_awaited_once()
                tiles = event.send.await_args.args[0].chain
                assert len(tiles) == 4
                with Image.open(BytesIO(data)) as original:
                    rgb = original.convert("RGB")
                for index, tile in enumerate(tiles):
                    x, y = index % 2 * 200, index // 2 * 200
                    expected = rgb.getpixel((x + 50, y + 50))
                    with Image.open(tile.path) as piece:
                        assert piece.size == (200, 200)
                        actual = piece.convert("RGB").getpixel((50, 50))
                        assert actual == pytest.approx(expected, abs=2)

            # 宿主会把首个纯数字参数转成整数，需从完整命令还原列数和行数。
            for text, cols, rows, expected_groups in (
                ("切图 3 2", 3, 2, [6]),
                ("切图 32", 3, 2, None),
                ("切图 3x3", 3, 3, None),
                ("切图 5 2", 5, 2, None),
                ("切图 5 5", 5, 5, [9, 9, 7]),
                ("切图 3x2", 3, 2, None),
                ("切图 [CQ:image,file=a[b.png] 4x3", 4, 3, None),
                ("切图 4 2", 4, 2, None),
            ):
                event, results = split(text)
                if expected_groups:
                    event.platform_meta.name = "aiocqhttp"
                if text == "切图 4 2":
                    event.message_obj.raw_message = {
                        "message": [{"type": "text", "data": {"text": text}}],
                        "raw_message": f"/{text}",
                    }
                    event.message_str = "切图"
                event.message_obj.self_id = None
                progress, _ = [result async for result in results]
                assert f"{cols}x{rows}" in progress.get_plain_text()
                event.send.assert_awaited_once()
                slices = event.send.await_args.args[0].chain
                if expected_groups:
                    (forward,) = slices
                    assert isinstance(forward, Nodes)
                    assert all(node.uin == "0" for node in forward.nodes)
                    counts = [len(node.content) for node in forward.nodes]
                    assert counts == expected_groups
                    slices = [c for node in forward.nodes for c in node.content]
                elif cols * rows > 9:
                    check_zip(slices, cols * rows)
                    continue
                assert len(slices) == cols * rows
                assert all(isinstance(item, AstrImage) for item in slices)
                assert all(Path(item.path).is_file() for item in slices)
                with Image.open(slices[0].path) as first:
                    assert first.size == (sheet.width // cols, sheet.height // rows)

            with monkeypatch.context() as patch:
                event, results = split("切图 5 2")
                event.send.side_effect = OSError()
                _, _, error = [result async for result in results]
                assert "压缩包发送失败" in error.get_plain_text()
                event.send.assert_awaited_once()

                source = tmp_path / "sheet.png"
                framed.save(source)
                sticker = import_module(plugin.__module__).sticker
                for failures, message in (
                    ([None, OSError()], "原图预览发送失败"),
                    ([OSError(), None], "压缩包发送失败"),
                ):
                    event.send = AsyncMock(side_effect=failures)
                    sent = sticker._split_and_send(plugin, event, str(source), 0.1)
                    _, _, warning = [result async for result in sent]
                    archive, preview = event.send.await_args_list
                    check_zip(archive.args[0].chain, 16, top_left=white)
                    (original,) = preview.args[0].chain
                    assert original.path == str(source)
                    assert message in warning.get_plain_text()

                event.platform_meta.name = "aiocqhttp"
                event.send = AsyncMock()
                sent = sticker._split_and_send(plugin, event, str(source), 0.1)
                outputs = [result async for result in sent]
                assert len(outputs) == 2
                event.send.assert_awaited_once()
                (forward,) = event.send.await_args.args[0].chain
                assert [len(node.content) for node in forward.nodes] == [1, 9, 7]
                assert forward.nodes[0].content[0].path == str(source)

                crowded = Image.new("RGB", (700, 700), "white")
                for edge in range(100, 700, 100):
                    crowded.paste("black", (edge - 4, 0, edge + 4, 700))
                    crowded.paste("black", (0, edge - 4, 700, edge + 4))
                event, results = split("切图", crowded)
                _, error = [result async for result in results]
                assert "最多 36 张" in error.get_plain_text()
                event.send.assert_not_awaited()

                large = Image.new("RGB", (2049, 2048), "white")
                large.save(source)
                patch.setattr(plugin.cfg, "vision_provider_id", "vision")
                patch.setattr(plugin.vision_handler, "vision_provider_id", "vision")
                vision = AsyncMock(
                    return_value=SimpleNamespace(output_text='{"rows": 7, "cols": 6}')
                )
                patch.setattr(ctx, "llm_generate", vision)
                for command in ("切图", "切图 吸附"):
                    event, results = split(command, large)
                    (error,) = [result async for result in results]
                    assert "图片过大" in error.get_plain_text()
                    event.send.assert_not_awaited()
                sent = sticker._split_and_send(plugin, event, str(source), 0.1)
                warning, original = [result async for result in sent]
                assert "保留原图" in warning.get_plain_text()
                assert original.chain[0].path == str(source)

                for fmt, reason in (
                    ("GIF", "不支持切分动图"),
                    ("PNG", "不支持切分动图"),
                    ("WEBP", "不支持切分动图"),
                    ("AVIF", "不支持 AVIF 格式"),
                ):
                    animated = encode(
                        sheet, fmt, save_all=True, append_images=[artwork]
                    )
                    event, results = split("切图", animated)
                    (error,) = [result async for result in results]
                    assert reason in error.get_plain_text()
                    source.write_bytes(animated)
                    sent = sticker._split_and_send(plugin, event, str(source), 0.1)
                    warning, original = [result async for result in sent]
                    assert "保留原图" in warning.get_plain_text()
                    assert Path(original.chain[0].path).read_bytes() == animated
                    event.send.assert_not_awaited()

                event, results = split("切图 2 2", encode(sheet, "BMP"))
                (error,) = [result async for result in results]
                assert "不支持 BMP 格式" in error.get_plain_text()
                event.send.assert_not_awaited()

                event, results = split("切图", encode(sheet, "AVIF"))
                (error,) = [result async for result in results]
                assert "不支持 AVIF 格式" in error.get_plain_text()
                event.send.assert_not_awaited()

                # 保留有效的 PNG 块校验和，只破坏像素数据的压缩流。
                broken = bytearray(encode(sheet, "PNG"))
                start = broken.index(b"IDAT")
                end = start + 4 + int.from_bytes(broken[start - 4 : start], "big")
                broken[start + 4] = 0
                broken[end : end + 4] = zlib.crc32(broken[start:end]).to_bytes(4, "big")
                for data, reason in (
                    (b"not an image", "未知图片格式"),
                    (encode(sheet, "PNG")[:24], "未能识别图片内容"),
                    (bytes(broken), "未能识别图片内容"),
                    (
                        encode(sheet, "JPEG", comment=b"\xff\xd9")[:-2],
                        "未能识别图片内容",
                    ),
                    (encode(sheet, "GIF", comment=b"\x00;")[:-2], "未能识别图片内容"),
                ):
                    for command in ("切图", "切图 吸附"):
                        event, results = split(command, data)
                        outputs = [result async for result in results]
                        assert reason in outputs[-1].get_plain_text()
                        event.send.assert_not_awaited()
                    source.write_bytes(data)
                    sent = sticker._split_and_send(plugin, event, str(source), 0.1)
                    (warning,) = [result async for result in sent]
                    assert reason in warning.get_plain_text()
                    event.send.assert_not_awaited()
                vision.assert_not_awaited()

                event, results = split("切图 3 2", large)
                await anext(results)
                _, busy = split("切图")
                (warning,) = [result async for result in busy]
                assert "正在处理其他切图任务" in warning.get_plain_text()
                await results.aclose()
                event.send.assert_not_awaited()
                event, results = split("切图")
                (error,) = [result async for result in results]
                assert "最多 36 张" in error.get_plain_text()
                event.send.assert_not_awaited()

                patch.setattr(plugin.cfg, "group_limit_mode", "blacklist")
                patch.setattr(plugin.cfg, "group_limit_list", {"blocked"})
                event, results = split("切图 3x2")
                event.message_obj.group_id = "blocked"
                assert [result async for result in results] == []
                event.send.assert_not_awaited()

                event, results = split("切图")

                async def detect(path):
                    event.stop_event()
                    return 2, 3

                patch.setattr(plugin.vision_handler, "detect_grid_rows_cols", detect)
                assert [result async for result in results] == []
                event.send.assert_not_awaited()

                event, results = split("切图 3x2")
                await anext(results)
                event.stop_event()
                assert [result async for result in results] == []
                event.send.assert_not_awaited()

            shutil.copytree(FIXTURE, Path(manager.plugin_store_path) / CONSUMER)
            assert await manager.load(specified_dir_name=CONSUMER) == (True, None)
            old_results = ctx.get_registered_star(CONSUMER).star_cls.results
            with pytest.raises(RuntimeError) as invalid:
                await _command_result(ctx, "probe_image")
            assert invalid.value.code == "invalid_request"
            task_id = await _command_result(ctx, "probe_image draw a cover")
            await asyncio.wait_for(entered.wait(), 8)
            with pytest.raises(PermissionError):
                await service.get_task(task_id, plugin_id="other")
            with pytest.raises(TimeoutError):
                await service.wait_task(task_id, plugin_id=CONSUMER, timeout=0.01)
            waiting = await service.submit(
                plugin_id=CONSUMER,
                prompt="queued",
                callback={
                    "plugin_id": f"fixture/{CONSUMER}",
                    "service_id": "image-result",
                },
            )
            assert await service.remove_callback(waiting["task_id"], plugin_id=CONSUMER)
            assert not await service.remove_callback(
                waiting["task_id"], plugin_id=CONSUMER
            )
            with pytest.raises(RuntimeError) as full:
                await service.submit(plugin_id=CONSUMER, prompt="overflow")
            assert full.value.code == "queue_full"
            assert (await service.cancel_task(waiting["task_id"], plugin_id=CONSUMER))[
                "status"
            ] == "interrupted"

            assert await manager.reload(CONSUMER) == (True, None)
            release.set()
            result = await service.wait_task(task_id, plugin_id=CONSUMER, timeout=10)
            callback = await asyncio.wait_for(
                ctx.get_registered_star(CONSUMER).star_cls.results.get(), 5
            )
            assert old_results.empty() and callback["task_id"] == task_id
            assert result["status"] == callback["status"] == "succeeded"
            assert Path(result["image_paths"][0]).read_bytes() == png.getvalue()
            assert (await _callback_record(service, task_id))[
                "callback_status"
            ] == "succeeded"

            await manager.turn_off_plugin(CONSUMER)
            offline = await service.submit(
                plugin_id=CONSUMER,
                prompt="offline",
                callback={
                    "plugin_id": f"fixture/{CONSUMER}",
                    "service_id": "image-result",
                },
            )
            offline_record = await _callback_record(service, offline["task_id"])
            assert (
                offline_record["status"] == "succeeded"
                and offline_record["callback_status"] == "failed"
            )
            assert prompts == ["draw a cover", "offline"]
            assert await manager.reload(PLUGIN) == (True, None)
            fresh = await ctx.service.require(PROVIDER, "image-generation", timeout=0)
            saved = await fresh.get_task(task_id, plugin_id=CONSUMER)
            assert saved["image_paths"] == result["image_paths"]
            assert saved["callback_status"] == "succeeded"
        finally:
            release.set()
            await host.stop()
