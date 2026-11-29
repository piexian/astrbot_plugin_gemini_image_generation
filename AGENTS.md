# 仓库约定

本文件约束本仓库的代码、测试、文档与 CI 改动，提交者和编码 agent 都按这里执行。

## 修改范围

- 先读再改：`tl/core/` 是调度核心（scheduler、router、job_store、states），改它要连带检查 `tl/` 适配层（tool、sdk、tracking、bridge）与 `tests/` 中的对应用例。
- 一次改动只解决一件事：重构、格式化、修 bug 不混在同一个提交，修 bug 时不顺手改无关文件。
- 行为变化必须带测试，测试要覆盖真实边界（截止时间、取消、并发、投递失败），不写只复述实现的断言。
- 偶发失败的用例先定位原因：放宽同步栅栏可以接受，改变终态语义要落到产品代码，并同步更新既有用例的期望。
- 接口、配置字段、对外文案或状态语义变化时，同步 `README.md`、`docs/` 与 `CHANGELOG.md`。
- 不提交产物与临时文件：`.venv/`、`.pytest_cache/`、`.ruff_cache/`、`artifacts/`、日志与截图。

## 提交

- 标题是一句中文摘要加语义前缀：`fix:`、`feat:`、`refactor:`、`docs:`、`test:`、`ci:`、`chore:`，必要时带作用域，例如 `fix(background): 保留不可匹配图片回执占位并精简测试`。
- 标题以动词开头，写清修了什么、变成什么，控制在 72 字符内，末尾不加句号；不写「更新代码」「修复问题」这类空话，也不在标题里堆实现细节。
- 需要解释原因、影响范围或迁移方式时才写正文：与标题空一行，行宽同样控制在 72 字符内，列表用 `-`；实现细节留在代码与文档里，不在提交信息里复述。
- 关联 Issue 写在正文末尾，用 `Fixes #123` 表示关闭、`Refs #123` 表示相关。
- 破坏性变更新增标记 `!`（如 `feat!: 移除旧上传参数`）并在正文写 `BREAKING CHANGE:` 说明影响与迁移方式。
- 每个提交自身可构建、可测试：实现和对应的测试、文档、`CHANGELOG.md` 放在同一个提交里，不拆成「改实现」和「补测试」两次提交。
- 一个提交一个主题；提交前用 `git status` 核对，只暂存本次涉及的文件，禁止 `git add -A` 打包无关改动，也不漏掉必须一起提交的测试与文档。
- 版本发布单独一个 `chore: 更新更新日志并升级版本至 vX.Y.Z` 提交，不与功能改动混在一起。
- 提交信息里不写生成工具署名（`Generated with ...`、`Co-authored-by: <agent>`），提交身份与仓库维护者一致，不改写别人的提交作者信息。
- 推送即定稿：已推送到远端的历史禁止 amend、rebase 或强制推送，修正以新提交追加；未推送的本地提交可以整理。
- 不跳过钩子，不使用 `--no-verify`。

## 注释与文档

- 注释用中文，一句话说清这段实现做什么，或在原因不显然时说明为什么这样做；不复述代码，不写装饰性分隔线、emoji、`TODO` 和注释掉的旧实现。
- 值得写注释的是时间窗、并发顺序、协议约束与兼容绕行，显而易见的赋值不加注释。
- 打印统一用 `logger`，提交前清掉 `print` 与调试输出。
- docstring 一行说明职责，参数与返回值交给签名表达。
- 文档面向使用者：`README.md` 讲能力与配置，`docs/` 放细节矩阵，`CHANGELOG.md` 按版本记录对外变化。

## 测试与检查

- 改完跑 `pytest -q`，并行时用 `pytest -n auto --dist loadfile -q`。
- `ruff format --check .` 与 `ruff check .` 必须干净，参数与 CI 保持一致。
- 工作流或配置改动先在本地跑一遍工作流里的命令，并用 `python3 -c "import yaml;yaml.safe_load(open('<文件>'))"` 校验 YAML 语法。
- 提交前自检：行为是否真的改变、边界是否覆盖、是否夹带无关改动、文档是否同步。

## PR

- 每个 PR 一个主题，从 `master` 拉 `fix/<简述>` 或 `feat/<简述>` 分支。
- 必须按 `.github/pull_request_template.md` 填写，四段都写实：「改动说明」写清问题与做法，「改动类型」按实际勾选，「关联 Issue」用 `Fixes #123`，「测试情况」只勾真正跑过的检查。
- 描述里给出验证方式与结果；状态语义、配置字段、对外文案的变化单独说明。
- 合并前 `master` 的必需检查必须全绿：`Pytest (Python 3.12)`、`Frontend (Vue & Vite+)`、`Lint & Format`、`Syntax Check`、`Metadata Check`。
- 路径过滤交给工作流内部的 `changes` 作业判断，不要在 `on.push` / `on.pull_request` 顶层加 `paths-ignore` 跳过整条工作流：必需检查不上报会让 PR 无法合并。
- 合并前同步最新 `master` 并解决冲突，不带着已知失败的用例合并。

## LLM 工具图片输出

- 本插件的 LLM 工具允许模型输入 `ImageContent`、Base64 和 `data:image/...`，用于参考图解析；这些输入格式不得未经处理回传。
- 本插件的 LLM 工具输出禁止包含 `ImageContent`、Base64 图片数据或 `data:` URI，避免大图片直接进入模型上下文。
- 生图结果统一返回可用位置：本地文件路径优先；公开可访问的 HTTP(S) URL 可同时返回；带签名、Token、Key 或其他身份认证参数的 URL 不返回给模型，能落盘时仅返回本地路径。
- 后台回灌、任务查询、生成历史和批量结果同样遵守上述输出边界。AstrBot 自带的读图、发图工具属于宿主能力，不受本插件 LLM 工具输出规则约束。
- 修改 LLM 工具结果格式时，必须同步检查 `tl/llm_tools.py`、`tl/llm_output.py`、`tl/background_dispatch.py`、`tl/background_notify.py`、`tl/v2_tool_delivery.py`、`tl/batch_generation.py` 和对应测试。

## 配置 hint 规范

- `_conf_schema.json` 的 hint 一句话讲清字段用途与生效范围，禁止罗列型号 ID 清单或逐模型枚举值；细节矩阵只放 `docs/config.md`，hint 至多写「因模型而异 / 详见文档」。
- 违规示例：doubao `endpoint_id` 曾把七个模型 ID（含下线标注）塞进一条 hint，minimax `api_base` 曾把国际站规格差异写进 hint；触碰这些字段时顺手修剪。
