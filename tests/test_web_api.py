from __future__ import annotations

import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, StreamingResponse

from tl.generation_tracker import GenerationTracker
from tl.web_api import WebStudioAPI
from tl.web_studio_service import StudioServiceError


def _json_response(data=None, *, status_code=200, headers=None):
    return JSONResponse(data or {}, status_code=status_code, headers=headers)


def _error_response(message, *, status_code=400, data=None, headers=None):
    return _json_response(
        {"status": "error", "message": message, "data": data},
        status_code=status_code,
        headers=headers,
    )


def _file_response(path, *, filename=None, content_type=None, headers=None):
    return FileResponse(
        path, filename=filename, media_type=content_type, headers=headers
    )


def _stream_response(
    content, *, content_type="text/event-stream", status_code=200, headers=None
):
    return StreamingResponse(
        content, media_type=content_type, status_code=status_code, headers=headers
    )


class _Context:
    def __init__(self) -> None:
        self.registered_web_apis = []

    def register_web_api(self, route, handler, methods, desc) -> None:
        for index, entry in enumerate(self.registered_web_apis):
            if entry[0] == route and entry[2] == methods:
                self.registered_web_apis[index] = (route, handler, methods, desc)
                return
        self.registered_web_apis.append((route, handler, methods, desc))


class _Service:
    gallery_dir = None

    def capabilities(self):
        return {"models": []}

    async def generate(self, payload, requester=None):
        return {"job_id": "job-one"}

    async def rearchive_history(self, job_id):
        return {"job_id": job_id, "replaced": 1, "added": 0, "failed": []}

    async def save_uploads(self, files):
        return ["upload.png"]

    async def gallery_image_base64(self, name, *, thumbnail=False):
        return {"mime": "image/jpeg", "b64": "aW1hZ2U="}


def _api(tmp_path, monkeypatch) -> WebStudioAPI:
    import tl.web_api as module

    monkeypatch.setattr(module, "json_response", _json_response)
    monkeypatch.setattr(module, "error_response", _error_response)
    monkeypatch.setattr(module, "file_response", _file_response)
    monkeypatch.setattr(module, "stream_response", _stream_response)
    return WebStudioAPI(GenerationTracker(tmp_path, 20), _Service())


def _match(entries, subpath: str, method: str):
    request_path = f"/{subpath.lstrip('/')}"
    for route, handler, methods, _desc in entries:
        chunks = []
        position = 0
        for match in re.finditer(r"<(?:(path):)?([A-Za-z_][A-Za-z0-9_]*)>", route):
            chunks.append(re.escape(route[position : match.start()]))
            name = match.group(2)
            chunks.append(f"(?P<{name}>.*)" if match.group(1) else f"(?P<{name}>[^/]+)")
            position = match.end()
        chunks.append(re.escape(route[position:]))
        matched = re.fullmatch("".join(chunks), request_path)
        if method.upper() in methods and matched:
            return handler, matched.groupdict()
    return None


@pytest.fixture(params=["generate", "preferences", "delete_history", "providers"])
def json_endpoint(request, tmp_path, monkeypatch):
    api = _api(tmp_path, monkeypatch)
    operation = AsyncMock()
    api.service.config = SimpleNamespace(provider_candidates=[])
    api.service.generate = operation
    api.service.preferences = SimpleNamespace(save=operation)
    api.tracker.delete = operation
    api.providers_service = SimpleNamespace(save_config=operation)
    return getattr(api, request.param), operation


