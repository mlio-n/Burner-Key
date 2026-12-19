"""Tests for native Google Gemini upstream protocol and redacted error logging."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from config import Settings
from main import create_app
from pricing import detect_provider_from_key


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        admin_secret="gemini-test-admin",
        encryption_key=Fernet.generate_key().decode("utf-8"),
        db_path=tmp_path / "gemini.db",
        host="127.0.0.1",
        port=8000,
        cors_origins=("http://127.0.0.1:8000", "http://localhost:8000"),
        public_url="http://127.0.0.1:8000",
        enable_mock_vault=True,
        mock_upstream_url="http://127.0.0.1:8001",
        cookie_secure=False,
    )


def _auth_headers() -> dict[str, str]:
    return {"Authorization": "Bearer gemini-test-admin"}


def _create_gemini_key_and_burner(
    client: TestClient,
    *,
    api_key: str = "AQ.Ab8RN6SuperSecretGeminiKey123456",
    base_url: str | None = "https://generativelanguage.googleapis.com/v1beta/openai",
) -> tuple[int, str]:
    mk = client.post(
        "/admin/master-keys",
        headers=_auth_headers(),
        json={
            "name": "Gemini Free Tier",
            "provider": "auto",
            "base_url": base_url,
            "api_key": api_key,
        },
    )
    assert mk.status_code == 201
    mk_data = mk.json()
    assert mk_data["provider"] == "gemini"
    assert mk_data["protocol"] == "gemini"

    bk = client.post(
        "/admin/keys",
        headers=_auth_headers(),
        json={
            "master_key_id": mk_data["id"],
            "name": "Gemini Burner",
            "budget_limit_usd": 1.0,
            "ttl_minutes": 60,
            "allowed_models": ["*"],
        },
    )
    assert bk.status_code == 201
    return int(mk_data["id"]), str(bk.json()["api_key"])


def test_detect_aq_gemini_key_and_models_catalog(tmp_path: Path) -> None:
    assert detect_provider_from_key("AQ.Ab8RN6xyz") == "gemini"
    assert detect_provider_from_key("AIzaSyFakeKey") == "gemini"

    app = create_app(_make_settings(tmp_path))
    with TestClient(app) as client:
        all_models = client.get("/admin/models", headers=_auth_headers()).json()
        gemini_models = client.get(
            "/admin/models?provider=gemini", headers=_auth_headers()
        ).json()
    assert "gemini-flash-latest" in all_models
    assert "gemini-3.8-flash" in all_models
    assert "gemini-flash-latest" in gemini_models
    assert "gemini-2.5-flash" in gemini_models


def test_gemini_native_non_streaming_legacy_base_url(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    secret = "AQ.Ab8RN6SecretNonStream987"
    with TestClient(app) as client:
        _mk_id, raw_key = _create_gemini_key_and_burner(
            client,
            api_key=secret,
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        )

        mock_post = AsyncMock(
            return_value=httpx.Response(
                status_code=200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"thought": True, "text": "secret chain of thought"},
                                    {"text": "OK"},
                                ],
                                "role": "model",
                            },
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 12,
                        "candidatesTokenCount": 4,
                        "totalTokenCount": 16,
                    },
                    "modelVersion": "gemini-3.8-flash",
                },
            )
        )
        with patch.object(app.state.http_client, "post", mock_post):
            res = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {raw_key}"},
                json={
                    "model": "gemini-flash-latest",
                    "messages": [
                        {"role": "system", "content": "Be brief."},
                        {"role": "user", "content": "Ping"},
                    ],
                    "max_tokens": 64,
                    "temperature": 0.2,
                },
            )

        assert res.status_code == 200
        body = res.json()
        assert body["object"] == "chat.completion"
        assert body["model"] == "gemini-flash-latest"
        assert body["choices"][0]["message"]["content"] == "OK"
        assert "secret chain of thought" not in res.text
        assert body["choices"][0]["finish_reason"] == "stop"
        assert body["usage"] == {
            "prompt_tokens": 12,
            "completion_tokens": 4,
            "total_tokens": 16,
        }

        called_url = mock_post.await_args.args[0]
        called_headers = mock_post.await_args.kwargs["headers"]
        called_json = mock_post.await_args.kwargs["json"]
        assert (
            called_url
            == "https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-latest:generateContent"
        )
        assert called_headers["x-goog-api-key"] == secret
        assert "Authorization" not in called_headers
        assert called_json["systemInstruction"] == {"parts": [{"text": "Be brief."}]}
        assert called_json["contents"] == [{"role": "user", "parts": [{"text": "Ping"}]}]
        assert called_json["generationConfig"]["maxOutputTokens"] == 64

        logs = client.get("/admin/logs", headers=_auth_headers()).json()
        assert logs[0]["status_code"] == 200
        assert logs[0]["input_tokens"] == 12
        assert logs[0]["output_tokens"] == 4


class _FakeGeminiStreamResponse:
    def __init__(self, lines: list[str], status_code: int = 200) -> None:
        self.status_code = status_code
        self._lines = lines
        self.closed = False

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in self._lines:
            yield line

    async def aread(self) -> bytes:
        return "\n".join(self._lines).encode("utf-8")

    async def aclose(self) -> None:
        self.closed = True


def test_gemini_native_sse_streaming(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    secret = "AQ.Ab8RN6SecretStream555"
    with TestClient(app) as client:
        _mk_id, raw_key = _create_gemini_key_and_burner(
            client,
            api_key=secret,
            base_url=None,
        )

        chunk1 = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"thought": True, "text": "internal thinking step"},
                            {"text": "Hel"},
                        ],
                        "role": "model",
                    }
                }
            ],
        }
        chunk2 = {
            "candidates": [
                {
                    "content": {"parts": [{"text": "lo!"}], "role": "model"},
                    "finishReason": "STOP",
                }
            ],
            "usageMetadata": {"promptTokenCount": 8, "candidatesTokenCount": 3},
        }
        fake_res = _FakeGeminiStreamResponse(
            [
                f"data: {json.dumps(chunk1)}",
                "",
                f"data: {json.dumps(chunk2)}",
                "",
            ]
        )
        captured: dict[str, object] = {}

        def fake_build(method: str, url: str, headers: dict[str, str], json: dict):
            captured["method"] = method
            captured["url"] = url
            captured["headers"] = headers
            captured["json"] = json
            return httpx.Request(method, url, headers=headers)

        with (
            patch.object(app.state.http_client, "build_request", side_effect=fake_build),
            patch.object(app.state.http_client, "send", AsyncMock(return_value=fake_res)),
        ):
            res = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {raw_key}"},
                json={
                    "model": "gemini-flash-latest",
                    "stream": True,
                    "messages": [{"role": "user", "content": "Say hello"}],
                },
            )

        assert res.status_code == 200
        assert (
            captured["url"]
            == "https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-latest:streamGenerateContent?alt=sse"
        )
        assert captured["headers"]["x-goog-api-key"] == secret  # type: ignore[index]
        assert "data: [DONE]" in res.text
        events = [
            json.loads(line[5:].strip())
            for line in res.text.splitlines()
            if line.startswith("data:") and line[5:].strip() != "[DONE]"
        ]
        assert "".join(e["choices"][0]["delta"].get("content", "") for e in events) == "Hello!"
        assert "internal thinking step" not in res.text
        assert events[-1]["choices"][0]["finish_reason"] == "stop"

        logs = client.get("/admin/logs", headers=_auth_headers()).json()
        assert logs[0]["status_code"] == 200
        assert logs[0]["input_tokens"] == 8
        assert logs[0]["output_tokens"] == 3


def test_gemini_master_key_probe_and_redacted_upstream_error_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    app = create_app(_make_settings(tmp_path))
    secret = "AQ.Ab8RN6SuperSecretErrorKey999"
    with TestClient(app) as client:
        mk_id, raw_key = _create_gemini_key_and_burner(
            client,
            api_key=secret,
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        )

        # Master key test probe uses native /v1beta/models + x-goog-api-key
        mock_get = AsyncMock(return_value=httpx.Response(status_code=200, json={"models": []}))
        with patch.object(app.state.http_client, "get", mock_get):
            probe = client.post(f"/admin/master-keys/{mk_id}/test", headers=_auth_headers())
        assert probe.status_code == 200
        assert probe.json()["ok"] is True
        assert mock_get.await_args.args[0] == "https://generativelanguage.googleapis.com/v1beta/models"
        assert mock_get.await_args.kwargs["headers"]["x-goog-api-key"] == secret
        assert "Authorization" not in mock_get.await_args.kwargs["headers"]

        # Upstream 500 error logs sanitized diagnostics server-side while redacting secret
        err_body = f'{{"error":{{"message":"Bad token {secret}"}}}}'
        mock_post = AsyncMock(return_value=httpx.Response(status_code=500, text=err_body))
        with (
            caplog.at_level(logging.WARNING, logger="burner.proxy"),
            patch.object(app.state.http_client, "post", mock_post),
        ):
            res = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {raw_key}"},
                json={
                    "model": "gemini-flash-latest",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )

        assert res.status_code == 502
        assert res.json()["error"]["code"] == "upstream_error"
        assert secret not in res.text

        joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "provider=gemini" in joined_logs
        assert "status=500" in joined_logs
        assert "https://generativelanguage.googleapis.com/v1beta/models/gemini-flash-latest:generateContent" in joined_logs
        assert "?key=" not in joined_logs
        assert "[REDACTED]" in joined_logs
        assert secret not in joined_logs
