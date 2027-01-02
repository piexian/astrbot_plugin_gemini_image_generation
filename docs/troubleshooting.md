# 故障排除

## 配置迁移说明

v2.0.0 重构了生图供应商配置，`api_settings` 和旧的全局 `api_type` 不再作为生图入口。升级后需要在 `供应商配置` 中添加至少一个有效供应商模板。

本次不会继续复用 AstrBot 本体供应商配置。请在插件配置里填写供应商自己的 `api_keys`、`model`、`api_base` 等字段。

历史配置迁移仍会处理旧版限流和快速模式结构。首次加载新版插件时，会自动尝试迁移旧配置并在插件数据目录下写入迁移标记。

主要迁移内容：

- `limit_settings` 中的旧版限流字段会迁移为 `rate_limit_rules`。
- `quick_mode_settings` 会从 object 格式迁移为 `template_list` 格式。
- 迁移前会生成配置备份，文件名类似 `config_backup_pre_v1.9.0_*.json`。

如果升级后 WebUI 配置模板显示异常，建议按顺序处理：

1. 重载插件或重启 AstrBot，让迁移逻辑完整执行。
2. 检查插件数据目录中的配置备份。
3. 打开 WebUI 重新保存插件配置。
4. 如仍异常，参考 [CHANGELOG.md](https://github.com/piexian/astrbot_plugin_gemini_image_generation/blob/master/CHANGELOG.md) 中对应版本记录核对配置结构。

## 常见问题

| 问题 | 处理方式 |
|------|----------|
| API 错误 | 检查 `provider_settings.provider_overrides` 中的 API Key、模型名称和供应商模板是否正确 |
| 日志提示 `未找到任何有效供应商配置` | 在 `provider_settings.provider_overrides` 中添加供应商模板，并确认模板名称、模型字段和 `api_keys` 有效 |
| 轮询表供应商未生效 | `provider_polling` 只能填写 `google/openai/agnes_ai/xai/minimax/openai_images/doubao/sensenova/dashscope` 等模板名；重复项会去重，未知项会跳过 |
| 日志提示 `供应商已下线，已忽略: stepfun` | 阶跃星辰图像渠道自 2026-10-10 起整体停服（模型与 images 接口均下线），插件已移除该渠道；旧配置里的 stepfun 条目会自动忽略，请改用其他供应商 |
| 日志提示 `供应商已下线，已忽略: senseaudio` | SenseAudio 官方 API 域名已停止解析（NXDOMAIN），插件已移除该渠道；旧配置里的 senseaudio 条目会自动忽略，请改用其他供应商 |
| 生成超时 | 降低分辨率、简化提示词、增加工具超时时间，推荐 `100s+` |
| LLM 工具生图后报 `413` 或上下文爆炸 | 当前版本会过滤 `thought_signature`；如仍出现请检查代理或网关是否把工具结果重新注入上下文 |
| 后台生图完成后未发图，或日志提示无法识别 AstrBot 版本／会话状态 | 检查会话是否暂停、是否处于 `id_blacklist`、是否关闭会话 LLM 或触发停止请求；若提示无法识别 AstrBot 版本，请确认环境已按 `requirements.txt` 安装 `packaging>=24.2` 且能读取 AstrBot 版本。已生成的图片仍可通过任务查询或画廊获取 |
| 无法获取头像 | 确认使用 NapCat 平台，并检查网络权限 |
| 切图效果不佳 | 尝试 `/切图 4 4` 手动指定网格，或配置 `vision_provider_id` |
| 白底透明化不稳定 | 优先使用主体吸附模式；复杂背景建议用专门抠图工具处理 |
| 中文乱码（local 模式） | 字体优先从 `astrdark.cyou` 镜像下载，失败后回退 Noto 官方 GitHub。每个下载源优先使用插件 `proxy`，未设置时使用 HTTPS/HTTP 代理环境变量；代理失败后尝试直连。也可手动放置 `.ttf`、`.otf` 或 `.ttc` 中文字体到 `tl/` 目录 |
| 网络连接失败 | 在 `provider_settings.proxy` 或具体供应商条目中配置代理地址 |
| OpenAI Images 尺寸报错 | 检查 `custom_size` 是否为合法 `WxH`，并满足官方尺寸约束 |

## OpenAI Images 尺寸检查

`size_mode=custom` 时，`custom_size` 必须满足：

- 格式为 `WxH`，支持 `x` 或 `×`
- 最大边 `<= 3840`
- 宽高均为 `16` 的倍数
- 长短边比 `<= 3:1`
- 总像素在 `655360-8294400` 之间

示例：

```text
1024x1024
1536x1024
2048x1152
3840x2160
```

非法示例：

```text
2048x1080  # 高度不是 16 的倍数
4096x2304  # 最大边超过 3840
2048x512   # 长短边比超过 3:1
```

在 WebUI 中切换到 `size_mode=custom` 后，`resolution` 和 `aspect_ratio` 会被隐藏，只保留 `custom_size`。如果想重新使用预设分辨率和长宽比，请把 `size_mode` 切回 `preset`。

## 表情包切图限制

自动切图不是稳定的排版引擎，效果取决于模型输出：

- 模型没生成稳定网格时，网格检测会失败或切偏。
- 文字、装饰、边框可能被主体吸附算法识别为独立对象。
- 白底透明化依赖前景/背景差异，淡色描边、复杂背景、阴影会降低成功率。

建议按顺序尝试：

1. 使用 `/切图 4 4` 明确指定网格。
2. 在提示词里要求统一边距、规则网格、不要贴边。
3. 配置 `vision_provider_id` 让视觉模型辅助识别行列。
4. 对特别重要的表情包使用专门切图或抠图工具。

## 调试方式

开启 AstrBot debug 模式查看详细日志。切图相关日志会记录网格识别、主体吸附、远程图片下载和裁剪耗时。

如果需要反馈问题，请尽量附上：

- 插件版本
- AstrBot 版本
- 供应商候选名称和模型名
- 触发命令
- 相关日志
- 原图或生成图
