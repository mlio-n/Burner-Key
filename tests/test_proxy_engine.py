"""Deterministic tests for real SSE passthrough, cancellation, auth guard, and redaction."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient

import mock_upstream
import proxy
from config import Settings
from keys import get_db
from main import create_app
from pricing import SUPPORTED_MODELS


def _make_settings(tmp_path: Path, *, enable_mock_vault: bool = True) -> Settings:
    return Settings(
        admin_secret="engine-test-admin-secret",
        encryption_key=Fernet.generate_key().decode("utf-8"),
        db_path=tmp_path / "engine_test.db",
        host="127.0.0.1",
        port=8000,
        cors_origins=("http://127.0.0.1:8000", "http://localhost:8000"),
        public_url="http://127.0.0.1:8000",
        enable_mock_vault=enable_mock_vault,
        mock_upstream_url="http://127.0.0.1:8001",
        cookie_secure=False,
    )


def _create_key(
    client: TestClient,
    settings: Settings,
    *,
    name: str = "sse-key",
    allowed_models: list[str] | None = None,
    master_key_id: int | None = None,
    ttl_minutes: int = 30,
) -> dict[str, Any]:
    res = client.post(
        "/admin/keys",
        headers={"Authorization": f"Bearer {settings.admin_secret}"},
        json={
            "name": name,
            "budget_limit_usd": 1.0,
            "ttl_minutes": ttl_minutes,
            "allowed_models": allowed_models or ["*"],
            "master_key_id": master_key_id,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


def _reservation_count() -> int:
    with get_db() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0])


def _key_row(key_id: int) -> dict[str, Any]:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM burner_keys WHERE id = ?", (key_id,)).fetchone()
    assert row is not None
    return dict(row)


def _latest_log() -> dict[str, Any]:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM request_logs ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None
    return dict(row)


def _sse_chunk(delta: dict[str, Any]) -> bytes:
    payload = {"id": "c1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta}]}
    return f"data: {json.dumps(payload)}\n\n".encode()


class _ControlledSSEStream(httpx.AsyncByteStream):
    """AsyncByteStream driven by explicit asyncio.Events (no fixed sleeps)."""

    def __init__(
        self,
        producer: Callable[[Callable[[bytes], Awaitable[None]]], Awaitable[None]],
    ) -> None:
        self._producer = producer
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.closed = False
        self._task: asyncio.Task[None] | None = None

    async def _run(self) -> None:
        async def _emit(chunk: bytes) -> None:
            if not self.closed:
                await self._queue.put(chunk)

        try:
            await self._producer(_emit)
        finally:
            await self._queue.put(None)

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self._task = asyncio.create_task(self._run())
        while True:
            item = await self._queue.get()
            if item is None:
                break
            yield item

    async def aclose(self) -> None:
        self.closed = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
        await self._queue.put(None)


def _mock_stream_client(stream: httpx.AsyncByteStream) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                stream=stream,
                headers={"content-type": "text/event-stream"},
            )
        )
    )


async def _run_asgi_request(
    app: FastAPI,
    upstream_client: httpx.AsyncClient,
    *,
    path: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    on_body_chunk: Callable[[str], None] | None = None,
    disconnect_event: asyncio.Event | None = None,
) -> tuple[int, dict[str, str], str]:
    """Execute one ASGI request with real incremental streaming and http.disconnect support."""
    body_bytes = json.dumps(payload).encode("utf-8")
    raw_headers = [
        (b"content-type", b"application/json"),
        *((k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()),
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }

    request_sent = False

    async def receive() -> dict[str, Any]:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        if disconnect_event is not None:
            await disconnect_event.wait()
        else:
            await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    status_code = 500
    resp_headers: dict[str, str] = {}
    body_parts: list[str] = []

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code, resp_headers
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            resp_headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in message.get("headers", [])
            }
        elif message["type"] == "http.response.body":
            text = message.get("body", b"").decode("utf-8", errors="replace")
            if text:
                body_parts.append(text)
                if on_body_chunk is not None:
                    on_body_chunk(text)

    try:
        async with app.router.lifespan_context(app):
            await app.state.http_client.aclose()
            app.state.http_client = upstream_client
            await asyncio.wait_for(app(scope, receive, send), timeout=5.0)
    finally:
        await upstream_client.aclose()

    return status_code, resp_headers, "".join(body_parts)


def test_real_sse_passthrough_headers_stream_options_and_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BURNER_MOCK_STREAM_DELAY_MS", "0")
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        created = _create_key(client, settings, allowed_models=["gpt-4o-mini"])
        raw_key, key_id = created["api_key"], int(created["id"])

    captured: list[dict[str, Any]] = []
    mock_transport = httpx.ASGITransport(app=mock_upstream.app)

    async def _record(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return await mock_transport.handle_async_request(request)

    status, headers, body = asyncio.run(
        _run_asgi_request(
            app,
            httpx.AsyncClient(transport=httpx.MockTransport(_record)),
            path="/v1/chat/completions",
            headers={"Authorization": f"Bearer {raw_key}"},
            payload={
                "model": "gpt-4o-mini",
                "stream": True,
                "stream_options": {"custom_opt": True},
                "messages": [{"role": "user", "content": "Hello SSE"}],
            },
        )
    )
    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    assert headers["cache-control"] == "no-cache"
    assert headers["x-accel-buffering"] == "no"
    assert captured[0]["stream"] is True
    assert captured[0]["stream_options"] == {"custom_opt": True, "include_usage": True}
    assert '"delta"' in body and '"usage"' in body and "data: [DONE]" in body
    assert _key_row(key_id)["request_count"] == 1
    assert _key_row(key_id)["spent_usd"] > 0
    assert _reservation_count() == 0


def test_sse_missing_usage_chunk_uses_fallback_cost(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        created = _create_key(client, settings, allowed_models=["gpt-4o-mini"])
        raw_key, key_id = created["api_key"], int(created["id"])

    async def _producer(emit: Callable[[bytes], Awaitable[None]]) -> None:
        await emit(_sse_chunk({"content": "hello world "}))
        await emit(_sse_chunk({"reasoning_content": "thinking"}))
        await emit(b"data: [DONE]\n\n")

    status, _, _ = asyncio.run(
        _run_asgi_request(
            app,
            _mock_stream_client(_ControlledSSEStream(_producer)),
            path="/v1/chat/completions",
            headers={"Authorization": f"Bearer {raw_key}"},
            payload={
                "model": "gpt-4o-mini",
                "stream": True,
                "messages": [{"role": "user", "content": "Say hello"}],
            },
        )
    )
    assert status == 200
    assert _key_row(key_id)["request_count"] == 1
    assert _key_row(key_id)["spent_usd"] > 0
    assert _reservation_count() == 0


@pytest.mark.parametrize(
    ("upstream_status", "expected_status", "expected_code"),
    [(401, 502, "upstream_auth_error"), (429, 429, "upstream_rate_limit"), (500, 502, "upstream_error")],
)
def test_sse_upstream_non_2xx_redacted_and_releases_reservation(
    tmp_path: Path, upstream_status: int, expected_status: int, expected_code: str
) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        created = _create_key(client, settings, allowed_models=["gpt-4o-mini"])
        raw_key, key_id = created["api_key"], int(created["id"])

    leaked = "sk-master-secret-no-leak"
    client_up = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                upstream_status,
                json={"error": {"message": f"bad {leaked} at http://127.0.0.1:8001/v1"}},
            )
        )
    )
    status, _, body = asyncio.run(
        _run_asgi_request(
            app,
            client_up,
            path="/v1/chat/completions",
            headers={"Authorization": f"Bearer {raw_key}"},
            payload={"model": "gpt-4o-mini", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
        )
    )
    assert status == expected_status
    assert json.loads(body)["error"]["code"] == expected_code
    assert leaked not in body and "127.0.0.1:8001" not in body
    assert _key_row(key_id)["request_count"] == 0
    assert _reservation_count() == 0
    log = _latest_log()
    assert log["burner_key_id"] == key_id
    assert log["model"] == "gpt-4o-mini"
    assert log["status_code"] == expected_status
    assert f"HTTP {upstream_status}" in (log["error_message"] or "")
    assert leaked not in (log["error_message"] or "")
    assert "127.0.0.1:8001" not in (log["error_message"] or "")


@pytest.mark.parametrize("exc_cls", [httpx.ConnectError, httpx.ReadTimeout])
@pytest.mark.parametrize("want_stream", [True, False])
def test_upstream_network_errors_return_502_redacted_and_release_reservation(
    tmp_path: Path, exc_cls: type[httpx.HTTPError], want_stream: bool
) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        raw_key = _create_key(client, settings, allowed_models=["gpt-4o-mini"])["api_key"]

    def _raise(req: httpx.Request) -> httpx.Response:
        raise exc_cls("connect failed to http://127.0.0.1:8001/internal", request=req)

    status, _, body = asyncio.run(
        _run_asgi_request(
            app,
            httpx.AsyncClient(transport=httpx.MockTransport(_raise)),
            path="/v1/chat/completions",
            headers={"Authorization": f"Bearer {raw_key}"},
            payload={"model": "gpt-4o-mini", "stream": want_stream, "messages": [{"role": "user", "content": "hi"}]},
        )
    )
    assert status == 502
    assert json.loads(body)["error"]["code"] == "upstream_unreachable"
    assert "127.0.0.1:8001" not in body and "/internal" not in body
    assert _reservation_count() == 0
    log = _latest_log()
    assert log["model"] == "gpt-4o-mini"
    assert log["status_code"] == 502
    assert log["error_message"]
    expected_phrase = "timed out" if exc_cls is httpx.ReadTimeout else "unreachable"
    assert expected_phrase in log["error_message"].lower()
    assert "127.0.0.1:8001" not in log["error_message"]
    assert "/internal" not in log["error_message"]


def test_sse_mid_stream_disconnect_records_fallback_spend_and_closes_upstream(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        created = _create_key(client, settings, allowed_models=["gpt-4o-mini"])
        raw_key, key_id = created["api_key"], int(created["id"])

    async def _run() -> None:
        disconnect_event = asyncio.Event()
        gate = asyncio.Event()

        async def _producer(emit: Callable[[bytes], Awaitable[None]]) -> None:
            await emit(_sse_chunk({"content": "partial output token"}))
            await gate.wait()

        stream = _ControlledSSEStream(_producer)
        try:
            status, _, _ = await _run_asgi_request(
                app,
                _mock_stream_client(stream),
                path="/v1/chat/completions",
                headers={"Authorization": f"Bearer {raw_key}"},
                payload={"model": "gpt-4o-mini", "stream": True, "messages": [{"role": "user", "content": "dc"}]},
                on_body_chunk=lambda text: disconnect_event.set() if "partial output" in text else None,
                disconnect_event=disconnect_event,
            )
            assert status == 200
            assert stream.closed is True
        finally:
            gate.set()

    asyncio.run(_run())
    assert _key_row(key_id)["request_count"] == 1
    assert _key_row(key_id)["spent_usd"] > 0
    assert _reservation_count() == 0


def test_sse_mid_stream_revoke_stops_stream_deterministically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        created = _create_key(client, settings, allowed_models=["gpt-4o-mini"])
        raw_key, key_id = created["api_key"], int(created["id"])

    mono_now = 1000.0
    monkeypatch.setattr(proxy.time, "monotonic", lambda: mono_now)

    async def _run() -> None:
        nonlocal mono_now
        second_gate = asyncio.Event()
        triggered = False

        async def _producer(emit: Callable[[bytes], Awaitable[None]]) -> None:
            await emit(_sse_chunk({"content": "chunk-one "}))
            await second_gate.wait()
            await emit(_sse_chunk({"content": "chunk-two "}))
            await emit(_sse_chunk({"content": "chunk-three"}))
            await emit(b"data: [DONE]\n\n")

        def _on_chunk(text: str) -> None:
            nonlocal mono_now, triggered
            if not triggered and "chunk-one" in text:
                triggered = True
                with get_db() as conn:
                    conn.execute("UPDATE burner_keys SET is_revoked = 1 WHERE id = ?", (key_id,))
                mono_now += 2.0
                second_gate.set()

        stream = _ControlledSSEStream(_producer)
        status, _, body = await _run_asgi_request(
            app,
            _mock_stream_client(stream),
            path="/v1/chat/completions",
            headers={"Authorization": f"Bearer {raw_key}"},
            payload={"model": "gpt-4o-mini", "stream": True, "messages": [{"role": "user", "content": "rev"}]},
            on_body_chunk=_on_chunk,
        )
        assert status == 200
        assert stream.closed is True
        assert "chunk-one" in body and "chunk-two" not in body and "chunk-three" not in body

    asyncio.run(_run())
    assert _key_row(key_id)["request_count"] == 1
    assert _key_row(key_id)["spent_usd"] > 0
    assert _reservation_count() == 0


def test_sse_mid_stream_ttl_expiry_stops_stream_deterministically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        created = _create_key(client, settings, allowed_models=["gpt-4o-mini"], ttl_minutes=5)
        raw_key, key_id = created["api_key"], int(created["id"])

    expires_at = datetime.fromisoformat(_key_row(key_id)["expires_at"])
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)  # noqa: UP017
    clock = {"now": expires_at - timedelta(seconds=10)}

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return clock["now"]

    monkeypatch.setattr(proxy, "datetime", _FakeDatetime)

    async def _run() -> None:
        second_gate = asyncio.Event()
        triggered = False

        async def _producer(emit: Callable[[bytes], Awaitable[None]]) -> None:
            await emit(_sse_chunk({"content": "before-expiry "}))
            await second_gate.wait()
            await emit(_sse_chunk({"content": "after-expiry"}))
            await emit(b"data: [DONE]\n\n")

        def _on_chunk(text: str) -> None:
            nonlocal triggered
            if not triggered and "before-expiry" in text:
                triggered = True
                clock["now"] = expires_at + timedelta(seconds=1)
                second_gate.set()

        stream = _ControlledSSEStream(_producer)
        status, _, body = await _run_asgi_request(
            app,
            _mock_stream_client(stream),
            path="/v1/chat/completions",
            headers={"Authorization": f"Bearer {raw_key}"},
            payload={"model": "gpt-4o-mini", "stream": True, "messages": [{"role": "user", "content": "ttl"}]},
            on_body_chunk=_on_chunk,
        )
        assert status == 200
        assert stream.closed is True
        assert "before-expiry" in body and "after-expiry" not in body

    asyncio.run(_run())
    assert _key_row(key_id)["request_count"] == 1
    assert _key_row(key_id)["spent_usd"] > 0
    assert _reservation_count() == 0


def test_v1_models_auth_guard(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        assert client.get("/v1/models").status_code == 401
        assert client.get("/v1/models", headers={"Authorization": "Bearer brk_bad"}).status_code == 401

        scoped = _create_key(client, settings, name="scoped", allowed_models=["gpt-4o-mini"])
        wildcard = _create_key(client, settings, name="wildcard", allowed_models=["*"])
        revoked = _create_key(client, settings, name="revoked", allowed_models=["*"])
        expired = _create_key(client, settings, name="expired", allowed_models=["*"])

        client.post(
            f"/admin/keys/{revoked['id']}/revoke",
            headers={"Authorization": f"Bearer {settings.admin_secret}"},
        )
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()  # noqa: UP017
        with get_db() as conn:
            conn.execute("UPDATE burner_keys SET expires_at = ? WHERE id = ?", (past, int(expired["id"])))

        assert client.get("/v1/models", headers={"Authorization": f"Bearer {revoked['api_key']}"}).status_code == 401
        assert client.get("/v1/models", headers={"Authorization": f"Bearer {expired['api_key']}"}).status_code == 401

        s_res = client.get("/v1/models", headers={"Authorization": f"Bearer {scoped['api_key']}"})
        assert s_res.status_code == 200
        assert [m["id"] for m in s_res.json()["data"]] == ["gpt-4o-mini"]

        w_res = client.get("/v1/models", headers={"Authorization": f"Bearer {wildcard['api_key']}"})
        assert w_res.status_code == 200
        assert [m["id"] for m in w_res.json()["data"]] == SUPPORTED_MODELS


def test_anthropic_cache_tokens_and_stream_rejection(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)
    auth_headers = {"Authorization": f"Bearer {settings.admin_secret}"}

    with TestClient(app) as client:
        mk = client.post(
            "/admin/master-keys",
            headers=auth_headers,
            json={"name": "Anthropic Vault", "provider": "anthropic", "api_key": "sk-ant-test-key"},
        )
        assert mk.status_code == 201
        raw_key = _create_key(
            client,
            settings,
            name="anth-key",
            allowed_models=["claude-haiku-5-5"],
            master_key_id=int(mk.json()["id"]),
        )["api_key"]

    def _anth_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "msg_123",
                "type": "message",
                "role": "assistant",
                "model": "claude-haiku-5-5",
                "content": [{"type": "text", "text": "cached ok"}],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 100,
                    "cache_creation_input_tokens": 80,
                    "cache_read_input_tokens": 50,
                    "output_tokens": 40,
                },
            },
        )

    rej_status, _, rej_body = asyncio.run(
        _run_asgi_request(
            app,
            httpx.AsyncClient(transport=httpx.MockTransport(_anth_handler)),
            path="/v1/messages",
            headers={"x-api-key": raw_key},
            payload={"model": "claude-haiku-5-5", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
        )
    )
    assert rej_status == 400
    assert json.loads(rej_body)["error"]["code"] == "unsupported_stream"
    assert _reservation_count() == 0

    ok_status, _, ok_body = asyncio.run(
        _run_asgi_request(
            app,
            httpx.AsyncClient(transport=httpx.MockTransport(_anth_handler)),
            path="/v1/messages",
            headers={"x-api-key": raw_key},
            payload={"model": "claude-haiku-5-5", "messages": [{"role": "user", "content": "hi"}]},
        )
    )
    assert ok_status == 200
    assert json.loads(ok_body)["content"][0]["text"] == "cached ok"
    log = _latest_log()
    assert log["input_tokens"] == 250  # 100 + ceil(80 * 1.25) + 50
    assert log["output_tokens"] == 40
    assert log["cost_usd"] > 0
    assert _reservation_count() == 0


@pytest.mark.parametrize(
    ("upstream_status", "expected_status", "expected_code"),
    [
        (400, 400, "bad_request"),
        (401, 502, "upstream_auth_error"),
        (429, 429, "upstream_rate_limit"),
        (500, 502, "upstream_error"),
    ],
)
def test_non_streaming_upstream_errors_are_logged_and_redacted(
    tmp_path: Path, upstream_status: int, expected_status: int, expected_code: str
) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        created = _create_key(client, settings, name="err-log-key", allowed_models=["gpt-4o-mini"])
        raw_key, key_id = created["api_key"], int(created["id"])

    leaked = "sk-do-not-log-this-secret"
    client_up = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                upstream_status,
                json={"error": {"message": f"failed {leaked} http://10.0.0.5:9000/v1"}},
            )
        )
    )
    status, _, body = asyncio.run(
        _run_asgi_request(
            app,
            client_up,
            path="/v1/chat/completions",
            headers={"Authorization": f"Bearer {raw_key}"},
            payload={
                "model": "gpt-4o-mini",
                "stream": False,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    )
    assert status == expected_status
    assert json.loads(body)["error"]["code"] == expected_code
    assert leaked not in body and "10.0.0.5" not in body
    assert _reservation_count() == 0
    assert _key_row(key_id)["request_count"] == 0

    log = _latest_log()
    assert log["burner_key_id"] == key_id
    assert log["burner_key_name"] == "err-log-key"
    assert log["model"] == "gpt-4o-mini"
    assert log["status_code"] == expected_status
    assert f"HTTP {upstream_status}" in (log["error_message"] or "")
    assert leaked not in (log["error_message"] or "")
    assert "10.0.0.5" not in (log["error_message"] or "")


def test_budget_exceeded_returns_402_and_logs_it(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        res = client.post(
            "/admin/keys",
            headers={"Authorization": f"Bearer {settings.admin_secret}"},
            json={
                "name": "tiny-budget",
                "budget_limit_usd": 0.001,
                "ttl_minutes": 15,
                "allowed_models": ["gpt-4o-mini"],
            },
        )
        assert res.status_code == 201
        created = res.json()
        raw_key, key_id = created["api_key"], int(created["id"])

        with get_db() as conn:
            conn.execute(
                "UPDATE burner_keys SET spent_usd = 0.001 WHERE id = ?",
                (key_id,),
            )

        over = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {raw_key}"},
            json={
                "model": "gpt-4o-mini",
                "messages": [{"role": "user", "content": "over budget"}],
            },
        )
        assert over.status_code == 402
        assert over.json()["error"]["code"] == "budget_exceeded"
        assert _reservation_count() == 0

        log = _latest_log()
        assert log["burner_key_id"] == key_id
        assert log["status_code"] == 402
        assert "budget" in (log["error_message"] or "").lower()


def test_inflight_reservation_overflow_returns_402(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        res = client.post(
            "/admin/keys",
            headers={"Authorization": f"Bearer {settings.admin_secret}"},
            json={
                "name": "inflight-budget",
                "budget_limit_usd": 0.01,
                "ttl_minutes": 15,
                "allowed_models": ["gpt-4o-mini"],
            },
        )
        assert res.status_code == 201
        created = res.json()
        raw_key, key_id = created["api_key"], int(created["id"])

        with get_db() as conn:
            conn.execute(
                "INSERT INTO reservations (burner_key_id, amount_usd, created_at) VALUES (?, ?, ?)",
                (key_id, 0.0099, 9999999999.0),
            )

        over = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {raw_key}"},
            json={
                "model": "gpt-4o-mini",
                "messages": [{"role": "user", "content": "concurrent"}],
            },
        )
        assert over.status_code == 402
        assert over.json()["error"]["code"] == "budget_exceeded"
        assert _latest_log()["status_code"] == 402


def test_sse_mid_stream_error_before_content_logs_502_and_releases_reservation(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        created = _create_key(client, settings, name="stream-fail", allowed_models=["gpt-4o-mini"])
        raw_key, key_id = created["api_key"], int(created["id"])

    class _FailingStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            raise httpx.ReadTimeout("stream stalled at http://internal.local:9999")
            yield b""  # pragma: no cover

        async def aclose(self) -> None:
            return None

    status, _, _ = asyncio.run(
        _run_asgi_request(
            app,
            _mock_stream_client(_FailingStream()),
            path="/v1/chat/completions",
            headers={"Authorization": f"Bearer {raw_key}"},
            payload={
                "model": "gpt-4o-mini",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
    )
    assert status == 200
    assert _key_row(key_id)["request_count"] == 0
    assert _reservation_count() == 0
    log = _latest_log()
    assert log["burner_key_id"] == key_id
    assert log["status_code"] == 502
    assert "timed out" in (log["error_message"] or "").lower()
    assert "internal.local" not in (log["error_message"] or "")


@pytest.mark.parametrize("reported_cost", [0.004321, 0.0])
def test_openrouter_usage_cost_overrides_token_estimate_non_streaming(
    tmp_path: Path, reported_cost: float
) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        created = _create_key(client, settings, name="or-cost", allowed_models=["gpt-4o-mini"])
        raw_key, key_id = created["api_key"], int(created["id"])

    client_up = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                json={
                    "id": "chatcmpl-or-1",
                    "object": "chat.completion",
                    "model": "gpt-4o-mini",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "hi"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 50000,
                        "completion_tokens": 20000,
                        "total_tokens": 70000,
                        "cost": reported_cost,
                    },
                },
            )
        )
    )
    status, _, _ = asyncio.run(
        _run_asgi_request(
            app,
            client_up,
            path="/v1/chat/completions",
            headers={"Authorization": f"Bearer {raw_key}"},
            payload={
                "model": "gpt-4o-mini",
                "stream": False,
                "messages": [{"role": "user", "content": "cost test"}],
            },
        )
    )
    assert status == 200
    assert _key_row(key_id)["spent_usd"] == pytest.approx(reported_cost, abs=1e-6)
    assert _latest_log()["cost_usd"] == pytest.approx(reported_cost, abs=1e-6)
    assert _reservation_count() == 0


def test_openrouter_usage_cost_overrides_token_estimate_sse(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        created = _create_key(client, settings, name="or-sse-cost", allowed_models=["gpt-4o-mini"])
        raw_key, key_id = created["api_key"], int(created["id"])

    async def _producer(emit: Callable[[bytes], Awaitable[None]]) -> None:
        await emit(_sse_chunk({"content": "streamed answer"}))
        usage_payload = {
            "id": "c1",
            "object": "chat.completion.chunk",
            "choices": [],
            "usage": {"prompt_tokens": 10000, "completion_tokens": 5000, "cost": 0.0025},
        }
        await emit(f"data: {json.dumps(usage_payload)}\n\n".encode())
        await emit(b"data: [DONE]\n\n")

    status, _, _ = asyncio.run(
        _run_asgi_request(
            app,
            _mock_stream_client(_ControlledSSEStream(_producer)),
            path="/v1/chat/completions",
            headers={"Authorization": f"Bearer {raw_key}"},
            payload={
                "model": "gpt-4o-mini",
                "stream": True,
                "messages": [{"role": "user", "content": "sse cost"}],
            },
        )
    )
    assert status == 200
    assert _key_row(key_id)["spent_usd"] == pytest.approx(0.0025, abs=1e-6)
    assert _latest_log()["cost_usd"] == pytest.approx(0.0025, abs=1e-6)
    assert _reservation_count() == 0


def test_images_generations_passthrough_pricing_and_guards(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        created = _create_key(
            client,
            settings,
            name="img-key",
            allowed_models=["dall-e-3", "gpt-image-1"],
        )
        raw_key, key_id = created["api_key"], int(created["id"])

        tiny = client.post(
            "/admin/keys",
            headers={"Authorization": f"Bearer {settings.admin_secret}"},
            json={
                "name": "img-tiny",
                "budget_limit_usd": 0.01,
                "ttl_minutes": 15,
                "allowed_models": ["dall-e-3"],
            },
        ).json()
        with get_db() as conn:
            conn.execute("UPDATE burner_keys SET spent_usd = 0.01 WHERE id = ?", (int(tiny["id"]),))

    mock_transport = httpx.ASGITransport(app=mock_upstream.app)
    status, _, body = asyncio.run(
        _run_asgi_request(
            app,
            httpx.AsyncClient(transport=mock_transport),
            path="/v1/images/generations",
            headers={"Authorization": f"Bearer {raw_key}"},
            payload={"model": "dall-e-3", "prompt": "a neon key", "n": 2},
        )
    )
    assert status == 200
    assert len(json.loads(body)["data"]) == 2
    assert _key_row(key_id)["spent_usd"] == pytest.approx(0.08, abs=1e-6)  # 2 * $0.04
    assert _reservation_count() == 0

    # Explicit usage.cost overrides default per-image pricing
    override_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(
                200,
                json={
                    "created": 1700000000,
                    "data": [{"url": "https://example.com/1.png"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 20, "cost": 0.0175},
                },
            )
        )
    )
    status2, _, _ = asyncio.run(
        _run_asgi_request(
            app,
            override_client,
            path="/v1/images/generations",
            headers={"Authorization": f"Bearer {raw_key}"},
            payload={"model": "gpt-image-1", "prompt": "logo"},
        )
    )
    assert status2 == 200
    assert _key_row(key_id)["spent_usd"] == pytest.approx(0.0975, abs=1e-6)

    # Disallowed model -> 403
    denied_status, _, denied_body = asyncio.run(
        _run_asgi_request(
            app,
            httpx.AsyncClient(transport=mock_transport),
            path="/v1/images/generations",
            headers={"Authorization": f"Bearer {raw_key}"},
            payload={"model": "flux-schnell", "prompt": "denied"},
        )
    )
    assert denied_status == 403
    assert json.loads(denied_body)["error"]["code"] == "permission_error"

    # Budget exceeded -> 402
    over_status, _, over_body = asyncio.run(
        _run_asgi_request(
            app,
            httpx.AsyncClient(transport=mock_transport),
            path="/v1/images/generations",
            headers={"Authorization": f"Bearer {tiny['api_key']}"},
            payload={"model": "dall-e-3", "prompt": "too broke"},
        )
    )
    assert over_status == 402
    assert json.loads(over_body)["error"]["code"] == "budget_exceeded"

    # Upstream error logged -> 502
    fail_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(500, json={"error": {"message": "boom sk-secret"}})
        )
    )
    err_status, _, err_body = asyncio.run(
        _run_asgi_request(
            app,
            fail_client,
            path="/v1/images/generations",
            headers={"Authorization": f"Bearer {raw_key}"},
            payload={"model": "dall-e-3", "prompt": "fail"},
        )
    )
    assert err_status == 502
    assert "sk-secret" not in err_body
    log = _latest_log()
    assert log["status_code"] == 502
    assert "sk-secret" not in (log["error_message"] or "")
    assert _reservation_count() == 0


def test_max_requests_limit_returns_402_and_updates_status(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)
    auth_headers = {"Authorization": f"Bearer {settings.admin_secret}"}

    with TestClient(app) as client:
        created = client.post(
            "/admin/keys",
            headers=auth_headers,
            json={
                "name": "two-req-key",
                "budget_limit_usd": 5.0,
                "ttl_minutes": 15,
                "max_requests": 2,
                "allowed_models": ["gpt-4o-mini"],
            },
        ).json()
        raw_key, key_id = created["api_key"], int(created["id"])
        assert created["max_requests"] == 2

    mock_transport = httpx.ASGITransport(app=mock_upstream.app)
    for _ in range(2):
        ok_status, _, _ = asyncio.run(
            _run_asgi_request(
                app,
                httpx.AsyncClient(transport=mock_transport),
                path="/v1/chat/completions",
                headers={"Authorization": f"Bearer {raw_key}"},
                payload={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "ok"}]},
            )
        )
        assert ok_status == 200

    blocked_status, _, blocked_body = asyncio.run(
        _run_asgi_request(
            app,
            httpx.AsyncClient(transport=mock_transport),
            path="/v1/chat/completions",
            headers={"Authorization": f"Bearer {raw_key}"},
            payload={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "3rd"}]},
        )
    )
    assert blocked_status == 402
    assert json.loads(blocked_body)["error"]["code"] == "request_limit_exceeded"
    assert _latest_log()["status_code"] == 402

    with TestClient(app) as client:
        keys = client.get("/admin/keys", headers=auth_headers).json()
        match = next(k for k in keys if k["id"] == key_id)
        assert match["status"] == "request_limit_exceeded"
        assert match["request_count"] == 2
        assert match["max_requests"] == 2

    # In-flight reservation counts toward max_requests
    with TestClient(app) as client:
        inflight = client.post(
            "/admin/keys",
            headers=auth_headers,
            json={
                "name": "inflight-req-key",
                "budget_limit_usd": 5.0,
                "ttl_minutes": 15,
                "max_requests": 1,
                "allowed_models": ["gpt-4o-mini"],
            },
        ).json()
        with get_db() as conn:
            conn.execute(
                "INSERT INTO reservations (burner_key_id, amount_usd, created_at) VALUES (?, ?, ?)",
                (int(inflight["id"]), 0.001, 9999999999.0),
            )
        res = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {inflight['api_key']}"},
            json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "race"}]},
        )
        assert res.status_code == 402
        assert res.json()["error"]["code"] == "request_limit_exceeded"


def test_burner_key_sha256_hashing_and_idempotent_migration(tmp_path: Path) -> None:
    from keys import hash_burner_key, init_db

    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        created = _create_key(client, settings, name="hashed-key", allowed_models=["gpt-4o-mini"])
        raw_key, key_id = created["api_key"], int(created["id"])
        expected_hash = hash_burner_key(raw_key)

        row = _key_row(key_id)
        assert row["api_key"] == expected_hash
        assert row["api_key"] != raw_key
        assert len(row["api_key"]) == 64

        # Raw key works on /v1/models; raw hash string MUST be rejected
        assert client.get("/v1/models", headers={"Authorization": f"Bearer {raw_key}"}).status_code == 200
        assert (
            client.get("/v1/models", headers={"Authorization": f"Bearer {expected_hash}"}).status_code
            == 401
        )

        # Insert legacy plaintext row and verify idempotent migration on repeated init_db()
        legacy_raw = "brk_live_legacy_plaintext_test_key_1234"
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()  # noqa: UP017
        with get_db() as conn:
            conn.execute(
                """
                INSERT INTO burner_keys (
                    master_key_id, name, api_key, key_preview, allowed_models,
                    budget_limit_usd, spent_usd, request_count, expires_at, is_revoked, created_at
                ) VALUES (1, 'legacy', ?, 'brk_live...1234', '["gpt-4o-mini"]', 1.0, 0.0, 0, ?, 0, ?)
                """,
                (legacy_raw, future, future),
            )
            legacy_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])

        init_db()
        migrated_hash = _key_row(legacy_id)["api_key"]
        assert migrated_hash == hash_burner_key(legacy_raw)

        # Second init_db() must NOT double-hash
        init_db()
        assert _key_row(legacy_id)["api_key"] == migrated_hash

        # Legacy key works via /v1/models after migration
        models_res = client.get("/v1/models", headers={"Authorization": f"Bearer {legacy_raw}"})
        assert models_res.status_code == 200
        assert [m["id"] for m in models_res.json()["data"]] == ["gpt-4o-mini"]

    # Legacy key works via /v1/chat/completions after migration
    chat_status, _, _ = asyncio.run(
        _run_asgi_request(
            app,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=mock_upstream.app)),
            path="/v1/chat/completions",
            headers={"Authorization": f"Bearer {legacy_raw}"},
            payload={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "legacy"}]},
        )
    )
    assert chat_status == 200
