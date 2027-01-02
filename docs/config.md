# 配置参考

## 必填配置

| 配置项 | 说明 |
|--------|------|
| `provider_settings.provider_overrides` | 生图供应商配置表，至少添加一条有效模板并填写 `api_keys` 和模型字段 |
| `provider_settings.provider_polling` | 可选轮询顺序；留空时按有效配置自动尝试 |

## provider_settings

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `proxy` | - | 全局代理地址，支持 `http://`、`https://`、`socks5://`；留空读取环境变量 |
| `vision_provider_id` | - | 可选，用于切图前 AI 识别网格行列 |
| `vision_model` | - | 可选，视觉识别模型名 |
| `provider_polling` | `[]` | 供应商轮询表，按列表从上到下尝试；重复项自动去重 |
| `provider_overrides` | `[]` | 生图供应商配置表，可添加多个相同类型模板 |

### Studio 配置保存

「供应商配置」按配置条目、轮询排序、公共设置分区，读取全部原始条目而非仅有效候选。表单来自当前 schema；工作台的临时参数弹窗不修改这些持久配置。

- 新增条目在 Studio 默认停用，填写模型与 Key 后再启用；禁用或未知的旧条目保留，未知条目只能保留或删除。
- 拖动只改变跨供应商轮询顺序；空列表保持自动模式，同类型仍按 `priority` 和表内顺序排序。打开页面或仅排序不会补写缺省字段、清除旧字段。
- 已有 Key 默认以「••••••••」省略显示，点击「显示」后才在已鉴权页面查看完整明文：单个用单行输入，多个以标签摘要展示；管理子视图支持逐项编辑、移除和批量追加去重，统一保存后生效。不写入浏览器持久存储或日志；带认证信息的地址仍需显式替换或清空，其他接口不返回 Key。
- 生成空闲时通过宿主配置接口热保存，与限流页共用事务锁；保存期间暂不接受新生成，不取消已有任务，不重载插件。忙碌时可保留草稿稍后重试；版本冲突须先重新加载。
- 切换候选、客户端、代理、视觉参数及工具能力时保留同供应商、同 Key 的每日用量，包括调整条目顺序后的重启恢复。KV 读取或用量检查点保存失败时拒绝应用；有每日限额的候选在用量无法读取时暂不发起请求，恢复后重试。
- 持久化失败保持原运行时，应用失败回滚；回滚失败暂停生成并提示重载，避免磁盘与运行时配置不一致。不会另行导出含密钥的配置备份。

### 模型目录与视觉提供商

