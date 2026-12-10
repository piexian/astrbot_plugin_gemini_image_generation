import asyncio

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Star
from astrbot.core.star.filter.command import GreedyStr

from .service_protocol import ImageResult


class ImageConsumer(Star):
    async def initialize(self) -> None:
        self.results = asyncio.Queue()
        self.context.service.provide((ImageResult, self))

    async def on_complete(self, result: dict) -> None:
        self.results.put_nowait(result)

    @filter.command("probe_image")
    async def draw(self, event: AstrMessageEvent, prompt: GreedyStr):
        service = await self.context.service.require(
            "piexian/astrbot_plugin_gemini_image_generation", "image-generation"
        )
        task = await service.submit(
            plugin_id="image_service_consumer",
            prompt=str(prompt),
            callback={
                "plugin_id": "fixture/image_service_consumer",
                "service_id": "image-result",
            },
        )
        yield event.plain_result(task["task_id"])
