# 其他插件接入生图服务

从插件 4.2.0 开始，同一 AstrBot 实例中的插件通过原生 `context.service` 调用 `image-generation`。服务使用已经配置的供应商，只返回任务和图片位置，不向聊天会话发消息。最低宿主版本为 AstrBot 4.30.4。

## 获取服务并生成图片

在消费方的指令或事件处理函数里按需获取句柄：

```python
PROVIDER = "piexian/astrbot_plugin_gemini_image_generation"
OWNER = "astrbot_plugin_my_story"


async def generate_cover(context, prompt):
    service = await context.service.require(PROVIDER, "image-generation")
    accepted = await service.submit(plugin_id=OWNER, prompt=prompt)
    result = await service.wait_task(accepted["task_id"], plugin_id=OWNER, timeout=180)
    if result["status"] not in {"succeeded", "partial_success"}:
        raise RuntimeError(result.get("error") or "未生成图片")
    return result["image_paths"], result["image_urls"]
```

`require()` 使用提供方的完整 `author/name`。`submit()`、查询和取消使用的是**调用方自己的稳定标识**；沿用原值才能查询原有任务并使用同一限流桶。这个标识用于同实例协作，不是身份认证。

`require()` 默认最多等 5 秒；`timeout=0` 只尝试一次。服务不可用或旧句柄已经被撤销时，宿主抛出 `astrbot.api.star.ServiceUnavailableError`。下次调用重新获取句柄；需要长期绑定的组件使用 [`@requires_services` 和 `context.service.attach()`](https://github.com/AstrBotDevs/AstrBot/blob/v4.30.4/docs/zh/dev/star/guides/plugin-services.md)。不要在 `initialize()` 中阻塞等待尚未发布的服务。

如果消费方必须依赖本插件，在消费方的 `metadata.yaml` 中声明：

```yaml
dependencies:
  piexian/astrbot_plugin_gemini_image_generation: ">=4.2.0,<5"
```

完整签名见[类型存根](../contract/image-generation/__init__.pyi)。原来使用 `star_cls.get_service(1)` 的消费方需要改用 `require()`；所有公开方法都要 `await`。

如果旧代码通过 `star_cls` 调用 `get_avatar_reference()`、`should_use_avatar()`、`should_use_avatar_for_prompt()` 或 `parse_mentions()`，请改为在调用方解析消息和选择头像，再通过 `submit()` 的 `reference_images` 参数传入图片地址或本地路径。

## 状态与提交参数

`await service.get_status()` 返回 `instance_id`、`state`、`ready`、`accepting_tasks`、`reason`、`active_requests` 和 `queued_requests`。取得句柄后，即使没有配置供应商也能查询原因。`await service.wait_ready(timeout=10)` 等待本地配置就绪，超时抛出 `TimeoutError`。队列满时 `ready` 仍可为真，`accepting_tasks` 为假。

`await service.capabilities()` 返回 `features`、`max_images_per_task` 和 `candidates`。候选项包含供应商、模型、别名、参考图上限和支持的参数，不包含密钥。状态与能力查询不发起供应商请求，不消耗额度。

`submit()` 的参数均按名称传递：

| 参数 | 用途 |
| --- | --- |
| `plugin_id`、`prompt` | 必填。调用方标识最多 128 字符，提示词不能为空。 |
| `plugin_name`、`umo`、`requester` | 可选显示名称、完整会话标识和来源信息。`requester` 接受 `user_id`、`user_name`、`group_id`、`chat_type`。 |
| `provider`、`model` | 可选供应商、模型或别名；未指定时使用已配置的候选。 |
| `reference_images` | HTTP(S) 地址、存在的本地绝对路径或 `file://` URI 列表。 |
| `image_count` | 默认 1，上限见 `max_images_per_task`。 |
| `resolution`、`aspect_ratio` | 可选分辨率和宽高比，按供应商能力处理。 |
| `negative_prompt`、`watermark`、`quality` | 只路由到支持指定参数的候选。 |
| `use_rate_limit` | 默认 `False`。开启后，有 `umo` 时共享会话额度，无 `umo` 时按 `plugin_id` 独立计数；全局限流同时生效。 |
| `callback` | 可选完成回调地址，格式见下节。 |

每次提交按一个逻辑任务计数，多图补齐与重试不重复扣额度。所有入口共享生成队列；队列满抛出 `queue_full`。成功受理后返回 `task_id`、`status` 和 `instance_id`。

## 任务结果

- `await service.get_task(task_id, plugin_id=OWNER)` 查询任务；`await service.wait_task(...)` 等待同一份结果。默认等待 `total_timeout × 请求图片数` 秒，显式传 `timeout` 可覆盖。超时或取消等待不会取消生成。
- `await service.cancel_task(task_id, plugin_id=OWNER)` 取消排队或执行中的任务；终态不再变更。已受理的任务不退额度。
- 生成状态为 `queued`、`running`、`succeeded`、`partial_success`、`failed` 或 `interrupted`。结果包含任务与来源标识、张数、`image_paths`、`image_urls`、`error` 和 `callback_status`。图片归档完整时优先返回本地路径，长期使用请自行保存。
- 提交或查询失败时，业务异常的 `code` 包括 `invalid_request`、`not_configured`、`queue_full`、`rate_limited`、`service_closed` 和 `task_not_found`。访问其他插件的任务会抛出 `PermissionError`。受理后的生成失败写入任务结果。
- 任务和历史保留在插件数据目录，工作台按调用插件显示来源。重载后可用新句柄和原 `plugin_id` 查询保留期内的任务；未完成的生成不会重放。

## 完成回调

消费方在自己的 `service_protocol.py` 中声明异步回调契约：

```python
from typing import Protocol

from astrbot.api.star import service_contract


@service_contract("image-result")
class ImageResult(Protocol):
    """接收已保存的生图结果。"""

    async def on_complete(self, result: dict) -> None:
        """按 task_id 接收一次最终任务记录。"""
        ...
```

在消费方的 `initialize()` 中用 `self.context.service.provide((ImageResult, 实现实例))` 注册。提交任务时只传该服务的地址，不传 Python 函数或句柄：

```python
accepted = await service.submit(
    plugin_id=OWNER,
    prompt="为故事生成一张封面",
    callback={"plugin_id": "myteam/astrbot_plugin_my_story", "service_id": "image-result"},
)
```

生成结束后，本插件查找当时已发布的回调服务并调用 `on_complete(result)`。每个任务最多尝试一次，限时 30 秒；服务离线、执行失败或超时只改变 `callback_status`，不改变生图结果。`wait_task()` 不等待回调。`await service.remove_callback(task_id, plugin_id=OWNER)` 可撤销尚未开始的回调，返回是否撤销成功。重启不会重放回调。
