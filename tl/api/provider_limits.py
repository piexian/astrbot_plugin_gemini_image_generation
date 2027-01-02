"""各 provider 参考图与提示词等关键上限的集中定义。

修改前请确认对应官方文档,避免运行时被服务端拒绝。
"""

from __future__ import annotations

from typing import Final

# 参考图最大数量(含编辑/识图/续图场景)。
MAX_REFERENCE_IMAGES_GOOGLE: Final[int] = 14
# Interactions API 官方上限 14 张（lite 14 / flash 10+4 / pro 6+5+3 按模型分层）
MAX_REFERENCE_IMAGES_GEMINI_INTERACTIONS: Final[int] = 14
MAX_REFERENCE_IMAGES_DOUBAO: Final[int] = 14
MAX_REFERENCE_IMAGES_DOUBAO_SEEDREAM_5_PRO: Final[int] = 10
MAX_REFERENCE_IMAGES_OPENAI_COMPAT: Final[int] = 6
# OpenAI Images API /v1/images/edits 单请求最多 16 张参考图
MAX_REFERENCE_IMAGES_OPENAI_IMAGES: Final[int] = 16
# MiniMax 官方图生图指南：每次请求仅支持一张主体参考图。
MAX_REFERENCE_IMAGES_MINIMAX: Final[int] = 1
# MiniMax-H3-Image 官方图片编辑接口支持 1-16 张参考图。
MAX_REFERENCE_IMAGES_MINIMAX_H3: Final[int] = 16
# qwen-image-3.0 系列编辑接口官方限定 1-3 张输入图
MAX_REFERENCE_IMAGES_DASHSCOPE_QWEN3: Final[int] = 3
# qwen-image-3.5 与 qwen-image-2.1 系列编辑接口官方支持 1-10 张输入图
MAX_REFERENCE_IMAGES_DASHSCOPE_QWEN35: Final[int] = 10
# 官方 images/edits 参考图数量为 1–5 张
MAX_REFERENCE_IMAGES_SENSENOVA: Final[int] = 5
# SenseAudio 的 reference 字段为单个 URL / Data URI。
MAX_REFERENCE_IMAGES_SENSEAUDIO: Final[int] = 1
# ModelScope 编辑接口官方仅证实单图输入，保守默认 1 张（用户可在配置调高）
MAX_REFERENCE_IMAGES_MODELSCOPE: Final[int] = 1
MAX_REFERENCE_IMAGES_DASHSCOPE: Final[int] = 9
# SiliconFlow 编辑模型参考图上限：Qwen-Image-Edit-2509 最多 3 张（经典 Edit 仅 1 张，provider 内分层）
MAX_REFERENCE_IMAGES_SILICONFLOW: Final[int] = 3