def _json_request(raw):
    async def parse(default=None):
        # Match AstrBot PluginRequest.json: parsing exceptions return the default.
        try:
            return await raw.json()
        except Exception:
            return default

    return SimpleNamespace(
        _request=raw,
        headers=raw.headers,
        cookies=raw.cookies,
        path=raw.url.path,
        method=raw.method,
        json=AsyncMock(side_effect=parse),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("body_source", ["content_length", "chunked", "cached"])
async def test_json_endpoints_preserve_body_limit_413(
    json_endpoint, monkeypatch, body_source
):
    import tl.web_api as module

    endpoint, operation = json_endpoint
    body = json.dumps(
        {
            "prompt": "画" * 20,
            "revision": 1,
            "preferences": {},
            "job_ids": ["job-one"],
        },
        ensure_ascii=False,
    ).encode("utf-8")
    maximum = len(body) - 2
    headers = [(b"content-type", b"application/json")]
    if body_source == "content_length":
        headers.append((b"content-length", str(len(body)).encode()))
    chunks = [body[:-2], body[-2:-1], body[-1:]] if body_source == "chunked" else [body]
    receive = AsyncMock(
        side_effect=[
            {
                "type": "http.request",
                "body": chunk,
                "more_body": index < len(chunks) - 1,
            }
            for index, chunk in enumerate(chunks)
        ]
    )
    raw = Request(
        {"type": "http", "method": "POST", "path": "/", "headers": headers},
        receive,
    )
    if body_source == "cached":
        await raw.json()
        receive.reset_mock()
    adapter = _json_request(raw)
    monkeypatch.setattr(module, "_JSON_MAX_BYTES", maximum)
    monkeypatch.setattr(module, "request", adapter)

    response = await endpoint()

    assert response.status_code == 413
    assert json.loads(response.body) == {
        "status": "error",
        "message": "请求体超过大小限制",
        "data": None,
    }
    operation.assert_not_awaited()
    assert raw._receive is receive
    assert receive.await_count == (2 if body_source == "chunked" else 0)
    assert adapter.json.await_count == (1 if body_source == "chunked" else 0)


@pytest.mark.asyncio
async def test_json_endpoints_reject_malformed_json(json_endpoint, monkeypatch):
    import tl.web_api as module

    endpoint, operation = json_endpoint
    body = b'{"prompt":'
    receive = AsyncMock(
        return_value={"type": "http.request", "body": body, "more_body": False}
    )
    raw = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [(b"content-length", str(len(body)).encode())],
        },
        receive,
    )
    monkeypatch.setattr(module, "request", _json_request(raw))

    response = await endpoint()

    assert response.status_code == 400
    assert json.loads(response.body)["status"] == "error"
    operation.assert_not_awaited()
    receive.assert_awaited_once()
    assert raw._receive is receive


@pytest.mark.asyncio
async def test_multipart_limit_closes_partial_uploads(monkeypatch):
    import starlette.formparsers as parsers

    import tl.web_api as module

    handles = []
    original = parsers.SpooledTemporaryFile

    def temporary_file(*args, **kwargs):
        handle = original(*args, **kwargs)
        handles.append(handle)
        return handle

    monkeypatch.setattr(parsers, "SpooledTemporaryFile", temporary_file)
    chunks = iter(
        [
            b'--boundary\r\nContent-Disposition: form-data; name="file"; filename="x.png"\r\nContent-Type: image/png\r\n\r\nx',
            b"x" * 201,
        ]
    )

    async def receive():
        return {"type": "http.request", "body": next(chunks), "more_body": True}

    raw = Request(
        {
            "type": "http",
            "method": "POST",
            "headers": [(b"content-type", b"multipart/form-data; boundary=boundary")],
        },
        receive,
    )
    monkeypatch.setattr(
        module, "request", SimpleNamespace(_request=raw, headers=raw.headers)
    )
    with pytest.raises(StudioServiceError) as error:
        with module._bounded_request(200):
            await raw.form()
    assert error.value.status_code == 413
    assert handles and all(handle.closed for handle in handles)
    assert raw._receive is receive


def test_json_depth_is_bounded():
    from tl.web_api import _valid_json_value

    nested = {}
    for _ in range(34):
        nested = {"nested": nested}
    assert not _valid_json_value(nested)


def test_routes_include_plugin_name_and_match_full_path(tmp_path, monkeypatch) -> None:
    api = _api(tmp_path, monkeypatch)
    context = _Context()

    entries = api.register(context)

    assert entries
    assert all(
        route.startswith("/astrbot_plugin_gemini_image_generation/webui/")
        for route, *_ in entries
    )
    assert _match(
        context.registered_web_apis,
        "astrbot_plugin_gemini_image_generation/webui/history/job-1",
        "GET",
    )
    assert _match(
        context.registered_web_apis,
        "astrbot_plugin_gemini_image_generation/webui/image_b64/image.jpg",
        "GET",
    )


def test_reload_replaces_routes_and_unregister_is_identity_safe(
    tmp_path, monkeypatch
) -> None:
    context = _Context()
    first = _api(tmp_path / "one", monkeypatch)
    first_entries = first.register(context)
    second = _api(tmp_path / "two", monkeypatch)
    second_entries = second.register(context)

    first.unregister(context, first_entries)
    assert len(context.registered_web_apis) == len(second_entries)
    second.unregister(context, second_entries)
    assert context.registered_web_apis == []


@pytest.mark.asyncio
async def test_generate_rejects_invalid_json_and_nan(tmp_path, monkeypatch) -> None:
    import tl.web_api as module

    api = _api(tmp_path, monkeypatch)
    module.request = SimpleNamespace(json=lambda default=None: _async_value(default))
    invalid = await api.generate()

    module.request = SimpleNamespace(
        json=lambda default=None: _async_value(
            {"prompt": "draw", "value": float("nan")}
        )
    )
    nan = await api.generate()

    assert invalid.status_code == 400
    assert json.loads(nan.body)["status"] == "error"