- 视觉下拉对齐本体 `provider` / `provider_sources` 配置，筛选已启用的 `chat_completion`；启用但未加载的条目仍可见并标注状态。刷新失败保留名单和选择，手填作为回退。
- 生图目录当前接入 Google、Gemini Interactions、OpenAI 兼容、OpenAI Images、Agnes AI、MiniMax、ModelScope、xAI、SiliconFlow；其余渠道仍可手填。保留当前自定义路径及 StepPlan 前缀，不偷偷回退普通端点；列表来自上游，不保证每个模型都支持生图。
- 仅点击时使用当前连接草稿和第一个有效 Key 查询，代理优先级不变，不保存配置、不扣生成额度；使用已有 Key 请求变更后的地址或代理时先确认目标。视觉模型由选中的已加载本体实例提供，查询不会改变其配置。
- 查询上限为 2 并发、2 排队、20 秒总时限、2 MiB 响应及 2000 个模型；Google 最多 5 页。禁止自动重定向，失败、空列表或迟到响应不会清空当前模型。
- 官方目录协议：[Google](https://ai.google.dev/api/models)、[OpenAI](https://developers.openai.com/api/reference/resources/models/methods/list)、[xAI](https://docs.x.ai/developers/rest-api-reference/inference/models)、[SiliconFlow](https://docs.siliconflow.com/en/api-reference/models/get-model-list)。
- 新增目录依据：[Agnes 客户端指南](https://wiki.agnes-ai.com/en/docs/cid6.md)、[MiniMax](https://platform.minimaxi.com/docs/api-reference/models/openai/list-models)、[ModelScope 推理目录](https://api-inference.modelscope.cn/v1/models)。

## provider_settings.provider_overrides

`provider_overrides` 是 `template_list` 配置项。每条模板自带供应商类型，插件会从表中读取生图 API 配置，不再使用全局 `api_type`：

| 通用配置项 | 默认值 | 说明 |
|------------|--------|------|
| `enabled` | `true` | 条目级开关；设为 `false` 临时停用本条模型配置但不删除，同渠道其他条目不受影响 |
| `priority` | `0` | 同类型多条配置按优先级从高到低尝试；相同优先级按配置表从上到下 |
| `api_keys` | `[]` | API Key 列表，支持多 Key 轮换 |
| `daily_limit_per_key` | `0` | 每个 Key 每日调用上限，`0` 表示不限制 |
| `model_alias` | - | 可选模型别名，供命令和 LLM 工具选择；可跨供应商复用，实际请求仍使用原始模型名 |
| `model` | - | 模型名称；豆包使用 `endpoint_id` |
| `api_base` | - | API 端点地址 |
| `proxy` | - | 独立代理地址，优先级高于全局代理和环境变量 |
| `resolution` | `1K` | 该供应商默认分辨率；快速模式覆盖值优先 |
| `aspect_ratio` | `1:1` | 该供应商默认长宽比；快速模式覆盖值优先 |
| `max_reference_images` | `6` | 该供应商最多使用的参考图数量 |
| `download_attempt_timeout` | `60` | 下载单张生成图时，每次尝试的最长时间（秒） |
| `download_total_timeout` | `120` | 下载单张生成图的总时限（秒），包含重试和等待时间 |

这两项只在插件从供应商返回的 URL 下载生成图时生效，包括签名链接下载和画廊远程归档。多轮补图切换供应商时，每张图都使用实际出图条目的配置，重复的远程归档地址按首次出现的条目处理。单次尝试不超过剩余总时限。新建条目或缺少字段时使用默认值，已保存的值保持不变。参考图抓取和生图 API 请求的超时不受影响。

插件直接下载生成图时，会分块写入会话工作区内插件目录下的 `downloads/`，没有绑定会话时则写入插件数据目录下的 `images/downloads/`。下载目录不受 `image_cache_max_size_mb` 限制。插件在每次下载时只清理当前目录中最后修改时间距今超过 6 小时的文件，其他会话的残留文件等到对应会话下次下载时再清理；会话工作区由框架负责清理。画廊从远程归档时会分块读取，在内存中校验整张图片后再保存。

LLM 工具的 `aspect_ratio` 全局枚举为各渠道官方支持比例的并集（标准 10 种 + Gemini 3.1 Flash 极端比例 `1:4`/`1:8`/`4:1`/`8:1` + xAI 宽幅 `2:1`/`1:2`/`19.5:9`/`9:19.5`/`20:9`/`9:20`）；渠道不支持的比例由 provider 层忽略并记录日志，xAI 按官方白名单精确声明（含 `auto`，不含 `4:5`/`5:4`/`21:9`）。

加载规则：

- `enabled` 为 `false` 的条目直接跳过，不校验模型/密钥、不参与轮询；重新设为 `true` 即可恢复。
- 缺少供应商名称、未知模板、缺少模型或缺少 `api_keys` 的条目会记录配置错误并跳过。
- 只要至少有一个有效供应商候选，插件仍可继续使用；如果没有任何有效候选，加载时会记录 `未找到任何有效供应商配置`。
- 同类型多条配置先按 `priority` 从高到低排序；优先级相同时按配置表从上到下排序。
- 改图或参考图请求会跳过不支持参考图的候选，例如开启 `generations_only` 的 `openai_images`，或 model 不在支持列表内的 `sensenova` 条目。

`provider_polling` 只填写供应商名称，例如：

```text
google / openai_images / minimax
```

列表按从上到下尝试生成，重复名称会自动去重；未知名称会记录配置错误并跳过。留空时按配置表中有效供应商首次出现顺序自动生成轮询列表。未加入轮询的启用条目不参与聊天自动生成（仅记录警告），但仍会在工作台模型下拉中出现、可手动选择。

支持的模板：

```text
google / gemini_interactions / vertex / openai / agnes_ai / xai / minimax / openai_images / openai_responses / doubao / sensenova / senseaudio / dashscope / modelscope / siliconflow
```

下方 `doubao_settings`、`openai_images_settings`、`agnes_ai_settings`、`xai_settings`、`minimax_settings`、`sensenova_settings`、`dashscope_settings`、`modelscope_settings`、`siliconflow_settings` 章节对应这些模板的专用字段；`gemini_interactions` 无历史投影字段，全部配置都在模板内。代码中的同名 `*_settings` 字段仅作为兼容旧调用的首个候选投影；多候选场景以 `provider_settings.provider_overrides` 和运行时派生的 `provider_settings_by_type` 为准。

## image_generation_settings

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `enable_sticker_split` | `true` | 自动切割表情包，关闭时只发整图。切片发送方式由平台和张数决定，详见[切图指令](usage.md#切图指令)。 |
| `sticker_grid` | `4x4` | 表情包提示词网格描述 |
| `preserve_reference_image_size` | `false` | 改图时保留参考图尺寸 |
| `max_inline_image_size_mb` | `2.0` | 本地图片 base64 编码阈值 |
| `llm_tool_reference_path_mode` | `whitelist` | LLM 工具 `reference_image_paths` 的本地路径权限模式 |
| `llm_tool_reference_allowed_dirs` | `[]` | `whitelist` 模式下额外允许的参考图目录 |
| `batch_max_images_per_task` | `10` | 单个命名提示词的目标图片数量上限；供应商原生单次上限更小时自动拆分补齐 |
| `batch_max_tasks` | `20` | 一次 `gemini_image_batch` 的 `tasks` 允许的命名任务条目上限 |
| `batch_concurrency` | `3` | 后台批量生成并发数；每个条目内部按供应商单次上限顺序补齐 |
| `generation_max_concurrency` | `3` | 指令、LLM、Studio 与外部插件共用的生成执行槽上限；重载生效 |
| `generation_max_queue_size` | `100` | 全入口等待队列容量，不含执行请求；排队不占供应商请求超时，满时拒绝提交；重载生效 |
| `background_task_retention_hours` | `24` | 后台任务状态记录保留时间；插件重启会把未完成任务标记为 `interrupted` |

分辨率、长宽比、最大参考图数量、Google 文本响应、Google 搜索接地、OpenAI/OpenAI 兼容参数名等均在 `provider_settings.provider_overrides` 的各供应商条目内配置。

外部插件默认自行限流，显式选择接入后才扣本插件额度：有完整 UMO 时匹配会话规则，无 UMO 时按稳定插件标识独立应用默认限流。全局限流开启时额外叠加，关闭时默认限流仍生效。默认规则无需为每个插件重复配置，详见 [其他插件接入指南](plugin-api.md#限流与并发)。

### LLM 工具本地路径参考图

`gemini_image_generation` 工具支持 `reference_image_paths` 参数，用于让 LLM 复用上一次工具调用缓存在本地的图片，例如 `data/temp/tool_images/` 下的文件。

路径守卫规则：

- `llm_tool_reference_path_mode=whitelist`：默认模式，只允许默认目录和 `llm_tool_reference_allowed_dirs` 中的文件。
- `llm_tool_reference_path_mode=global`：跳过白名单目录检查，但仍会检查路径穿越、文件存在性和图片完整性。插件会在支持函数工具权限配置的 AstrBot 新版上，尝试将 `gemini_image_generation` 默认权限设为管理员；若管理员已在 WebUI 手动配置过该工具权限，则不会覆盖。
- 默认白名单包含常见 AstrBot 数据目录：`~/.astrbot/data`、`/opt/astrbot/data`、`/AstrBot/data`、`/app/data`，以及 `ASTRBOT_DATA_PATH` 环境变量指向的目录。
- `llm_tool_reference_allowed_dirs` 可追加自定义目录，支持绝对路径或 `~` 开头路径。
- 原始路径中包含 `..` 穿越会被拒绝；符号链接会先 `resolve`，再检查最终路径是否仍位于允许目录内。
- 只有能通过完整性校验的图片文件会被接受；不存在、非文件、非图片或损坏图片都会被拒绝并写入日志。

## quick_mode_settings

可覆盖各快速模式的默认分辨率和长宽比。支持模式：

```text
avatar / poster / wallpaper / card / mobile / figure / sticker
```

## retry_settings

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `max_attempts_per_key` | `3` | 每个密钥最大重试次数 |
| `enable_smart_retry` | `true` | 按错误类型智能重试；上游返回 `429` / `503` 时会遵循响应头 `Retry-After` 与 Google `RetryInfo.retryDelay` 冷却时间 |
| `total_timeout` | `120` | 单次调用总超时，单位秒 |

多候选调用在候选之间共享这份总预算，切换候选不会重新计时。已收到 `400`–`599` HTTP 失败的候选会按重试次数继续请求；例如消息含 `timeout` 的 `504` 仍按 HTTP 失败处理，重试耗尽后切换下一候选。

重试前的预算预检只在多候选切换模式启用：如果剩余时间不足以完成一次有效重试，插件会在发送下一次请求前切换候选，不会发送新的生图请求；`per_retry_timeout` 未设置时，预检窗口最多按 60 秒计算。刚轮换到新 Key 的重试优先执行一次；未轮换新 Key 的鉴权、配额与限流错误同样受剩余预算预检约束。

已发出的生图请求发生读取超时、连接中断或缺少完成事件且结果不明时，插件会保留“任务结果未知”状态，停止自动重试和跨候选切换，避免重复生成。上游返回 `429` 或携带 `Retry-After` 的 `503` 且无法切换到未限流密钥时，重试退避会取默认退避与上游冷却时间的较大值；若所需等待时间已超过剩余超时预算，则立即停止重试并在失败提示中写明等待秒数，提示模型与用户在冷却期内不要立即重复调用。批量任务失败与内置限流兜底提示也会同步带出等待秒数。

## service_settings

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `napcat_stream_threshold_mb` | `2.0` | 本地图片原始发送失败后，达到该大小才使用 NapCat Stream API 兜底重试；`0` 表示禁用 |
| `auto_avatar_reference` | `false` | 自动获取头像作为参考图 |
| `reference_cross_session` | `false` | 开启后，同一机器人下所有会话的生成记录都可以被 `gen:` 引用；关闭时只有同一会话或已共享的记录可以。语法见 [内部引用](references.md) |
| `template_hub_mode` | `cache` | 在线模板使用方式：`cache` 按哈希同步到插件本地缓存（检索和生成都不联网）、`online` 额外实时检索在线服务、`off` 完全不连接在线服务 |
| `template_hub_url` | 空 | 在线模板服务地址，必须是 https；留空用官方地址 `https://image-hub.alxy.app` |
| `template_hub_key` | 空 | 在线模板服务密钥，用于上传、修改和删除自己上传的模板；不填只能浏览和导入。在提示词广场的在线页申请，打开密钥框会自动回填并保持密码隐藏 |
| `show_duration_stats` | `true` | 生成完成后是否展示耗时统计 |
| `show_retry_stats` | `true` | 生成完成后是否展示重试次数 |
| `show_token_usage_stats` | `true` | 生成完成后是否展示上游返回的 token 用量 |
| `image_cache_max_size_mb` | `512.0` | 生成图缓存容量上限（MB）：插件分别统计全部会话工作区的 `astrbot_plugin_gemini_image_generation/` 子目录总量和插件数据目录的 `images/` 总量，超限时优先删除最旧的文件。`0` 关闭容量清理。此项不适用于 `downloads/` 子目录 |
| `theme_settings.mode` | `cycle` | 帮助页主题模式 |

NapCat v4.8.115+ 支持 Stream API。插件默认仍先按 `max_inline_image_size_mb` 规则发送本地图片；只有原始发送失败且文件大小达到 `napcat_stream_threshold_mb` 时，才会复用当前 NapCat/OneBot 连接调用 `upload_file_stream` 并重试一次。Docker / docker compose 部署仍建议共享 `AstrBot/data` 目录，以兼容普通本地文件发送路径。


## webui（内置 WebUI 创作台）

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `history_enabled` | `true` | 生成历史记录总开关；关闭后不将新生成记录写入历史（不影响生成本身） |
| `history_max_records` | `500` | 历史记录上限（50-5000），按父子任务整组淘汰，运行中的任务不会被清理 |
| `gallery_max_size_mb` | `512` | 画廊目录容量上限（MB），超限后从最旧任务整组清理图片（记录保留）；`0` 表示不清理 |
| `upload_max_mb` | `20` | 工作台参考图单文件上传上限（MB），仅允许可解码的 PNG/JPEG/WebP/GIF/BMP |
| `max_concurrent_jobs` | `2` | 工作台全局并发任务数（1-8），达到上限拒绝新任务 |
| `batch_total_budget` | `40` | 单次批量图片总预算（4-200），批量条目的 image_count 之和不得超过此值 |

## help_render_mode

| 值 | 说明 |
|----|------|
| `html` | 使用 t2i 网络服务渲染，默认 |
| `local` | 本地 Pillow 渲染 |
| `text` | 纯文本输出 |

## limit_settings

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `group_limit_mode` | `none` | 群限制模式：`none` / `whitelist` / `blacklist` |
| `group_limit_list` | `[]` | 黑/白名单共用的群号列表，最多 1000 项，每项最多 1024 字符 |
| `global_rate_limit.enabled` | `false` | 共享全局限流开关，命令、LLM 与 Studio 累计计数 |
| `global_rate_limit.period_seconds` | `60` | 全局滑动窗口，1-604800 秒 |
| `global_rate_limit.max_requests` | `5` | 全局窗口内额度，1-10000 次 |
| `rate_limit_rules` | `[]` | 按顺序匹配第一条启用规则，最多 100 条 |
| `rate_limit_rules[].umos` | `[]` | 完整 UMO 列表，每条最多 500 项；空列表匹配所有会话并分别计数 |
| `rate_limit_rules[].group_ids` | `[]` | 仅为旧群号迁移保留，不再作为限流计数键 |
| `default_rate_limit.enabled` | `false` | 未匹配规则时启用默认会话额度，包含私聊 |
| `default_rate_limit.period_seconds` | `60` | 会话滑动窗口，1-604800 秒 |
| `default_rate_limit.max_requests` | `5` | 每个 UMO 窗口内额度，1-10000 次 |

Studio「限流控制」页顶部统一配置群限制模式与名单，切换模式保留同一份群号列表。群名单仅控制群聊访问，不影响私聊和 Studio；**空白名单沿用原有行为，表示不限制群**，填写后才仅允许所列群。该名单与规则中的旧 `group_ids` 迁移字段不同，不需要改成 UMO。保存时模式与名单成对提交；旧版页面省略两项时保留原值。首次提交群访问字段会单独备份至插件数据目录 `group_access_config_backup.json`，不覆盖旧的限流迁移备份。

UMO 格式为 `平台实例ID:消息类型:会话ID`，例如 `qq-bot:GroupMessage:123456`；直接沿用 AstrBot 的会话身份，包括群内独立会话，不按群号重新拼接。规则的 `rule_name`、`enabled`、`period_seconds`、`max_requests` 保持原字段，规则名称最多 100 字符，UMO 最多 1024 字符。全局额度与会话额度同时检查，任一不足均不扣减；会话规则不能绕过全局限制。

单任务计 1 次，批量按子任务数量一次性预留；单任务多张、供应商重试和转后台不额外计数。明显无效输入、API 未就绪、准入拒绝不扣额度；Studio 挂入任务前失败会退还预留，任务受理后供应商失败不退。Studio 没有聊天 UMO，只占全局额度，仍受 `webui.max_concurrent_jobs` 和批量图片预算约束。

Studio 保存仅更新群访问与限流字段，不修改供应商、不重载插件或清空已有计数。缩短窗口/修改次数即时生效；已清理的旧时间戳不能因延长窗口恢复，新增限制也不追溯未计数的请求。KV 加载失败暂拒请求；计数写入采用 1 秒合并保存，写失败保留内存计数并记录日志，正常卸载等待落盘，进程异常退出仍可能丢失尚未写入的短窗口。

**旧配置迁移**：启用规则中仍有非空 `group_ids` 时，暂停聊天生图（不影响 Studio 的全局限流）。在 Studio 选择实际 UMO、点击「确认迁移」并保存；停用或删除旧规则也需显式保存。旧空群号规则仍是每会话规则，不会变成共享全局限流。首次保存将原限流字段备份到插件数据目录 `rate_limit_config_backup.json`，不包含供应商密钥；旧 `rate_limit_buckets` KV 不覆盖，新计数写入 `rate_limit_buckets_v2`。旧群桶无法精确拆分，未过期时保守等待原配置最大窗口结束后再放行聊天请求。回退旧版本前可从该备份恢复限流字段，保留当前其它配置，并重载插件；旧版不识别新增的全局/UMO 策略。

## doubao_settings（豆包生图专用配置）

配置路径：`provider_settings.provider_overrides` 中选择 `doubao` 模板。

### 模型与能力矩阵

| 模型族 | 推荐模型 ID | 尺寸档位 | 参考图 | 组图 | 其他能力 |
|---|---|---|---:|---|---|
| Seedream 5.5 | `doubao-seedream-5-5-261028` | 1K / 1.5K / 2K | 10 | 不支持 | 文生/图生透明 RGBA（图生透明最多 10 张参考图）、图层拆分最多 99 个图层、富文本 OCR |
| Seedream 5.0 Pro | `doubao-seedream-5-0-pro-260628` | 1K / 1.5K / 2K | 10 | 不支持 | 图生透明 RGBA（需 1 张带透明通道的 PNG 参考图，不支持文生透明）、图层拆分（最多 16 图层） |
| Seedream 5.0 Flash | `doubao-seedream-5-0-flash-260915` | 1K / 1.5K / 2K | 10 | 不支持 | 图生透明 RGBA（需 1 张带透明通道的 PNG 参考图，不支持文生透明）、图层拆分（最多 16 图层） |
| Seedream 5.0 Lite | `doubao-seedream-5-0-260128` / `...-lite-260128` | 2K / 3K / 4K | 14 | 支持 | 即将下线 |
| Seedream 4.5 | `doubao-seedream-4-5-251128` | 2K / 4K | 14 | 支持 | 即将下线 |
| Seedream 4.0 | `doubao-seedream-4-0-260415`（兼容 `...-20260415`） | 1K / 2K / 4K | 14 | 支持 | 支持组图与 4K 档位 |

### 配置项

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `api_keys` | `[]` | 火山引擎 API Key 列表，支持多 Key 轮换 |
| `daily_limit_per_key` | `0` | 每个 Key 每日调用上限，`0` 表示不限制 |
| `endpoint_id` | `doubao-seedream-5-5-261028` | Ark `model` 字段，可填写上表模型 ID 或 `ep-...` 推理点 ID |
| `model_capability` | `auto` | 优先级高于 `endpoint_id`；直接填模型 ID 时保持 `auto`，仅在 `ep-...` 推理点 ID 无法识别时手动指定家族（切换已有条目的模型型号前务必改回 `auto`） |
| `endpoint_mode` | `official` | `official` 使用官方图片端点，`agent_plan` 使用 Agent Plan 端点 |
| `api_base` | `https://ark.cn-beijing.volces.com` | API 基础地址，通常无需修改 |
| `size_mode` | `preset` | `preset` 使用 `size`，`custom` 使用 `custom_size` |
| `size` | `2K` | 预设档位按模型族使用（5.5/5.0 系为 `1K`/`1.5K`/`2K`）；自定义 `WxH` 在 5.5（总像素 921,600–8,294,400）、5.0 Pro/Flash（921,600–4,624,220）、4.0（921,600–16,777,216）均要求宽高比 `1/16`–`16`，超出范围自动回退 `2K`；其它家族直传 |
| `custom_size` | `2048x2048` | 仅 `size_mode=custom` 生效，格式为 `WxH`；5.5 可填如 `3840x2160`（16:9 达 829.44 万总像素上限）获得更高分辨率输出 |
| `max_reference_images` | `6` | 实际官方上限按模型族为 10 或 14，超出按顺序截取 |
| `watermark` | `false` | 是否添加水印 |
| `output_format` | `jpeg` | 5.5、5.0 Pro、5.0 Flash、5.0 Lite 支持 `jpeg`/`png`；当 `background` 生效为 `transparent` 时会自动改为 `png`；5.5 使用 `background: auto` 时若希望保留模型可能输出的透明通道，建议手动选 `png`；4.5/4.0 自动不发送 |
| `background` | `""` | 仅 5.5/5.0 Pro/5.0 Flash；5.5 支持文生/图生透明（图生透明最多 10 张参考图），5.0 Pro/Flash 仅支持图生透明（仅取 1 张参考图，无参考图时回退 `opaque`；要求输入图为带透明通道的 PNG） |
| `layer_decomposition` | `false` | 仅 5.5/5.0 Pro/5.0 Flash；启用时必须提供一张参考图 |
| `layer_max_images` | `30` | 仅 5.5 生效，范围 2-100，包含底图 |
| `layer_text_recognition` | `false` | 仅 5.5 生效，开启后随图层拆分返回富文本 OCR 信息，插件将各文字图层 OCR 摘要脱敏后写入插件 INFO 日志（截断至 4000 字符），图片照常保存与交付 |
| `optimize_prompt_mode` | `standard` | `standard` 全系支持；`fast` 仅 5.0 Pro 与 4.0 支持 |
| `sequential_image_generation` | `disabled` | `auto` 仅 5.0 Lite、4.5、4.0 支持 |
| `sequential_max_images` | `4` | 组图数量范围为 1-15 |

参考图支持 URL、Base64 和 `data:image/<格式>;base64,`；官方支持 jpeg、png、webp、bmp、tiff、gif、heic、heif，单张最大 30 MB。图层拆分模式仅接受 jpeg/png，参考图会截取为一张；URL 在非强制 Base64 模式下仍由服务端校验格式和大小。

新建 `doubao` 配置条目默认使用 `doubao-seedream-5-5-261028`。5.5 需要透明背景时设置 `background: transparent`，插件会自动切换 PNG；多轮连续编辑可按官方建议使用 `background: opaque` 并输入 RGB 图片以提升一致性。

### 接入端点

- `official`：`https://ark.cn-beijing.volces.com/api/v3/images/generations`
- `agent_plan`：`https://ark.cn-beijing.volces.com/api/plan/v3/images/generations`

Agent Plan 使用专属 API Key；`endpoint_id` 可填写当前套餐支持的模型或推理点 ID。

官方文档：[图片生成 API](https://ark.volcengine.com/region:cn-beijing/docs/image-generation-api) · [图片生成教程](https://ark.volcengine.com/region:cn-beijing/docs/image-generation-tutorial) · [模型列表](https://ark.volcengine.com/docs/model-list)

## openai_responses（Responses 生图）

在 `provider_settings.provider_overrides` 中添加 `openai_responses` 模板，填写该服务的 `api_keys` 和 `api_base`。地址支持域名根路径、以 `/v1` 结尾的地址，或完整的 `/v1/responses` 地址。

| 字段 | 默认值 | 作用 |
|---|---|---|
| `base_model` | `gpt-5.6-luna` | 顶层对话模型，传入请求的 `model` |
| `model` | `gpt-image-2.5-flare` | 生图模型，传入 `tools[].model`；指令、别名和候选选择使用此模型 |
| `size_mode` / `custom_size` | `custom` / `1024x1024` | 复用自定义尺寸配置 |
| `quality` | `auto` | 生图质量 |
| `output_format` | `png` | 图片保存格式 |
| `output_compression` | `100` | JPEG/WebP 压缩参数，0–100；PNG 不发送此参数 |
| `background` | `auto` | `auto` / `opaque` / `transparent`；透明背景需 PNG/WebP |
| `action` | `auto` | `auto` / `generate` / `edit`；强制编辑必须有参考图 |
| `partial_images` | `0` | 0 关闭预览；1–3 请求生成中的部分图片 |
| `moderation` | `auto` | 官方提供的内容审核模式 `auto` / `low` |

两个模型字段都是自由文本，允许填写自定义名称或网关别名。默认组合已在 CPA 实测生成成功，不代表 OpenAI 官方或其他网关支持这些名称；应以所接服务实际能力为准。

GPT Image 2.5 的 `quality` 支持 `auto/low/medium/high/xhigh/max`，较旧 GPT Image 模型不接受 `xhigh/max`；自定义网关模型名仍可手动填写。`size_mode=auto` 交由上游决定尺寸；`custom` 校验 16 倍数、最大边 3840、比例不超过 3:1、总像素 655360–8294400。GPT Image 2/2.5 的预设尺寸按分辨率与比例推导。

文生图和参考图请求均通过 Responses 的 `image_generation` 工具；参考图按已有设置转换成 `input_image`。连续编辑沿用上一轮图片作为下一轮参考图，可设 `action=edit`，不保存跨用户的 Responses 对话 ID。一次请求不承诺原生批量，多图沿用插件调度。插件读取 SSE 完成事件并保存完整图片，也支持网关返回完整 JSON 响应。

启用预览后，工作台运行中的任务卡显示临时 PNG 缩略图；预览不落盘、不进入画廊、不计入生成数量，刷新页面后只保留正常任务状态，最终结果到达时替换预览。命令/插件调用的生成记录也可在工作台看到预览。

协议依据：[Responses 生图工具](https://developers.openai.com/api/docs/guides/tools-image-generation)、[图像尺寸与输出参数](https://developers.openai.com/api/docs/guides/image-generation)。网关可能仅实现部分参数，遇到明确不支持的参数应调整配置，不自动改用其他协议。

已发出的请求发生读取超时、断流或缺少完成事件时会报告“任务结果未知”，停止自动重试和跨候选切换，避免重复生成；明确的 HTTP 失败会按重试策略处理。长时间生图需确保插件总超时、单次超时和网关超时匹配。

## openai_images_settings（OpenAI Images API 专用配置）

配置路径：`provider_settings.provider_overrides` 中选择 `openai_images` 模板。

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `api_keys` | `[]` | API Key 列表，支持多 Key 轮换 |
| `daily_limit_per_key` | `0` | 每个 Key 每日调用上限，`0` 表示不限制 |
| `model` | `gpt-image-2.5-flare` | 自由输入：支持 Flare/Sunburst 及日期快照、GPT Image 2.5/2.6/2/1.5/1-mini |
| `api_base` | - | API 端点地址，留空使用 OpenAI 官方 |
| `quality` | - | GPT Image 2.5 另支持 `xhigh/max`，旧 GPT Image 最高 `high` |
| `complexity` | - | 规划复杂度，仅 GPT image：`low` / `medium` / `high`，留空用模型默认 |
| `size_mode` | `preset` | `preset` 按模型能力解析分辨率与比例；`custom` 使用像素尺寸；`auto` 交由上游选择 |
| `custom_size` | `1024x1024` | 自定义尺寸，仅 `size_mode=custom` 生效。格式 `WxH`，支持 `x` 或 `×` |
| `background` | - | 背景透明度，仅 GPT image：`auto` / `transparent` / `opaque` |
| `output_format` | - | 输出格式，仅 GPT image：`png` / `jpeg` / `webp` / `gif` / `svg` |
| `output_compression` | `100` | JPEG/WebP 的 0–100 压缩参数，包含 0 均按原值发送；PNG 不发送 |
| `frame_count` | `0` | GIF 帧数 2–16，仅 `output_format=gif` 时发送，`0` 用服务端默认 9 |
| `frame_duration_ms` | `0` | GIF 帧时长（毫秒），仅 `output_format=gif` 时发送，最小 20，`0` 用服务端默认 200 |
| `svg_model` | - | SVG 作者模型名，仅 `output_format=svg` 时发送 |
| `moderation` | - | 审核模式，仅 GPT image，例如 `low` |
| `input_fidelity` | - | 编辑保真度，仅编辑接口：`gpt-image-1.5` 支持 `low`/`high`，`gpt-image-1-mini` 仅 `low`，其余模型配置会在请求期报错 |
| `generations_only` | `false` | 开启后强制只用 `/v1/images/generations`，不走 `/v1/images/edits` |
| `n` | `1` | GPT Image 非流式单次张数上限，1–10；实际请求不超过本轮剩余张数 |
| `stream` | `false` | GPT Image 原生流式返回；启用时单次一张，多图由插件分次调度 |
| `partial_images` | `0` | 流式时的预览数量 0–3；预览只展示在运行中的工作台任务，不作为最终结果 |

GPT Image 编辑使用 `image[]` 上传，最多 16 张参考图，PNG/JPEG/WebP 保留对应上传类型。生成与编辑均传递质量、复杂度、背景、输出格式、压缩率和 moderation；透明背景搭配 JPEG/GIF/SVG 会在本地拒绝。GIF/SVG 输出不支持流式与生成预览，帧数与帧时长仅在 GIF 时发送，SVG 仅支持单张且需项目访问权限（无权限由服务端报错）；`input_fidelity` 仅编辑接口生效，门控见上表。插件不发送 seed 字段（OpenAI Images API 无此参数）。

`openai_images` 返回 `http://` 图片链接时，插件会先把图片下载到本地再交付，内网链接也可以使用。插件按块写入文件，每张图片最多 50 MiB，下载和写盘共用本次请求的剩余时限。即使状态码是 `200`，空响应也视为下载失败。下载失败时，插件会把结果标为未知并停止自动重试。对于非 `200` 响应，插件最多读取 4 KiB 的错误摘要。`https://` 链接仍按代理配置决定是否先下载。

插件下载和比较 `http://` 源链接时，都会把 `&amp;` 替换为 `&` 一次。比较时还会忽略 `#` 后的片段，保留查询参数。同一响应中的重复链接只下载一次，插件仍会读取重复项里的修订提示词。补图时，插件保留每个来源的首张图片，删除重复或超出请求张数的下载副本。

如果解析因下载失败、其他错误或任务取消而中止，插件会删除残缺文件和本轮新下载的图片，包括通过代理下载的 `https://` 图片。插件会保留 `b64_json` 可能复用的缓存文件。

`http://` 图片按本地文件归档，历史记录不保留原始链接作为“重新归档”的源地址。如果记录中没有其他公网源地址，重新归档时会提示缺少公网源地址。

升级注意：旧配置曾用压缩率 `0` 表示“不传参数”。现在按官方 API 把 `0` 原样发送；如果旧配置的本意是使用默认压缩率，请改成 `100`。新模板默认为 `100`。已有模型名称不会自动改写，网关必须自身支持所填模型的 Images 路由；CPA 等服务的 Images 白名单与 Responses 工具能力可能不同。

接口依据：[生成](https://developers.openai.com/api/reference/resources/images/methods/generate)、[编辑](https://developers.openai.com/api/reference/resources/images/methods/edit)。

### OpenAI Images 自定义尺寸

`size_mode=custom` 时，插件会在发送请求前校验 `custom_size`：

- 最大边 `<= 3840`
- 宽高均为 `16` 的倍数
- 长短边比 `<= 3:1`
- 总像素在 `655360-8294400` 之间

官方文档：

- <https://developers.openai.com/api/docs/guides/image-generation>
- <https://developers.openai.com/api/docs/models/gpt-image-2>

`size_mode=custom` 各调用路径行为：

| 调用路径 | `size` 取值 |
|----------|-------------|
| 普通生图/改图 | 直接使用配置中的 `custom_size` |
| 快速模式 | 根据模式预设的 `resolution + aspect_ratio` 自动换算，例如 `2K + 16:9 -> 2048x1152` |
| LLM 工具调用 | 只接收 `resolution` / `aspect_ratio`（传入的 `size` 忽略），未传入时使用配置中的 `custom_size` |

WebUI 中切换为 `size_mode=custom` 后，`resolution` 和 `aspect_ratio` 会自动隐藏，仅保留 `custom_size`；切回 `preset` 后再显示预设分辨率和长宽比。

`size_mode=custom` 时，LLM 工具不会动态切换参数 schema；传入非法 `resolution` / `aspect_ratio` 时会记录警告并回退为默认配置。

## xai_settings（xAI Images API 专用配置）

配置路径：`provider_settings.provider_overrides` 中选择 `xai` 模板。

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `api_keys` | `[]` | API Key 列表，支持多 Key 轮换 |
| `daily_limit_per_key` | `0` | 每个 Key 每日调用上限，`0` 表示不限制 |
| `model` | `grok-imagine-image-2.0` | 当前模型；`grok-imagine-image-quality` / `grok-imagine-image-pro` 已退役，官方重定向到 2.0 并按 `low` 质量服务 |
| `api_base` | `https://api.x.ai` | API 端点地址 |
| `resolution` | `1K` | 分辨率档位：`1K` / `1.5K` / `2K`（1.5K 来自官方 API 枚举，能力页暂只列 1K/2K）；`4K` 自动降级为 `2K` |
| `aspect_ratio` | `1:1` | 输出长宽比，官方枚举见下文；不支持的取值自动忽略并记录日志 |
| `max_reference_images` | `5` | 单次请求最多使用的参考图数量，与官方编辑上限一致 |
| `response_format` | `url` | 响应格式：`url` / `b64_json` |
| `quality` | - | 仅 `grok-imagine-image-2.0` 支持：`low` / `medium` / `auto`；留空不传（服务端默认 `auto`，生成按 `low`、编辑按 `medium` 服务并计费）；`high` 自动降级为 `medium` |
| `n` | `1` | 单次请求生成数量，官方上限 `10` |
| `user` | `AstrBot` | 随请求体发送的终端用户标识（官方 `user` 参数），供 xAI 滥用监控；可自定义，留空不发送 |
| `deferred` | `true` | LLM 工具与批量后台任务优先用官方 `deferred` 异步提交并轮询结果；仅 `response_format=url` 时生效，指令与工作台请求不受影响 |
| `poll_interval` | `5` | deferred 轮询间隔（秒） |
| `poll_timeout` | `100` | deferred 轮询总超时（秒），且不超过请求总时限 |
| `proxy` | - | 独立代理地址 |

`xai` 供应商会自动走 xAI 官方 JSON 图像接口：

- 文生图：`/v1/images/generations`
- 改图：`/v1/images/edits`

改图请求会把参考图统一内联为 `data URI`，不使用 `multipart/form-data`；官方输入仅接受 JPEG/PNG/WebP，其余格式（HEIC/GIF 等）自动转码为 PNG。单次编辑最多支持 `5` 张参考图（超出截取前 5 张并记录日志）；多图编辑默认输出比例跟随第一张输入图，可用 `aspect_ratio` 覆盖，单图编辑始终跟随输入图。

后台任务（LLM 工具单图与批量）默认发送 `deferred: true`：请求立即返回 `request_id`，插件轮询 `GET /v1/images/{request_id}` 直到 `done`/`failed`（结果官方保留 24 小时）。轮询超时按不可重试失败处理，避免重复计费；网关忽略 `deferred` 直接返回图片时按同步结果正常解析。

`aspect_ratio` 官方枚举：`1:1` / `16:9` / `9:16` / `4:3` / `3:4` / `3:2` / `2:3` / `2:1` / `1:2` / `19.5:9` / `9:19.5` / `20:9` / `9:20` / `21:9` / `5:2` / `auto`；`4:5` / `5:4` 不受支持，传入自动忽略并记录日志。

官方文档：

- <https://docs.x.ai/developers/model-capabilities/imagine>

## agnes_ai_settings（Agnes AI 图片生成 API 专用配置）

配置路径：`provider_settings.provider_overrides` 中选择 `agnes_ai` 模板。

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `api_keys` | `[]` | Agnes AI API Key 列表，支持多 Key 轮换 |
| `daily_limit_per_key` | `0` | 每个 Key 每日调用上限，`0` 表示不限制 |
| `model` | `agnes-image-2.5-flash` | Agnes AI 图片模型，可填写 `agnes-image-2.5-flash` / `agnes-image-2.1-flash` |
| `api_base` | `https://apihub.agnes-ai.com` | API 端点地址，插件会统一调用 `/v1/images/generations` |
| `response_format` | `url` | 响应格式：`url` / `b64_json` |
| `reference_image_mode` | `base64` | 参考图传递方式：`base64` / `auto` / `url` |
| `proxy` | - | 独立代理地址 |

`agnes_ai` 供应商统一使用 JSON 请求：

- 文生图：`POST /v1/images/generations`
- 图生图：同一端点，通过 `extra_body.image` 传入参考图 URL 或 data URI
- 尺寸：默认下发档位 `size`（`1K`/`2K`/`3K`/`4K`）+ 顶层 `ratio` 获得原生分辨率；`ratio` 官方白名单为 `1:1`/`3:4`/`4:3`/`16:9`/`9:16`/`2:3`/`3:2`/`21:9`，非白名单比例或显式像素尺寸时回退为本地计算的精确尺寸

当 `response_format=b64_json` 且没有参考图时，插件会按 Agnes AI 文生图格式发送 `return_base64=true`；带参考图时会在 `extra_body.response_format` 中请求 `b64_json`。默认 `reference_image_mode=base64` 会把本地图片和 URL 参考图统一转成 data URI；如确认参考图是公开可访问 URL，可改为 `auto` 或 `url`。

## minimax_settings（MiniMax 图片生成 API 专用配置）

配置路径：`provider_settings.provider_overrides` 中选择 `minimax` 模板。

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `api_keys` | `[]` | MiniMax API Key 列表，支持多 Key 轮换 |
| `daily_limit_per_key` | `0` | 每个 Key 每日调用上限，`0` 表示不限制 |
| `model` | `image-01` | 旧模型：`image-01`（支持 21:9 与显式宽高）/ `image-01-live`（仅 `aspect_ratio`）；H3：`MiniMax-H3-Image` / `MiniMax-H3-Image-Highspeed` |
| `api_base` | `https://api.minimax.cn` | 插件按模型选择旧 `/v1/image_generation` 或 H3 `/v1/images/generations`、`/v1/images/edits`；旧域名仍可作为回退 |
| `response_format` | `base64` | 旧模型响应格式：`base64` / `url`；H3 固定使用 `url` 并由插件立即下载落盘 |
| `output_format` | `jpeg` | 仅 H3 生效：`jpeg` / `png` / `webp`；旧模型忽略 |
| `resolution` | `1K` | 旧模型支持 `1K`/`2K`；H3 原生支持 `1K`/`2K`/`4K`，不降级 |
| `aspect_ratio` | `1:1` | H3 透传合法 `X:Y`；两边均需满足官方模型限制 |
| `n` | `1` | 旧模型范围 `1-9`；H3 范围 `1-10` |
| `disable_prompt_enhanced` | `false` | 仅 H3 文生图生效；关闭增强时插件显式发送 `aspect_ratio` 和 `area` |
| `aigc_watermark` | `false` | 是否添加可见 AIGC 水印 |
| `reference_image_mode` | `auto` | 参考图传递方式：`auto` / `base64` / `url` |
| `subject_reference_type` | `character` | 旧路径 `subject_reference.type`，官方仅支持 `character`；H3 忽略 |
| `max_reference_images` | `16` | 旧模型最多 1 张；H3 图片编辑最多 16 张，超出按顺序截取 |
| `style_type` / `style_weight` | 空 / `0.8` | 仅 `image-01-live` 生效，H3 忽略 |
| `prompt_optimizer` / `width` / `height` / `seed` | - | 仅旧路径使用；H3 一律不发送 |
| `proxy` | - | 独立代理地址 |

旧模型继续使用单一端点：

- 文生图和图生图：`POST /v1/image_generation`
- 图生图参考图位于 `subject_reference[].image_file`，官方限制为 1 张

旧模型的其他限制与防护：

- prompt 官方上限 1500 字符，超限直接报错
- `image_file` 官方仅支持 JPG/JPEG/PNG 且小于 10MB：非白名单格式（GIF/WebP/BMP 等）由插件解码后转码为 PNG（动图取首帧），源图或转码产物超过 10MB 直接报错
- 全部图片被内容安全拦截时，错误信息会附带 `failed_count` 拦截数量

旧模型条目的 `resolution` 和 `aspect_ratio` 适配规则：

| 场景 | resolution | aspect_ratio | 实际行为 |
|------|-----------|-------------|---------|
| 1K + 支持比例 | 1K | `1:1`/`16:9`/... | 透传 `aspect_ratio`（MiniMax 原生） |
| 2K/4K + 支持比例 | 2K/4K | `1:1`/`16:9`/... | 计算显式 `width`/`height`（4K 降级为 2048） |
| 不支持比例 | 任意 | `4:5`/`5:4` | 计算显式 `width`/`height` |
| 无比例 + 无 w/h 设置 | 2K/4K | — | 使用 `resolution` 对应的正方形尺寸 |
| `image-01-live` 模型 | 任意 | 任意 | 仅使用 `aspect_ratio`，不发送 `width`/`height` |

支持的长宽比枚举：`1:1` / `16:9` / `4:3` / `3:2` / `2:3` / `3:4` / `9:16` / `21:9`；`image-01-live` 不支持 `21:9`，插件会自动忽略。

H3 按是否有参考图分派端点：

- 无参考图：`POST /v1/images/generations`
- 有参考图：`POST /v1/images/edits`，参考图为 `images[].image_url`，插件复用现有参考图归一化管线
- H3 仅发送 `model`、`prompt`、`n`、`area`、`aspect_ratio`、`output_format`、`response_format`、`aigc_watermark`；文生图另发送 `disable_prompt_enhanced`
- H3 prompt 上限为 32000 个 Unicode 字符；比例为 `X:Y` 时两边为 1-300 的整数，整体范围为 1:3 至 3:1，非法值回退 `auto`

H3 图片编辑参考图限制：

| 项目 | 限制 |
|------|------|
| 数量 | 1-16 张 |
| 格式 | JPG、JPEG、PNG、WEBP、HEIC、HEIF |
| 单张大小 | 不超过 64 MiB |
| 宽高 | 每边 128-8192 px |
| 长宽比 | 长边/短边不超过 4:1 |
| 请求体 | 不超过 64 MiB |

H3 URL 有效期 24 小时，服务端最长等待 600 秒；接口不支持幂等，读取超时或连接中断按「结果未知」处理，插件不再自动重试，避免重复生成与计费。H3 仅错误码 `1002`（IPM 限流）自动重试，参数、鉴权、余额、内容安全、模型和服务端生成错误均不重试。部分成功响应保留成功图片并记录失败项错误码；全部失败按 HTTP 状态返回错误。开启「保留参考图尺寸」时，H3 编辑的比例自动跟随参考图；内联参考图按官方 64MiB 单张与请求体合计上限校验，超限提示改用公网 URL。

旧模型的 prompt 上限仍为 1500 字符；旧路径行为和尺寸适配保持不变。

官方文档：

- <https://platform.minimaxi.com/docs/api-reference/image-generation-t2i>
- <https://platform.minimaxi.com/docs/api-reference/image-generation-i2i>
- <https://platform.minimaxi.com/docs/api-reference/image-generation-h3-generations>
- <https://platform.minimaxi.com/docs/api-reference/image-generation-h3-edits>
- <https://platform.minimaxi.com/docs/api-reference/errorcode>
- <https://platform.minimaxi.com/docs/faq/models>


## sensenova_settings（SenseNova（商汤日日新）专用配置）

配置路径：`provider_settings.provider_overrides` 中选择 `sensenova` 模板。

当前支持模型矩阵：

| 模型 ID | 用途 | 特点 |
|--------|------|------|
| `sensenova-u1.6-lite`（默认） | 文生图与参考图编辑 | 支持 `watermark`、`output_format`、`prompt_extend` 开关；当前 TokenPlan 主力图像模型 |
| `sensenova-u1-pro` | 文生图与参考图编辑 | 旗舰模型，仅支持 `prompt_extend: true`；需账号已开通模型权限 |

`sensenova-u1.5-lite`、`sensenova-u1.5-fast` 已被商汤官方下架，调用会返回 `model is not found`。插件自本版本起不再支持这两个旧模型（命中 provider 执行时抛出不可重试的 `unsupported_model`，不做内部重试；若请求带参考图或不支持的参数，按插件统一路由规则在候选匹配阶段跳过该条目）。已有配置若仍填写旧模型 ID，请改为 `sensenova-u1.6-lite` 或已开通的 `sensenova-u1-pro` 后重新启用。

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `api_keys` | `[]` | SenseNova API Key 列表，控制台获取的 Bearer Token，支持多 Key 轮换 |
| `daily_limit_per_key` | `0` | 每个 Key 每日调用上限，`0` 表示不限制 |
| `model` | `sensenova-u1.6-lite` | 选择当前已开通的 SenseNova 图像模型 |
| `max_reference_images` | `5` | 编辑接口官方范围为 1–5 张参考图，超过后按顺序截取 |
| `resolution` | `1K` | 按档位换算合法 `WxH`；1:1 为 `1024x1024`，可选 `1K`/`2K`/`4K`，高分辨率档位消耗额度更多 |
| `aspect_ratio` | `1:1` | 默认长宽比 |
| `watermark` | `false` | 控制生成图片是否添加水印 |
| `prompt_extend` | `false` | 提示词自动润色扩写；`sensenova-u1-pro` 强制为 `true` |
| `response_format` | `b64_json` | 响应格式；`b64_json` 直接落盘，`url` 为 24 小时临时链接 |
| `output_format` | `png` | 输出图片格式，可选 `png`/`jpeg`/`webp` |
| `api_base` | `https://token.sensenova.cn` | API 基址，国内 TokenPlan 网关自动拼接 `/v1` |
| `proxy` | - | 独立代理地址，优先级高于全局代理和环境变量 |

`sensenova-u1-pro` 配置 `prompt_extend: false` 时，插件会自动改为 `true` 并记录 warning；需要账号已开通该模型权限，可通过 `/v1/models` 或控制台确认。

接口规则：

- 文生图：`POST {api_base}/v1/images/generations`；编辑：`POST {api_base}/v1/images/edits`。
- 编辑请求的 `images` 是 `[{"image_url": "..."}]` 对象数组，图片须为可访问的公网 URL 或 `data:image/*;base64,` Data URL，单张不超过 10 MB。
- 官方 `size` 接受 `auto` 或 `WIDTHxHEIGHT`；宽高须为 32 的倍数、在 512–4096 内、比例不超过 3:1，不能直接传 `1K`/`2K`/`4K` 字符串。插件按 `resolution` 与 `aspect_ratio` 换算合法尺寸，例如 2K 16:9 为 `2720x1536`。在 3:1 边界因舍入产生略超上限的比例时，会自动对齐为精确的 3:1 或 1:3（如 1K 的 3:1/4:1 输出 `1728x576`）。
- 编辑请求开启“保留参考图尺寸”（`suppress_resolution`）时省略 `size`，由服务端自动适配；插件不发送 `n`。
- 国内 TokenPlan 默认使用 `https://token.sensenova.cn`；ModelHub 网关 `https://token.sensetime.com/api/v1` 需要填写 ModelHub 工作台单独签发的 API Key，两套网关 Key 不通用。

官方文档：

- <https://platform.sensenova.cn/docs>
- <https://token.sensetime.com/docs/api-reference/endpoint/image/generations>
- <https://token.sensetime.com/docs/api-reference/endpoint/image/edits>

## senseaudio（图片生成专用配置）

在 `provider_settings.provider_overrides` 中添加 `senseaudio` 模板并填写 API Key。此模板接入 SenseAudio 开放平台的独立图片协议，与 `sensenova` 模板分别配置密钥和端点。

| 字段 | 默认值 | 说明 |
|------|--------|------|
| `api_keys` | `[]` | SenseAudio API Key，支持多 Key 轮换 |
| `model` | `senseaudio-image-2.0-260319` | 可选模型见下表 |
| `api_base` | `https://api.senseaudio.cn` | 基址，可带 `/v1`，不填完整生成路径 |
| `request_mode` | `sync` | `sync` 同步返回图片；`async` 提交后自动轮询 |
| `resolution` | `1K` | 自动尺寸的长边目标档位；按模型白名单取最接近值，不保证精确达到档位 |
| `aspect_ratio` | `1:1` | 自动尺寸优先匹配最接近比例，再比较长边档位 |
| `size` | 空 | 固定 `宽x高`，必须在当前模型的官方白名单内；覆盖自动比例与档位 |
| `max_reference_images` | `1` | 最多 1 张参考图，超出按顺序截断；支持 URL / Data URI，本地文件沿用共享转换管道 |
| `seed` | 空 | 留空由服务端随机生成；填写整数固定种子，`0` 也会发送 |
| `poll_interval` | `3` | 异步查询间隔，0.1–30 秒 |
| `poll_timeout` | `100` | 异步查询预算，1–3600 秒，同时受插件剩余总超时约束 |

`enabled`、`priority`、`daily_limit_per_key`、`model_alias`、`proxy` 沿用公共候选配置。

| 模型 | 提示词上限（Unicode 码位） | 自动档位 | 固定尺寸特点 |
|------|---------------------------|----------|--------------|
| `senseaudio-image-2.0-260319` | 6000 | 1K / 2K | 21 种官方尺寸；见下方白名单与计费档位 |
| `senseaudio-image-1.0-260319` | 2000 | 1K | 官方已隐藏（`x-hidden-enum`），仍可调用；7 种尺寸，方图 `1328x1328` |
| `doubao-seedream-5-0-260128` | 2000 | 2K / 4K | 16 种尺寸；方图 `2048x2048` / `3072x3072` |
| `sensenova-u1-fast` | 2000 | 2K | 11 种尺寸，方图 `2048x2048` |

Image 2.0 固定尺寸白名单与计费档位：

- ≤1.5K 档（宽×高 ≤3,000,000，0.5 元/张）：`1024x1024`、`1024x1280`、`1280x1024`、`1536x864`、`864x1536`、`1024x1536`、`1536x1024`、`2016x864`、`864x2016`、`2048x1024`、`1024x2048`、`2048x1152`、`1152x2048`、`2048x1360`、`1360x2048`。
- 2K 档（宽×高 >3,000,000，0.8 元/张，最大长边 3136）：`2688x1152`、`1536x2048`、`2048x1536`、`2688x1344`、`1344x2688`、`3136x1344`。

尺寸表完整来源为 [同步图片生成文档](https://docs.senseaudio.cn/api-reference/endpoint/image/sync)。例如 Image 2.0 的 `1K + 16:9` 发送 `1536x864`，`2K + 16:9` 发送 `2048x1152`；方图仅 `1024x1024`，2K 档无方图。自动映射不能精确表达的尺寸可填写 `size`。改图启用“保留参考图尺寸”时省略 `size`，由服务端适配，不保证原始像素尺寸（Image 2.0 实测 1024 方图输入返回 2048 方图）；文生图始终发送尺寸。单个上游任务返回一张图，多张生成沿用插件调度。

协议与错误处理：

- 同步：`POST /v1/image/sync`，读取顶层 `url`。
- 异步：`POST /v1/image/async` 返回 `task_id`；携带同一 Key 查询 `GET /v1/image/pending?task_id=...`，直到 `completed` 或 `failed`。
- 查询网络故障、HTTP 429/5xx 只继续查询原任务；查询失败或超时不在当前候选内重新提交。插件仍可能按原有路由尝试下一候选，服务端原任务不会被取消。
- 配置代理时通过候选代理下载生成图；响应缺少图片或下载失败均不重试生成。

最小配置示例：

```json
{
  "provider_settings": {
    "provider_polling": ["senseaudio"],
    "provider_overrides": [
      {
        "__template_key": "senseaudio",
        "api_keys": ["你的 SenseAudio API Key"],
        "model": "senseaudio-image-2.0-260319",
        "api_base": "https://api.senseaudio.cn",
        "request_mode": "sync",
        "resolution": "1K",
        "aspect_ratio": "1:1",
        "max_reference_images": 1
      }
    ]
  }
}
```

文档核对日期：2026-09-08。已读取 [完整目录](https://docs.senseaudio.cn/llms.txt)、[接口概览](https://docs.senseaudio.cn/api-reference/introduction)、[图片能力介绍](https://docs.senseaudio.cn/guides/image/overview)、[模型列表](https://docs.senseaudio.cn/guides/account/model-list)、同步/异步/查询三个图片端点及 [图片 OpenAPI](https://docs.senseaudio.cn/api-reference/endpoint/image/image.openapi.json)。参考图字段按该平台协议处理，不复用其他供应商同名模型的能力限制。平台的语音、音乐、视频和文本接口不属于本插件接入范围。

## dashscope_settings（DashScope 阿里云百炼专用配置）

配置路径：`provider_settings.provider_overrides` 中选择 `dashscope` 模板。接入 DashScope **原生** multimodal-generation 同步接口（非 OpenAI 兼容格式），默认端点 `https://maas.qianwenaiapi.com`。支持通义万相 `wan2.7-image-pro` / `wan2.7-image`（文生图 + 多图编辑）、千问图像 `qwen-image-3.5`（文生图 + 多图编辑，最多 10 张参考图，支持透明 RGBA 与持续编辑）、`qwen-image-3.0` / `qwen-image-2.1` / `qwen-image-2.0` 系列与 `z-image-turbo`（纯文生图）。

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `api_keys` | `[]` | DashScope API Key 列表（控制台获取的 Bearer Token），支持多 Key 轮换 |
| `daily_limit_per_key` | `0` | 每个 Key 每日调用上限，`0` 表示不限制 |
| `model` | `wan2.7-image-pro` | 自由填写。推荐 `wan2.7-image-pro` / `wan2.7-image`；千问图像可选 `qwen-image-3.5`（千问最新一代，文生图+编辑、最多 10 张参考图、支持透明背景与持续编辑） / `qwen-image-3.0-pro` / `qwen-image-3.0` / `qwen-image-2.1-pro` / `qwen-image-2.1-turbo` / `qwen-image-2.0-pro` / `qwen-image-2.0`；`z-image-turbo` 仅快速文生图。仅支持同步调用模型，wan2.5 及更早的纯异步模型不适用 |
| `endpoint_mode` | `dashscope` | 接入端点：`dashscope` 千问 AI 平台官方端点（`https://maas.qianwenaiapi.com`）；`token_plan` Token Plan 套餐端点 |
| `api_base` | - | 可选覆盖；留空按 `endpoint_mode` 自动选择地址，仅自建反代等特殊场景需要填写 |
| `max_reference_images` | `10` | 单次编辑参考图上限，超过按顺序截取；实际不超过各模型官方硬上限（`qwen-image-3.5` 与 `qwen-image-2.1` 为 10，`wan2.7` 与 `qwen-image-2.0` 为 9，`qwen-image-3.0` 为 3）。z-image 系列不支持参考图（直接报错） |
| `size_mode` | `preset` | `preset` 按分辨率+长宽比换算官方推荐像素；`custom` 发送 `custom_size`，并按模型校验尺寸范围 |
| `resolution` | `2K` | 分辨率档位（`1K`/`2K`/`4K`）。4K 仅 `wan2.7-image-pro` 文生图支持，千问图像 3.5/3.0/2.1 最高 2K，带参考图（编辑）及其余模型超出上限时自动降档 |
| `aspect_ratio` | `1:1` | 默认长宽比，快速模式传入覆盖值时优先 |
| `custom_size` | `2048*2048` | 仅 `size_mode=custom` 生效。格式 `WxH`（x/×/* 均可，发送时统一为 `W*H`）；对 `qwen-image-3.5`/`3.0`/`2.1` 校验总像素面积 `262144`–`4194304`（`512*512`–`2048*2048`）和 `1:8`–`8:1` 比例，超出回退 `2K` 预设；其它型号保持自定义尺寸直传。填 `1K`/`2K`/`4K` 简写时仅 `wan2.7` 直传简写（不支持 4K 的型号或编辑/顺序模式会自动降为 `2K` 简写），其它模型换算为对应档位 `W*H` 像素值（同样受该模型档位上限约束） |
| `n` | `1` | 单次生成图片数量，按成功张数计费，超出范围自动钳制 |
| `watermark` | `false` | 是否添加水印；z-image 系列不支持（自动跳过并记录日志） |
| `negative_prompt` | - | 负向提示词。仅千问 3.0 系列等支持型号下发；万相 2.7、z-image、千问 3.5 和 2.1 系列自动跳过并记录日志（其中千问 3.5 在 Studio 工作台不显示该字段） |
| `prompt_extend` | `false` | 提示词智能改写。千问 3.5 官方默认开启 `agent` 改写，插件默认关闭并显式发送；开启时按 `prompt_extend_mode`（默认 `direct`）执行。wan2.7 不支持，z-image 与千问系列按模型门控 |
| `thinking_mode` | `true` | 增强推理，仅 wan2.7 非顺序文生图生效（带参考图或顺序模式下服务端忽略） |
| `enable_sequential` | `false` | 顺序组图生成，仅 wan2.7 生效；开启后 `n` 上限提高到 12，`thinking_mode` 随之失效 |
| `seed` | `0` | 随机种子，`0` 表示随机；范围 1-2147483647，相同种子结果更一致（不完全相同），全模型支持 |
| `prompt_extend_mode` | `direct` | 仅在 `prompt_extend=true` 时生效。千问 3.5、3.0、2.1 系列支持（插件默认显式发 `direct`）。`agent` 在千问 3.5 的文生图和图像编辑中均支持；在 3.0/2.1 中仅文生图支持，带参考图时自动回退 `direct` |
| `enable_thinking` | `true` | 千问 3.5/3.0/2.1 且 `prompt_extend=true` 时下发（服务端默认 `true`），开启可提升画质但增加耗时 |
| `force_rgba` | `false` | 仅 `qwen-image-3.5` 支持；开启后下发 `force_rgba=true` 强制输出带 Alpha 通道的透明背景 PNG，与 `prompt_extend` 开关无关；其它模型自动忽略，与 `consistent_edit` 互斥时优先保留 |
| `consistent_edit` | `false` | 仅 `qwen-image-3.5` 图像编辑支持，必须带有效参考图才会下发；无参考图自动关闭并告警，与 `force_rgba` 同时开启时关闭本项并告警，建议使用 RGB 参考图且避免提示词要求透明背景 |
| `color_palette` | - | 仅 wan2.7 非顺序模式生效。JSON 数组，3-10 项 `{"hex":"#RRGGBB","ratio":"25%"}`，占比和须 100%；留空不发送，非法自动跳过并告警 |
| `proxy` | - | 独立代理地址，优先级高于全局代理和环境变量 |

`dashscope` 供应商使用 DashScope 原生同步端点：

- 文生图 / 图像编辑：`POST /api/v1/services/aigc/multimodal-generation/generation`
- 生成图片仅返回 URL 且 **24 小时后过期**，provider 会立即下载落盘；下载失败时兜底返回直链
- 不支持纯异步 legacy 模型（wan2.5 及更早、wanx 系列）；`color_palette`（wan2.7 品牌色）经 JSON 配置支持

### Token Plan（千问 AI 平台套餐）接入

千问 AI 平台 Token Plan 套餐的图像生成接口与 DashScope 原生同步端点结构完全一致（同请求体、同响应格式），切换方式：

- `endpoint_mode` 选 `token_plan`（自动使用 `https://token-plan.cn-beijing.maas.aliyuncs.com`）
- `api_keys` 填套餐专属 Key（以 `sk-sp-` 为前缀）

官方当前 Token Plan 图像模型为 `qwen-image-3.5`（个人版和团队版均已上线）、`qwen-image-3.0-pro`、`wan2.7-image` / `wan2.7-image-pro`（`qwen-image-2.0` 系列为团队版专属）。`qwen-image-3.0` 非 pro 与 `z-image-turbo` 不在官方个人版 Token Plan 列表中，实际可用模型以套餐订阅为准。

可通过 `GET {api_base}/compatible-mode/v1/models` 查询当前套餐 Key 可见的模型列表，但可见列表不代表订阅有效；若请求返回 `403 AccessDenied.Unpurchased`（Access to model denied），表示套餐订阅未生效、已过期或账号未购买该模型权限，应在阿里云百炼控制台检查 Token Plan 订阅，或改用普通按量付费 API Key 并配置 `endpoint_mode="dashscope"`。

参数门控规则（由 provider 按模型自动处理）：

| 参数 | wan2.7 系列 | qwen-image-2.0 / 3.0 | qwen-image-2.1 | qwen-image-3.5 | z-image-turbo | 其他 |
|------|------------|----------------------|--------------|---------------|---------------|------|
| `negative_prompt` | 不支持（跳过） | 支持 | 不支持（跳过） | 不支持（跳过） | 不支持（跳过） | 支持 |
| `prompt_extend` | 不支持（跳过） | 显式发送 | 显式发送 | 显式发送 | 显式发送 | 显式发送 |
| `prompt_extend_mode` / `enable_thinking` | 不发送 | 3.0 支持；2.0 不发送 | 支持 | 支持（编辑下 `agent` 也支持） | 不发送 | 不发送 |
| `watermark` | 支持 | 支持 | 支持 | 支持 | 不支持（跳过） | 支持 |
| `thinking_mode` | 支持（非顺序文生图） | 不发送 | 不发送 | 不发送 | 不发送 | 不发送 |
| `enable_sequential` | 支持 | 不发送 | 不发送 | 不发送 | 不发送 | 不发送 |
| `color_palette` | 支持（非顺序模式） | 不发送 | 不发送 | 不发送 | 不发送 | 不发送 |
| `seed` | 支持 | 支持 | 支持 | 支持 | 支持 | 支持 |
| `n` 范围 | 标准 1-4 / 顺序 1-12 | 1-6 | 1-6 | 1-6 | 仅 1 | 仅 1 |
| `force_rgba` / `consistent_edit` | 不发送 | 不发送 | 不发送 | 支持（互斥且持续编辑需参考图） | 不发送 | 不发送 |
| 参考图上限 | 9 | 2.0：9；3.0：3 | 10 | 10 | 不支持（报错） | 按模型 |

**模型级编辑门控**：仅 wan2.7 / qwen-image-2.0 / qwen-image-2.1 / qwen-image-3.0 / qwen-image-3.5 / qwen-image-edit 系列候选参与改图/参考图请求，`z-image-turbo` 等纯文生图模型自动跳过。

preset 模式尺寸换算表（分辨率档位 × 长宽比 → 官方推荐像素）：

| 长宽比 | 4K | 2K | 1K |
|--------|----|----|----|
| 1:1 | `4096*4096` | `2048*2048` | `1280*1280` |
| 16:9 | `4096*2304` | `2688*1536` | `1696*960` |
| 9:16 | `2304*4096` | `1536*2688` | `960*1696` |
| 4:3 | `4096*3072` | `2368*1728` | `1472*1104` |
| 3:4 | `3072*4096` | `1728*2368` | `1104*1472` |

上表为 1:1 到 3:4 的官方推荐预设像素，其中非 4K 项均符合千问图像总像素面积 `512*512`–`2048*2048` 的约束；4K 仅 `wan2.7-image-pro` 纯文生图使用。

表外比例按档位总像素预算推算，两边取 16 的倍数并钳位 `[512, 4096]`；对 `qwen-image-3.5`、`3.0`、`2.1` 系列，推算结果面积超过 `4,194,304`（`2048*2048`）时会等比缩小到面积不超限，并保持比例在 `1:8`–`8:1` 范围内，例如 `2K` 的 `21:9` 与 `3:1` 会自动收在上限内。

官方文档：

- 文生图：<https://platform.qianwenai.com/docs/developer-guides/image-generation/text-to-image>
- 图像编辑：<https://platform.qianwenai.com/docs/developer-guides/image-generation/wan-image-editing>
- Token Plan 接入：<https://platform.qianwenai.com/docs/token-plan/best-practices/multimodal-generation>
- 千问图像 API 参考：<https://help.aliyun.com/zh/model-studio/qwen-image-generation-and-editing-api-reference>
- 千问图像 3.5 模型页：<https://help.aliyun.com/zh/model-studio/qwen-image-3-5>


## modelscope_settings（ModelScope 魔搭社区专用配置）

配置路径：`provider_settings.provider_overrides` 中选择 `modelscope` 模板。接入魔搭社区 API-Inference **异步任务制**接口（插件首个提交+轮询型 provider）。

**定位与前提**：免费兜底渠道，非主渠道。官方单并发、动态限流；需绑定阿里云账号并完成实名认证，按魔粒计费（0.5/1/2 魔粒每车次）。模型清单会上下架，以魔搭社区为准。

**并发与令牌隔离**：ModelScope 使用按单个 Access Token（API Key）粒度的串行锁。只要两个 ModelScope 条目配置的 API Key 有重叠（即便部分 Key 不同，或候选 `api_base` 写法带不带 `/v1` 后缀），重叠 Token 对应的任务也会串行执行完整任务生命周期（提交、轮询直到完成），绝不会并发占用同一个魔搭令牌；不同 API Token 之间互不阻塞。锁按固定 Token 字典序获取且不改写明文日志。LLM 工具和 Studio 的全局 `batch_concurrency` 不会使同一 Token 的多个任务同时在魔搭上生成。

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `model` | `Qwen/Qwen-Image-2.1-Turbo` | 填写当前魔搭 API-Inference 支持的 AIGC 模型 ID；纯文生图与参考图编辑模型范围见下方矩阵 |
| `api_base` | `https://api-inference.modelscope.cn` | API 端点地址 |
| `resolution` | `1K` | 档位 `1K`/`2K`，与长宽比组合换算像素后按模型族钳制 |
| `aspect_ratio` | `1:1` | 默认长宽比，快速模式传入覆盖值时优先 |
| `max_reference_images` | `1` | 仅支持参考图的模型生效；参考图以 `image_url` 数组提交，`Qwen/Qwen-Image-2.1` 与 `Qwen/Qwen-Image-Edit-2511` 的官方示例支持多图，插件默认保守取 1 张，用户可调高，实际上限以服务端为准；非编辑模型带参考图直接报不可重试错误 |
| `negative_prompt` | 空 | 负向提示词，留空不发送（上限 2000 字符） |
| `steps` | `0` | 推理步数 1-100，超出钳制；`0` 不发送 |
| `guidance` | `0` | 引导系数 1.5-20，超出钳制；`0` 不发送 |
| `seed` | `0` | `0` 表示随机 |
| `loras` | 空 | 单个 LoRA 填 repo id；多个填 JSON 对象（权重和为 1，最多 6 个） |
| `poll_interval` | `5` | 轮询间隔（秒），官方示例 5 秒 |
| `poll_timeout` | `100` | 轮询截止（秒），应小于插件总超时；超时后不再重新提交任务 |

### 模型参考矩阵

下表是通过官方 API-Inference 元数据接口核实的主流模型参考：

| 模型 ID | 类型 | 官方单张魔粒参考 |
|--------|------|------------------|
| `Qwen/Qwen-Image-2.1-Turbo`（默认） | 纯文生图；官方标记为 `txt2img`，传参考图会被插件拦截 | 1 魔粒/次 |
| `Tongyi-MAI/Z-Image-Turbo` | 纯文生图 | 1 魔粒/次 |
| `Tongyi-MAI/Z-Image` | 纯文生图 | 1 魔粒/次 |
| `openmoss/MOSS-Image-SFT` | 纯文生图 | 1 魔粒/次 |
| `krea/Krea-2-Turbo` | 纯文生图 | 1 魔粒/次 |
| `Qwen/Qwen-Image-2512` | 纯文生图 | 2 魔粒/次 |
| `Qwen/Qwen-Image`（旧默认） | 纯文生图 | 2 魔粒/次 |
| `Qwen/Qwen-Image-Edit-2511` | 参考图编辑（模型名含 `edit`） | 2 魔粒/次 |
| `Qwen/Qwen-Image-Edit-2509` | 参考图编辑（模型名含 `edit`） | 2 魔粒/次 |
| `Qwen/Qwen-Image-Edit` | 参考图编辑（模型名含 `edit`） | 2 魔粒/次 |
| `Qwen/Qwen-Image-2.1` | 支持参考图编辑（官方示例支持多图数组） | 2 魔粒/次 |
| `black-forest-labs/FLUX.2-klein-9B` | 支持参考图编辑 | 2 魔粒/次 |
| `black-forest-labs/FLUX.2-klein-4B` | 支持参考图编辑 | 2 魔粒/次 |
| `black-forest-labs/FLUX.2-klein-base-9B` | 支持参考图编辑 | 2 魔粒/次 |

`Qwen/Qwen-Image-2.1-Turbo` 名字不含 `edit`，当前官方接口标记为纯文生图；它与支持编辑的 `Qwen/Qwen-Image-2.1` 不是同一个模型。魔搭模型上架、下架与魔粒扣减档位会随平台动态调整，官方按模型规模分 0.5/1/2 魔粒等档，部分新模型如 H3-Image 可达 4 魔粒。上表为 2027-01 实测参考；可用模型可在魔搭 AIGC 专区查看，插件规则为模型名含 `edit` 或命中上述已核实的无 `edit` 编辑模型集合。

调用链路（异步任务制）：

- 提交：`POST /v1/images/generations`，请求头 `X-ModelScope-Async-Mode: true`，立即返回 `task_id`
- 轮询：`GET /v1/tasks/{task_id}`，请求头 `X-ModelScope-Task-Type: image_generation`
- 终态：`SUCCEED` 返回 `output_images`（公网 URL，配置代理时自动下载落盘）/ `FAILED` 报错（不可重试，含服务端 message）

尺寸规则：`resolution` 档位（1K=1024²/2K=2048² 像素预算）× 长宽比换算为 8 的倍数，单边触界后按比例重算另一边；模型族上限——Qwen-Image 1664、FLUX 1024、Z-Image [512, 2048]、SD 系 [64, 2048]，未知模型保守 [512, 1024]。`Qwen-Image` 系（含 2.1 系）官方尺寸范围上限为 `1664x1664`，因此 2K 档位的长边也会收在 1664 以内，例如 2K 16:9 输出为 `1664x936`，不会达到 2048 长边。

**限流与防封禁保护**：魔搭对单并发限制严格，突发提交容易返回 `HTTP 429` 或队列已满；官方明确把“收到 429 后持续发起调用”等行为列为滥用，可能限制魔粒，重复违规可能永久封禁。插件采取以下保护：

1. 提交阶段收到 `HTTP 429`（无论响应体是 JSON 还是纯文本/HTML）或队列已满响应（含 JSON/非 JSON 的 `HTTP 503` `queue is full`）时，当前候选不重试、不轮换 Key 重发，立即结束并尝试下一个非 ModelScope 候选。
2. ModelScope 一旦遇到 `HTTP 429` 或队列已满，本次请求后续的其他 ModelScope 候选也会一并跳过，避免同账号限流窗口内连环触发调用。
3. 如果没有其它可用渠道或用户只启用了 ModelScope，插件直接把限流原因报错给用户，建议稍后手动重试，不自动持续请求。
4. 已成功提交的任务在轮询阶段遇到 429/5xx 仍会继续查询同一个 `task_id`，不会新建推理任务或重复扣魔粒；查询受 `poll_timeout` 和请求 deadline 约束，轮询超时会抛出不可重试错误，不会重新提交任务，服务端原任务可能仍在后台运行。

官方文档：<https://modelscope.cn/docs/model-service/API-Inference/intro> · <https://modelscope.cn/docs/model-service/API-Inference/limits>

## siliconflow_settings（SiliconFlow 硅基流动专用配置）

配置路径：`provider_settings.provider_overrides` 中选择 `siliconflow` 模板。接入官方当前 8 个图像模型族的**同步单端点**接口（文生图与图像编辑共用 `/v1/images/generations`），模型参数按模型族自动适配。

**调用链路（同步）**：`POST /v1/images/generations` 直接返回 `images[].url`，无任务轮询。官方图片 URL 仅 1 小时有效，插件解析阶段立即下载落盘（配置代理时走候选级代理），失败才回退直链并告警。

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `model` | `Qwen/Qwen-Image` | 支持下表中的 8 个官方模型族，参考图、负向提示词和尺寸按模型族自动门控。 |
| `api_base` | `https://api.siliconflow.cn` | API 端点地址。 |
| `resolution` | `1K` | `1K`/`2K` 档位；MOSS-Image 与 SenseNova-U1.6 始终发送官方白名单值，其余按模型规则映射或省略。 |
| `aspect_ratio` | `1:1` | 默认长宽比，快速模式传入覆盖值时优先。 |
| `max_reference_images` | `4` | 按模型官方硬上限封顶：SenseNova-U1.6 最多 4 张、Edit-2509 最多 3 张、经典 Edit 与 Kolors 最多 1 张；其余纯文生图模型不支持参考图，带图会报 `invalid_reference_image` 不可重试错误；用户可以设置更小值。 |
| `negative_prompt` | 空 | 除 Z-Image-Turbo 外，非空值都会发送；Turbo 为少步蒸馏模型，不发送该字段，Studio 面板会隐藏它，手动配置时记录日志并忽略。 |
| `num_inference_steps` | `0` | 推理步数 1–100，超出钳制；`0` 不发送，使用服务端默认值。 |
| `guidance_scale` | `0` | 仅 Kolors 发送，范围 0–20，超出钳制；`0` 不发送。 |
| `batch_size` | 空 | 仅 Kolors 发送，范围 1–4；Studio 的 `image_count` 会映射到此字段。 |
| `seed` | `0` | 非 0 时发送，范围 0–9999999999；`0` 表示随机。 |

### 模型矩阵

| 模型 ID | 参考图上限 | `image_size` 规则 | `negative_prompt` | 官方单价参考 |
|--------|------------|------------------|------------------|--------------|
| `sensenova/SenseNova-U1.6-8B-MoT` | 4 | **必填，7 个固定值**：1:1=`2048x2048`、16:9=`2720x1536`、9:16=`1536x2720`、3:2=`2496x1664`、2:3=`1664x2496`、4:3=`2336x1760`、3:4=`1760x2336`；表外比例就近映射 | 发送 | ¥0.30/张 |
| `Qwen/Qwen-Image-Edit-2509` | 3 | 不支持，绝不发送 | 发送 | ¥0.30/张 |
| `Qwen/Qwen-Image-Edit` | 1 | 不支持，绝不发送 | 发送 | ¥0.30/张 |
| `Kwai-Kolors/Kolors` | 1 | 5 个预设：1:1=`1024x1024`、3:4=`768x1024`（1K）/`960x1280`（2K）、1:2=`720x1440`、9:16=`720x1280` | 发送 | 免费 |
| `Tongyi-MAI/Z-Image` | 0 | 未公布固定白名单，示例为 `1024x1024`；插件按 1K/2K 像素预算和自定义比例计算 8 的倍数尺寸，边长按 `[512, 2048]` 钳制 | 发送 | ¥0.30/张 |
| `Tongyi-MAI/Z-Image-Turbo` | 0 | 未公布固定白名单，示例为 `1024x1024`；同 Z-Image 的预算计算 | 不发送 | ¥0.10/张 |
| `OpenMOSS-Team/MOSS-Image` | 0 | **必填，8 个固定值**：1:1=`1024x1024`、2:3=`832x1216`、3:2=`1216x832`、3:4=`896x1152`、4:3=`1152x896`、9:16=`768x1344`、16:9=`1344x768`、21:9=`1568x672`；表外比例就近映射 | 发送 | ¥0.30/张 |
| `Qwen/Qwen-Image` | 0 | 7 个预设：1:1=`1328x1328`、16:9=`1664x928`、9:16=`928x1664`、4:3=`1472x1140`、3:4=`1140x1472`、3:2=`1584x1056`、2:3=`1056x1584` | 发送 | ¥0.30/张 |

MOSS-Image 和 SenseNova-U1.6 的 `image_size` 必须来自各自官方固定白名单，表外比例会就近映射到白名单，绝不会发送本地预算计算出的非白名单尺寸。Z-Image 与 Z-Image-Turbo 支持自定义宽高比，插件按 `resolution` 预算生成 8 对齐尺寸。价格为 2027-01 官方价格页参考，实际价格以官网实时信息为准。

**参考图协议**：参考图按官方当前字段 `images` 发送，值为对象数组 `[{"url": "..."}]`；`url` 可以是公网 URL 或 data URI，插件保持参考图值不变。该协议取代旧的 `image`/`image2`/`image3` 平铺字段。

**改图尺寸行为**：开启“改图保持原图尺寸”（`suppress_resolution`）时，Kolors、Z-Image 等非强制模型会省略 `image_size` 交由上游处理；MOSS-Image 与 SenseNova-U1.6 因上游强制必填 `image_size`，仍会发送官方白名单内的合法尺寸：优先按请求给定 `aspect_ratio` 就近匹配；未提供比例时会读取首张本地文件或 data URI 参考图的真实宽高比就近匹配白名单（如 16:9 参考图映射为 16:9 白名单尺寸），参考图为远程链接或读取失败时再回退白名单 1:1 尺寸（不会为此额外下载远程图片）。Qwen Edit 系列任何情况下都不发送 `image_size`。

错误处理：非 200 响应体形态混杂（JSON 对象 / JSON 字符串 / 空 body），provider 自行解析；官方过载码 `50505` 显式可重试，其余交由框架按状态码通用判断（429/5xx 重试、401/403 多 Key 轮换）。

官方文档：<https://docs.siliconflow.cn/cn/api-reference/images/images-generations>；API Schema：<https://api-docs.siliconflow.cn/docs/api/images-generations-post>

## google（Google Gemini generateContent 专用配置）

Google Gemini 原生 `generateContent` 端点，支持 Nano Banana 3 与 Nano Banana 2.1 的模型分层参数。

模板字段：

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `model` | `gemini-3-pro-image` | 推荐 `gemini-nano-banana-3` 或 `gemini-nano-banana-2.1` |
| `resolution` | `1K` | `1K`/`2K`/`4K`/`8K`；`8K` 仅 Nano Banana 3 支持，其它模型自动降级，Nano Banana 3 不支持 `0.5K` |
| `aspect_ratio` | `1:1` | 14 档预设比例；其中 `1:4`/`1:8`/`4:1`/`8:1` 极端比例仅 Nano Banana 3/2.1 与 `gemini-3.1-flash-image` 支持 |
| `background` | 空 | 可选空值、`auto`、`transparent`、`opaque`；空值或 `auto` 不传字段，只有 Nano Banana 3 支持 `transparent`/`opaque`（最终输出格式由上游返回决定，偶发仍可能返回不透明图） |
| `max_reference_images` | `6` | Google 模板默认最多使用 6 张；模型上限为 14 张，超过后按顺序截取 |
| `enable_text_response` | `false` | 开启后同时返回文本与图片 |
| `enable_grounding` | `false` | 启用 Google 搜索接地 |

Nano Banana 3 仅付费层级可用，单张图价格约为 1K $0.034、2K $0.05、4K $0.113、8K $0.34。4K/8K 生成耗时较长，建议把 `retry_settings.total_timeout` 从默认 120 秒调到 300 秒；参考图较多时可将 `max_reference_images` 调高到不超过 14。

## gemini_interactions（Gemini Interactions API 专用配置）

Gemini 官方 Interactions 端点（2026-06 GA），承载 Nano Banana 系列模型；与 legacy `google`（generateContent）并存，按需二选一或同时配置。

模板字段：

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `model` | `gemini-3.1-flash-image` | 推荐 `gemini-3.1-flash-image` / `gemini-3-pro-image` / `gemini-3.1-flash-lite-image` / `gemini-nano-banana-3` / `gemini-nano-banana-2.1` |
| `resolution` | `1K` | `1K`/`2K`/`4K`/`8K`；`8K` 仅 Nano Banana 3 支持，其它模型自动降级，Nano Banana 3 不支持 `0.5K` |
| `aspect_ratio` | `1:1` | 支持 14 档比例，包含 `1:4`/`1:8`/`4:1`/`8:1`；Nano Banana 3/2.1 与 3.1 系支持极端比例 |
| `background` | 空 | 可选空值、`auto`、`transparent`、`opaque`；空值或 `auto` 不传字段，只有 Nano Banana 3 支持 `transparent`/`opaque`（最终输出格式由上游返回决定，偶发仍可能返回不透明图） |
| `max_reference_images` | `14` | 官方上限 14 张，超出截取 |
| `enable_text_response` | `false` | 开启后 `response_format` 传数组，同时返回文本与图片 |
| `enable_grounding` | `false` | 启用 Google 搜索接地（lite 不支持） |
| `image_search` | `false` | 接地中加入 Image Search，Nano Banana 3/2.1 与 3.1 Flash Image 支持 |
| `thinking_level` | 空 | `minimal`/`medium`/`high`；Nano Banana 3/2.1 支持三档，`gemini-3.1-flash-image` 仍支持 `minimal`/`high`，留空用模型默认 |

行为说明：

- 请求固定 `store: false`，请求内容不在 Google 侧留存；Interactions API 暂不支持自定义 safety settings，配置了也会忽略并记录日志。
- 自定义 `api_base` 缺版本前缀时自动补 `/v1beta`。
- 官方文档：<https://ai.google.dev/gemini-api/docs/image-generation>；Imagen 系列已于 2026-08-17 停服，请勿再配置 Imagen 模型。
- 工作台临时参数面板按模型家族展示可生效的选项：仅 Nano Banana 3 显示背景透明度配置，仅 Nano Banana 3 与 Nano Banana 2.1 提供 medium 思考等级；其它模型不展示不支持的选项。

## vertex_settings（Vertex AI 专用配置）

配置路径：`provider_settings.provider_overrides` 中选择 `vertex` 模板。接入 Google Cloud Vertex AI（Agent Platform）的 Gemini 图像生成端点（`generateContent` 协议，与 `google` 模板同构，但端点与认证方式不同）。

**认证二选一（互斥，一个条目只能配置一个凭证）**：

- **服务账号 JSON 凭证**（`service_account_files`，type=file）：上传 `.json` 文件或直接粘贴密钥 JSON 内容均可（工作台凭证框两者都支持，也可填文件路径；配置页上传的文件保存在插件目录 `files/` 下，记录相对路径）。需具备 Vertex AI User 权限。插件以 RS256 JWT 换取 Bearer 访问令牌并缓存至过期前自动刷新；令牌请求与生成请求走同一代理。
- **Express API Key**（`api_keys`）：Vertex AI Express 模式的 API Key，最多填一个，走 `https://aiplatform.googleapis.com/v1/publishers/google/models/{model}:generateContent`，支持每日限额。

两种凭证互斥：同时配置、上传多个服务账号凭证或填写多个 API Key 的条目在加载时直接报错跳过（studio 保存同样会被校验拦截）。服务账号凭证走项目级端点（`https://{location}-aiplatform.googleapis.com/v1/projects/{project}/locations/{location}/publishers/google/models/{model}:generateContent`）；`project_id` 留空时自动从凭证 JSON 的 `project_id` 读取。

模板字段：

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `model` | `gemini-3-pro-image` | 如 `gemini-3-pro-image`、`gemini-3.1-flash-image`、`gemini-2.5-flash-image` |
| `service_account_files` | `[]` | 服务账号 JSON 凭证：上传文件或直接粘贴 JSON 内容，最多一个 |
| `api_keys` | 空 | Express 模式 API Key（单个，字符串填写）；与服务账号凭证互斥 |
| `project_id` | 空 | GCP 项目 ID；服务账号凭证含 project_id 时可留空 |
| `location` | `global` | 区域，如 `us-central1`、`europe-west4`、`global`（决定端点主机） |
| `api_base` | 空 | 留空自动推导；填写后以其为根（代理网关场景），缺版本前缀自动补 `/v1` |
| `resolution` | `1K` | `1K`/`2K`/`4K`/`8K`（imageConfig.imageSize）；`8K` 仅 Nano Banana 3 支持（需保持 `location: global`），其余模型自动降级 |
| `aspect_ratio` | `1:1` | 标准 14 种长宽比 |
| `max_reference_images` | `14` | 参考图上限，超出截取 |
| `person_generation` | 空 | `imageConfig.personGeneration`：`allow_all`/`allow_adult`/`allow_none`；被人物/人脸安全过滤拦截时可尝试 `allow_all` |
| `enable_text_response` | `false` | 同时返回文本与图片 |
| `enable_grounding` | `false` | Google 搜索接地 |

安全过滤与错误处理：

- 提示词被拦截（响应含 `promptFeedback.blockReason`）或生成结果被拦截（`finishReason` 为 `IMAGE_SAFETY` / `IMAGE_PROHIBITED_CONTENT` / `PROHIBITED_CONTENT` / `SAFETY` / `BLOCKLIST` / `SPII`）时，报「内容安全过滤未通过」且不可重试，会继续尝试下一候选。
- `raiFilteredReason` 中的官方支持代码会翻译为类别名（如 `56562880` → 暴力内容、`39322892` → 人物/人脸、`90789179` → 性相关内容），便于定位拦截原因。
- 429/`RESOURCE_EXHAUSTED` 按配额错误可重试并触发 Key 轮换；401/403 不可重试，直接换下一候选。
- 模型目录未接入 Vertex 协议，模型名需手动填写（studio 拉取按钮会提示暂不支持）。

依赖：使用服务账号凭证需 `cryptography`（已加入 requirements.txt）；仅用 Express API Key 无额外依赖。

官方文档：<https://docs.cloud.google.com/vertex-ai/generative-ai/docs/multimodal/image-generation>
