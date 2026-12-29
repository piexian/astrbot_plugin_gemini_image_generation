from __future__ import annotations

import asyncio
import sys
import types
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if "tl" not in sys.modules:
    tl_module = types.ModuleType("tl")
    tl_module.__path__ = [str(ROOT / "tl")]
    sys.modules["tl"] = tl_module

if "tl.tl_utils" not in sys.modules:
    tl_utils_module = types.ModuleType("tl.tl_utils")

    def _save_base64_image(*args, **kwargs):
        return None

    def _encode_file_to_base64(*args, **kwargs):
        return ""

    def _format_error_message(message, *args, **kwargs):
        return str(message)

    def _get_temp_dir():
        return ROOT

    tl_utils_module.save_base64_image = _save_base64_image
    tl_utils_module.encode_file_to_base64 = _encode_file_to_base64
    tl_utils_module.format_error_message = _format_error_message
    tl_utils_module.get_temp_dir = _get_temp_dir
    sys.modules["tl.tl_utils"] = tl_utils_module


class _BootstrapLogger:
    def warning(self, message: str, *args, **kwargs) -> None:
        return None

    def debug(self, message: str, *args, **kwargs) -> None:
        return None

    def info(self, message: str, *args, **kwargs) -> None:
        return None

    def error(self, message: str, *args, **kwargs) -> None:
        return None


if "astrbot.api" not in sys.modules:
    astrbot_module = types.ModuleType("astrbot")
    api_module = types.ModuleType("astrbot.api")
    api_module.logger = _BootstrapLogger()
    astrbot_module.api = api_module
    sys.modules["astrbot"] = astrbot_module
    sys.modules["astrbot.api"] = api_module

    web_module = types.ModuleType("astrbot.api.web")
    for name in (
        "error_response",
        "file_response",
        "json_response",
        "request",
        "stream_response",
    ):
        setattr(web_module, name, None)
    sys.modules[web_module.__name__] = web_module

    workspace_module = types.ModuleType("astrbot.core.workspace")
    workspaces = TemporaryDirectory(prefix="gemini-test-workspaces-")
    workspace_module.default_workspace_root = lambda umo: (
        Path(workspaces.name) / quote(umo, safe="")
    )

    async def _resolve_workspace_root(umo):
        return workspace_module.default_workspace_root(umo)

    workspace_module.resolve_workspace_root_for_umo = _resolve_workspace_root
    sys.modules[workspace_module.__name__] = workspace_module

    registry_module = types.ModuleType("astrbot.core.utils.active_event_registry")

    def _get_background_stop_signal(event):
        get_extra = getattr(event, "get_extra", lambda key: None)
        signal = get_extra("_background_stop_signal")
        if signal is None:
            signal = asyncio.Event()
            if hasattr(event, "set_extra"):
                event.set_extra("_background_stop_signal", signal)
        if get_extra("agent_stop_requested"):
            signal.set()
        return signal

    registry_module.active_event_registry = types.SimpleNamespace(
        get_background_stop_signal=_get_background_stop_signal
    )
    sys.modules[registry_module.__name__] = registry_module


try:
    import_module("mcp.types")
except ModuleNotFoundError as exc:
    if exc.name != "mcp":
        raise

    @dataclass
    class _TextContent:
        type: str
        text: str

    @dataclass
    class _CallToolResult:
        content: list[_TextContent]

    mcp_module = types.ModuleType("mcp")
    mcp_module.types = types.ModuleType("mcp.types")
    mcp_module.types.TextContent = _TextContent
    mcp_module.types.CallToolResult = _CallToolResult
    sys.modules["mcp"] = mcp_module
    sys.modules["mcp.types"] = mcp_module.types


def pytest_sessionstart(session) -> None:
    """测试进程关闭 SQLite 磁盘 fsync，保持 WAL 与权限语义不变以消除无谓 I/O 等待。"""
    from tl.core.job_store import SQLiteJobStore

    original_configure = SQLiteJobStore._configure_connection

    def _fast_configure(self: SQLiteJobStore) -> None:
        original_configure(self)
        self._connection.execute("PRAGMA synchronous=OFF")

    SQLiteJobStore._configure_connection = _fast_configure
