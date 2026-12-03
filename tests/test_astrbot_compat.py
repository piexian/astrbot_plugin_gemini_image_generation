import sys
import types
from importlib.metadata import PackageNotFoundError

import pytest
from packaging.version import Version

from tl import astrbot_compat

_MISSING_VERSION = object()


def _install_fake_astrbot(
    monkeypatch, *, runtime_version=_MISSING_VERSION, cli_version=_MISSING_VERSION
):
    astrbot_module = types.ModuleType("astrbot")
    astrbot_module.__path__ = []
    if runtime_version is not _MISSING_VERSION:
        astrbot_module.__version__ = runtime_version
    monkeypatch.setitem(sys.modules, "astrbot", astrbot_module)

    cli_module = types.ModuleType("astrbot.cli")
    if cli_version is not _MISSING_VERSION:
        cli_module.__version__ = cli_version
    monkeypatch.setitem(sys.modules, "astrbot.cli", cli_module)


@pytest.mark.parametrize(
    ("raw_version", "async_manager", "stop_registry", "native_background"),
    [
        ("4.10.4", False, False, False),
        ("4.10.6", False, False, False),
        ("4.11.0", True, False, False),
        ("4.28.2", True, False, False),
        ("4.29.0b1", True, False, False),
        ("4.29.0b2", True, True, False),
        ("4.29.0", True, True, False),
        ("4.29.4", True, True, False),
        ("4.30.0a1", False, True, True),
        ("4.30.0-alpha.1", False, True, True),
        ("4.30.0b1", False, True, True),
        ("4.30.0-beta.1", False, True, True),
    ],
)
def test_feature_boundaries(
    monkeypatch, raw_version, async_manager, stop_registry, native_background
):
    monkeypatch.setattr(astrbot_compat, "ASTRBOT_VERSION", Version(raw_version))

    assert astrbot_compat.has_async_session_manager() is async_manager
    assert astrbot_compat.has_background_stop_registry() is stop_registry
    assert astrbot_compat.has_native_background_task() is native_background


def test_unknown_version_has_no_capabilities(monkeypatch):
    monkeypatch.setattr(astrbot_compat, "ASTRBOT_VERSION", None)

    assert not astrbot_compat.has_async_session_manager()
    assert not astrbot_compat.has_background_stop_registry()
    assert not astrbot_compat.has_native_background_task()


def test_detect_version_prefers_runtime_module_over_distribution_metadata(monkeypatch):
    _install_fake_astrbot(monkeypatch, runtime_version="4.30.2")
    monkeypatch.setattr(astrbot_compat, "distribution_version", lambda name: "4.29.4")

    assert astrbot_compat._detect_astrbot_version() == Version("4.30.2")


def test_detect_version_uses_distribution_metadata(monkeypatch):
    _install_fake_astrbot(monkeypatch)
    monkeypatch.setattr(
        astrbot_compat, "distribution_version", lambda name: "4.30.0-beta.1"
    )

    assert astrbot_compat._detect_astrbot_version() == Version("4.30.0b1")


def test_detect_version_uses_public_cli_when_runtime_version_missing(monkeypatch):
    _install_fake_astrbot(monkeypatch, cli_version="4.29.0")
    monkeypatch.setattr(astrbot_compat, "distribution_version", lambda name: "4.28.0")

    assert astrbot_compat._detect_astrbot_version() == Version("4.29.0")


def test_detect_version_skips_invalid_runtime_version(monkeypatch):
    _install_fake_astrbot(
        monkeypatch, runtime_version="not-a-version", cli_version="4.29.0"
    )
    monkeypatch.setattr(astrbot_compat, "distribution_version", lambda name: "4.28.0")

    assert astrbot_compat._detect_astrbot_version() == Version("4.29.0")


def test_detect_version_skips_invalid_cli_version(monkeypatch):
    _install_fake_astrbot(monkeypatch, cli_version="not-a-version")
    monkeypatch.setattr(astrbot_compat, "distribution_version", lambda name: "4.29.4")

    assert astrbot_compat._detect_astrbot_version() == Version("4.29.4")


def test_detect_version_returns_none_when_all_sources_missing(monkeypatch):
    def missing_distribution(name):
        raise PackageNotFoundError(name)

    _install_fake_astrbot(monkeypatch)
    monkeypatch.setattr(astrbot_compat, "distribution_version", missing_distribution)

    assert astrbot_compat._detect_astrbot_version() is None