async def _async_value(value):
    return value


@pytest.mark.asyncio
async def test_service_errors_are_exposed_with_status(tmp_path, monkeypatch) -> None:
    api = _api(tmp_path, monkeypatch)

    async def reject(payload, requester=None):
        raise StudioServiceError("busy", status_code=429)

    api.service.generate = reject
    import tl.web_api as module

    module.request = SimpleNamespace(
        json=lambda default=None: _async_value({"prompt": "draw"}), username="admin"
    )
    response = await api.generate()

    assert response.status_code == 429
    assert json.loads(response.body)["status"] == "error"


@pytest.mark.asyncio
async def test_image_rejects_path_traversal(tmp_path, monkeypatch) -> None:
    api = _api(tmp_path, monkeypatch)

    response = await api.image("../secret")

    assert response.status_code == 400
    assert json.loads(response.body)["status"] == "error"


@pytest.mark.asyncio
async def test_image_b64_uses_standard_envelope_and_thumb_query(
    tmp_path, monkeypatch
) -> None:
    api = _api(tmp_path, monkeypatch)
    received = {}

    async def load(name, *, thumbnail=False):
        received.update(name=name, thumbnail=thumbnail)
        return {"mime": "image/jpeg", "b64": "aW1hZ2U="}

    api.service.gallery_image_base64 = load
    import tl.web_api as module

    module.request = SimpleNamespace(query={"thumb": "1"})
    response = await api.image_b64("image.jpg")

    assert response.status_code == 200
    assert json.loads(response.body) == {
        "status": "ok",
        "data": {"mime": "image/jpeg", "b64": "aW1hZ2U="},
    }
    assert received == {"name": "image.jpg", "thumbnail": True}


@pytest.mark.asyncio
async def test_image_b64_rejects_path_traversal(tmp_path, monkeypatch) -> None:
    api = _api(tmp_path, monkeypatch)

    response = await api.image_b64("../secret")

    assert response.status_code == 400
    assert json.loads(response.body)["status"] == "error"


@pytest.mark.asyncio
async def test_limits_and_sessions_require_auth(tmp_path, monkeypatch):
    import tl.web_api as module

    api = _api(tmp_path, monkeypatch)
    api.limits_service = SimpleNamespace(
        load_limits=AsyncMock(return_value={"revision": "v1"}),
        sessions=AsyncMock(return_value={"sessions": [], "total": 0}),
    )
    monkeypatch.setattr(
        module,
        "request",
        SimpleNamespace(username="", method="GET", query={}, headers={}),
    )
    assert (await api.limits()).status_code == 403
    assert (await api.sessions()).status_code == 403


@pytest.mark.asyncio
async def test_limits_post_preserves_conflict_and_body_limit(tmp_path, monkeypatch):
    import tl.web_api as module

    api = _api(tmp_path, monkeypatch)
    api.limits_service = SimpleNamespace(
        save_limits=AsyncMock(side_effect=StudioServiceError("stale", status_code=409))
    )
    monkeypatch.setattr(
        module,
        "request",
        SimpleNamespace(
            username="admin",
            method="POST",
            headers={},
            query={},
            json=AsyncMock(return_value={}),
        ),
    )
    assert (await api.limits()).status_code == 409
    monkeypatch.setattr(
        module.request, "headers", {"content-length": str(3 * 1024 * 1024)}
    )
    assert (await api.limits()).status_code == 413
    api.limits_service.save_limits.assert_awaited_once()


@pytest.mark.asyncio
async def test_session_query_is_bounded_and_closed_service_cannot_save(
    tmp_path, monkeypatch
):
    import tl.web_api as module

    api = _api(tmp_path, monkeypatch)
    api.limits_service = SimpleNamespace(
        sessions=AsyncMock(return_value={"sessions": [], "total": 0}),
        save_limits=AsyncMock(return_value={"revision": "v2"}),
    )
    monkeypatch.setattr(
        module,
        "request",
        SimpleNamespace(
            username="admin",
            method="GET",
            headers={},
            query={"page_size": "10000000"},
            json=AsyncMock(return_value={}),
        ),
    )
    assert (await api.sessions()).status_code == 400
    api.limits_service.sessions.assert_not_awaited()
    monkeypatch.setattr(module.request, "query", {"page": "2", "search": "abc"})
    assert (await api.sessions()).status_code == 200
    api.limits_service.sessions.assert_awaited_once_with(
        page=2, page_size=20, search="abc", message_type="all", platform=""
    )
    api._web_closed = True
    assert (await api.limits()).status_code == 503
    api.limits_service.save_limits.assert_not_awaited()
