from __future__ import annotations

import urllib.parse

import pytest

from tl.core.errors import PathPolicyError
from tl.core.path_policy import PathPolicy, check_remote_url


def _policy(tmp_path) -> PathPolicy:
    return PathPolicy((tmp_path / "allowed",))


def _make_tree(tmp_path):
    root = tmp_path / "allowed"
    root.mkdir()
    return root


# ---- 本地路径 ----


def test_bare_path_inside_root(tmp_path) -> None:
    root = _make_tree(tmp_path)
    target = root / "ref.png"
    target.write_bytes(b"png")
    policy = _policy(tmp_path)
    assert policy.validate_local_path(str(target)) == target.resolve()
    assert policy.validate_local_path(target) == target.resolve()


def test_file_uri_inside_root(tmp_path) -> None:
    root = _make_tree(tmp_path)
    target = root / "ref.png"
    target.write_bytes(b"png")
    assert _policy(tmp_path).validate_local_path(target.as_uri()) == target.resolve()


def test_percent_encoded_file_uri(tmp_path) -> None:
    root = _make_tree(tmp_path)
    target = root / "a b.png"
    target.write_bytes(b"png")
    quoted = urllib.parse.quote(str(target))
    assert _policy(tmp_path).validate_local_path(f"file://{quoted}") == target.resolve()


def test_root_itself_allowed(tmp_path) -> None:
    root = _make_tree(tmp_path)
    assert _policy(tmp_path).validate_local_path(root) == root.resolve()


def test_relative_path_rejected(tmp_path) -> None:
    with pytest.raises(PathPolicyError):
        _policy(tmp_path).validate_local_path("allowed/ref.png")


def test_empty_path_rejected(tmp_path) -> None:
    with pytest.raises(PathPolicyError):
        _policy(tmp_path).validate_local_path("")


def test_path_outside_root_rejected(tmp_path) -> None:
    outside = tmp_path / "outside" / "ref.png"
    outside.parent.mkdir()
    outside.write_bytes(b"x")
    with pytest.raises(PathPolicyError):
        _policy(tmp_path).validate_local_path(outside)


def test_dotdot_traversal_rejected(tmp_path) -> None:
    root = _make_tree(tmp_path)
    traversing = root / ".." / "outside.png"
    with pytest.raises(PathPolicyError):
        _policy(tmp_path).validate_local_path(traversing)


def test_symlink_escape_rejected(tmp_path) -> None:
    root = _make_tree(tmp_path)
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"x")
    link = root / "escape.png"
    link.symlink_to(outside)
    with pytest.raises(PathPolicyError):
        _policy(tmp_path).validate_local_path(link)


def test_symlink_within_root_allowed(tmp_path) -> None:
    root = _make_tree(tmp_path)
    inner = root / "real.png"
    inner.write_bytes(b"x")
    link = root / "alias.png"
    link.symlink_to(inner)
    assert _policy(tmp_path).validate_local_path(link) == inner.resolve()


def test_file_uri_remote_host_rejected(tmp_path) -> None:
    with pytest.raises(PathPolicyError):
        _policy(tmp_path).validate_local_path("file://evil.example/etc/passwd")


def test_file_uri_with_query_rejected(tmp_path) -> None:
    with pytest.raises(PathPolicyError):
        _policy(tmp_path).validate_local_path("file:///tmp/a.png?x=1")


# ---- 远端 URL ----


@pytest.mark.parametrize(
    "url",
    [
        "ftp://93.184.216.34/img.png",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http:///img.png",
        "https://user:pass@example.com/a.png",
    ],
)
def test_url_scheme_host_and_userinfo_rejected(url) -> None:
    with pytest.raises(PathPolicyError):
        check_remote_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://93.184.216.34/img.png",
        "https://[2606:4700::1111]/img.png",
        "HTTP://93.184.216.34/img.png",
        "https://example.com/img.png?token=secret",
        "http://127.0.0.1:8080/img.png",
        "http://169.254.169.254/latest/meta-data/",
    ],
)
def test_public_urls_allowed(url) -> None:
    assert check_remote_url(url) == url


def test_remote_url_is_stripped() -> None:
    assert check_remote_url("  https://example.com/a.png  ") == (
        "https://example.com/a.png"
    )


@pytest.mark.asyncio
async def test_archive_redirect_to_non_http_is_not_followed(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import tl.web_studio_service as module
    from tests.test_web_studio_service import _config
    from tl.generation_tracker import GenerationTracker
    from tl.web_studio_service import WebStudioService

    requested = []

    class Response:
        status = 302
        headers = {"Location": "file:///etc/passwd"}
        content_length = None
        content = SimpleNamespace()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class Session:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def get(self, url, **kwargs):
            requested.append(url)
            return Response()

    monkeypatch.setattr(module.aiohttp, "ClientSession", Session)
    tracker = GenerationTracker(tmp_path, 20)
    service = WebStudioService(None, tracker, _config(), tmp_path)
    try:
        with pytest.raises(PathPolicyError):
            await service._download_remote_image("https://example.com/start.png")
        assert requested == ["https://example.com/start.png"]
    finally:
        await tracker.close()
