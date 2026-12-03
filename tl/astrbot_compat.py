"""AstrBot 版本探测与后台通知能力边界。"""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as distribution_version

from packaging.version import InvalidVersion, Version

_ASYNC_SESSION_MANAGER = Version("4.11.0")
_BACKGROUND_STOP_REGISTRY = Version("4.29.0b2")
_NATIVE_BACKGROUND_TASK = Version("4.30.0a1")


def _parse_version(raw_version: object) -> Version | None:
    try:
        return Version(raw_version)
    except (InvalidVersion, TypeError):
        return None


def _detect_astrbot_version() -> Version | None:
    """按运行时模块、旧版 CLI 和发行元数据顺序读取 AstrBot 版本。"""
    try:
        from astrbot import __version__ as raw_version
    except (ImportError, AttributeError):
        pass
    else:
        parsed_version = _parse_version(raw_version)
        if parsed_version is not None:
            return parsed_version

    try:
        from astrbot.cli import __version__ as raw_version
    except (ImportError, AttributeError):
        pass
    else:
        parsed_version = _parse_version(raw_version)
        if parsed_version is not None:
            return parsed_version

    try:
        raw_version = distribution_version("astrbot")
    except PackageNotFoundError:
        return None
    return _parse_version(raw_version)


ASTRBOT_VERSION = _detect_astrbot_version()


def has_async_session_manager() -> bool:
    return (
        ASTRBOT_VERSION is not None
        and _ASYNC_SESSION_MANAGER <= ASTRBOT_VERSION < _NATIVE_BACKGROUND_TASK
    )


def has_background_stop_registry() -> bool:
    return ASTRBOT_VERSION is not None and ASTRBOT_VERSION >= _BACKGROUND_STOP_REGISTRY


def has_native_background_task() -> bool:
    """AstrBot 4.30+ 的 FunctionTool.is_background_task 原生后台任务能力。"""
    return ASTRBOT_VERSION is not None and ASTRBOT_VERSION >= _NATIVE_BACKGROUND_TASK
