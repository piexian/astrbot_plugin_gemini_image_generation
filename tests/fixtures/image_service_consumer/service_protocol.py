from typing import Protocol

from astrbot.api.star import service_contract


@service_contract("image-result")
class ImageResult(Protocol):
    """接收生成任务的终态记录。"""

    async def on_complete(self, result: dict) -> None:
        """保存回调收到的任务记录。"""
        ...
