from typing import Any, Protocol

from astrbot.api.star import service_contract


@service_contract("image-generation")
class ImageGenerationProtocol(Protocol):
    """为同一 AstrBot 实例内的插件提供生图和任务管理服务。"""

    async def get_status(self) -> dict[str, Any]:
        """返回服务实例 ID、就绪状态和队列占用情况。"""
        ...

    async def wait_ready(self, timeout: float | None = None) -> dict[str, Any]:
        """等待服务就绪并返回状态，超过指定秒数时抛出 TimeoutError。"""
        ...

    async def capabilities(self) -> dict[str, Any]:
        """返回候选模型的能力和每个任务的图片数上限。"""
        ...

    async def submit(
        self,
        *,
        plugin_id: str,
        prompt: str,
        plugin_name: str = "",
        umo: str | None = None,
        requester: dict[str, str] | None = None,
        use_rate_limit: bool = False,
        reference_images: list[str] | None = None,
        provider: str | None = None,
        model: str | None = None,
        image_count: int = 1,
        resolution: str | None = None,
        aspect_ratio: str | None = None,
        negative_prompt: str | None = None,
        watermark: bool | None = None,
        quality: str | None = None,
        callback: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """提交生图并返回任务凭据；callback 用 plugin_id（author/name）和 service_id 指定 on_complete 接收方。"""
        ...

    async def get_task(self, task_id: str, *, plugin_id: str) -> dict[str, Any]:
        """按调用方标识查询任务，访问其他插件的任务会抛出 PermissionError。"""
        ...

    async def wait_task(
        self, task_id: str, *, plugin_id: str, timeout: float | None = None
    ) -> dict[str, Any]:
        """等待生成结束并返回任务记录，不等待完成回调。"""
        ...

    async def cancel_task(self, task_id: str, *, plugin_id: str) -> dict[str, Any]:
        """取消尚未结束的任务并返回任务记录。"""
        ...

    async def remove_callback(self, task_id: str, *, plugin_id: str) -> bool:
        """移除尚未开始的回调，返回是否移除成功。"""
        ...
