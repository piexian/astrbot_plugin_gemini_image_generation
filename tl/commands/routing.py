"""还原命令提示词并识别聊天轮询范围内的供应商和模型。"""

from __future__ import annotations

import shlex
from collections.abc import Iterable
from typing import TYPE_CHECKING

from ..provider_capabilities import parse_model_selector

if TYPE_CHECKING:
    from ..plugin_config import ProviderCandidate


def split_args(text: str) -> list[str]:
    """按引号拆分参数，遇到未闭合的引号时按空白拆分。"""
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def command_prompt(
    message: str, raw_prompt: str, command: str, subcommand: str | None = None
) -> str:
    """从原始消息还原完整提示词，避免宿主只取到第一个参数。"""
    tokens = split_args((message or "").strip())
    fallback = (raw_prompt or "").strip()
    for index, token in enumerate(tokens):
        if token.lstrip("/").lstrip("!") != command:
            continue
        start = index + 1
        if (
            subcommand
            and start < len(tokens)
            and tokens[start].lstrip("/").lstrip("!") == subcommand
        ):
            start += 1
        return " ".join(tokens[start:]).strip() or fallback
    return fallback


def parse_generation_route(
    prompt: str, candidates: Iterable[ProviderCandidate] | None
) -> tuple[str, str | None, str | None]:
    """仅在首个参数能明确选择供应商或模型时将它从提示词中移除。"""
    text = str(prompt or "").strip()
    tokens = split_args(text)
    if not tokens:
        return text, None, None
    provider, model, consumed = parse_model_selector(tokens[0], list(candidates or ()))
    if not consumed:
        return text, None, None
    return " ".join(tokens[1:]).strip(), provider, model
