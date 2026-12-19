"""Tests for Phase 3: project tagging, analytics, CSV export, webhook alerts, and licensing."""

from __future__ import annotations

import asyncio
import base64
import csv
import io
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from alerts import build_webhook_payload, send_webhook_alert
from config import Settings
from keys import get_db, init_db
from licensing import sign_license, verify_license
from main import create_app


def _make_settings(
    tmp_path: Path,
    *,
    alert_webhook_url: str = "",
    license_key: str = "",
    license_public_key: str = "",
) -> Settings:
    return Settings(
        admin_secret="phase3-admin-secret",
        encryption_key=Fernet.generate_key().decode("utf-8"),
        db_path=tmp_path / "phase3.db",
        host="127.0.0.1",
        port=8000,
        cors_origins=("http://127.0.0.1:8000", "http://localhost:8000"),
        public_url="http://127.0.0.1:8000",
        enable_mock_vault=True,
        mock_upstream_url="http://127.0.0.1:8001",
        cookie_secure=False,
        alert_webhook_url=alert_webhook_url,
        license_key=license_key,
        license_public_key=license_public_key,
    )


def _pub_b64(private_key: Ed25519PrivateKey) -> str:
    raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _mock_chat_response(cost: float) -> httpx.Response:
    return httpx.Response(
        status_code=200,
        json={
            "id": "chatcmpl-p3",
            "object": "chat.completion",
            "created": 1700000000,
            "model": "gpt-4o-mini",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "cost": cost},
        },
    )


def test_project_tagging_analytics_and_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    # Create legacy schema without project_tag, owner_email, alert_* columns.
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE master_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            provider TEXT NOT NULL,
            base_url TEXT NOT NULL,
            encrypted_api_key TEXT NOT NULL,
            key_preview TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE burner_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            master_key_id INTEGER NOT NULL DEFAULT 1,
            name TEXT NOT NULL,
            api_key TEXT UNIQUE NOT NULL,
            key_preview TEXT NOT NULL,
            allowed_models TEXT NOT NULL,
            budget_limit_usd REAL NOT NULL,
            spent_usd REAL NOT NULL DEFAULT 0.0,
            request_count INTEGER NOT NULL DEFAULT 0,
            expires_at TEXT NOT NULL,
            is_revoked INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        CREATE TABLE request_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            burner_key_id INTEGER,
            burner_key_name TEXT,
            model TEXT,
            status_code INTEGER NOT NULL,
            error_message TEXT,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            cost_usd REAL NOT NULL DEFAULT 0.0,
            created_at TEXT NOT NULL
        );
        CREATE TABLE reservations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            burner_key_id INTEGER NOT NULL,
            amount_usd REAL NOT NULL,
            created_at REAL NOT NULL
        );
        """
    )
    conn.close()

    settings = _make_settings(tmp_path)
    settings = Settings(
        admin_secret=settings.admin_secret,
        encryption_key=settings.encryption_key,
        db_path=db_path,
        enable_mock_vault=True,
        cors_origins=settings.cors_origins,
    )
    app = create_app(settings)
    headers = {"Authorization": f"Bearer {settings.admin_secret}"}

    with TestClient(app) as client:
        # Calling init_db() again must remain idempotent.
        init_db()

        k1 = client.post(
            "/admin/keys",
            headers=headers,
            json={
                "name": "studio-1",
                "project_tag": "banana-studio",
                "owner_email": "alice@example.com",
                "budget_limit_usd": 1.0,
                "ttl_minutes": 60,
                "allowed_models": ["gpt-4o-mini"],
            },
        ).json()
        k2 = client.post(
            "/admin/keys",
            headers=headers,
            json={
                "name": "studio-2",
                "project_tag": "banana-studio",
                "owner_email": "bob@example.com",
                "budget_limit_usd": 2.0,
                "ttl_minutes": 60,
                "allowed_models": ["gpt-4o-mini"],
            },
        ).json()
        k3 = client.post(
            "/admin/keys",
            headers=headers,
            json={
                "name": "misc-key",
                "budget_limit_usd": 0.5,
                "ttl_minutes": 60,
                "allowed_models": ["gpt-4o-mini"],
            },
        ).json()
        assert k1["project_tag"] == "banana-studio"
        assert k1["owner_email"] == "alice@example.com"
        assert k3["project_tag"] is None

        with patch(
            "proxy.httpx.AsyncClient.post",
            new=AsyncMock(return_value=_mock_chat_response(0.25)),
        ):
            r = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {k1['api_key']}"},
                json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert r.status_code == 200

        client.post(f"/admin/keys/{k2['id']}/revoke", headers=headers)

        logs = client.get("/admin/logs", headers=headers).json()
        assert logs[0]["project_tag"] == "banana-studio"
        assert logs[0]["owner_email"] == "alice@example.com"

        projects = client.get("/admin/analytics/projects", headers=headers).json()
        by_tag = {p["project_tag"]: p for p in projects}
        assert by_tag["banana-studio"]["total_spent_usd"] == pytest.approx(0.25, abs=1e-6)
        assert by_tag["banana-studio"]["total_budget_usd"] == pytest.approx(3.0, abs=1e-6)
        assert by_tag["banana-studio"]["request_count"] == 1
        assert by_tag["banana-studio"]["key_count"] == 2
        assert by_tag["banana-studio"]["active_keys"] == 1
        assert by_tag["banana-studio"]["revoked_keys"] == 1
        assert by_tag["untagged"]["key_count"] == 1
        assert by_tag["untagged"]["active_keys"] == 1


def test_csv_export_filters_and_prevents_formula_injection(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    app = create_app(settings)
    headers = {"Authorization": f"Bearer {settings.admin_secret}"}

    with TestClient(app) as client:
        with get_db() as conn:
            now = datetime.now(timezone.utc).isoformat()  # noqa: UP017
            rows = [
                (None, "=SUM(1,2)", "client-x", "+evil@x.com", "gpt-4o-mini", 200, "-cmd", 10, 5, 0.01, now),
                (None, "normal", "other", "@user@x.com", "gpt-4o-mini", 402, "  =HYPERLINK('http://x')", 0, 0, 0.0, now),
                (None, "tab-key", "client-x", "\t=1", "gpt-4o-mini", 502, "\r\n=2", 0, 0, 0.0, now),
            ]
            conn.executemany(
                """
                INSERT INTO request_logs (
                    burner_key_id, burner_key_name, project_tag, owner_email,
                    model, status_code, error_message, input_tokens, output_tokens, cost_usd, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

        res_all = client.get("/admin/export/csv", headers=headers)
        assert res_all.status_code == 200
        assert res_all.headers["content-type"].startswith("text/csv")
        parsed = list(csv.DictReader(io.StringIO(res_all.text)))
        assert len(parsed) == 3
        names = {r["burner_key_name"] for r in parsed}
        assert "'=SUM(1,2)" in names
        assert "'@user@x.com" in {r["owner_email"] for r in parsed}
        assert "'+evil@x.com" in {r["owner_email"] for r in parsed}
        assert "'-cmd" in {r["error_message"] for r in parsed}
        assert "'  =HYPERLINK('http://x')" in {r["error_message"] for r in parsed}
        assert "'\t=1" in {r["owner_email"] for r in parsed}
        assert "'\r\n=2" in {r["error_message"] for r in parsed}

        res_filtered = client.get("/admin/export/csv?project_tag=client-x", headers=headers)
        parsed_filtered = list(csv.DictReader(io.StringIO(res_filtered.text)))
        assert len(parsed_filtered) == 2
        assert all(r["project_tag"] == "client-x" for r in parsed_filtered)


def test_budget_webhook_alerts_80_and_100_deduplicated_and_non_blocking(tmp_path: Path) -> None:
    webhook_url = "https://hooks.example.com/webhook/secret-token"
    settings = _make_settings(tmp_path, alert_webhook_url=webhook_url)
    app = create_app(settings)
    headers = {"Authorization": f"Bearer {settings.admin_secret}"}

    sent_payloads: list[dict[str, Any]] = []
    next_cost = {"value": 0.50}

    def _handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == webhook_url:
            sent_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(204)
        return _mock_chat_response(next_cost["value"])

    async def _scenario() -> None:
        async with app.router.lifespan_context(app):
            await app.state.http_client.aclose()
            app.state.http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                created = (
                    await client.post(
                        "/admin/keys",
                        headers=headers,
                        json={
                            "name": "alert-key",
                            "project_tag": "alerts-proj",
                            "owner_email": "ops@example.com",
                            "budget_limit_usd": 1.0,
                            "ttl_minutes": 30,
                            "allowed_models": ["gpt-4o-mini"],
                        },
                    )
                ).json()
                raw_key = created["api_key"]
                key_headers = {"Authorization": f"Bearer {raw_key}"}
                body = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}

                # 50% -> no alert
                next_cost["value"] = 0.50
                assert (await client.post("/v1/chat/completions", headers=key_headers, json=body)).status_code == 200
                await asyncio.sleep(0)
                if app.state.background_tasks:
                    await asyncio.gather(*list(app.state.background_tasks))
                assert sent_payloads == []

                # 85% -> triggers 80% alert once
                next_cost["value"] = 0.35
                assert (await client.post("/v1/chat/completions", headers=key_headers, json=body)).status_code == 200
                if app.state.background_tasks:
                    await asyncio.gather(*list(app.state.background_tasks))
                assert len(sent_payloads) == 1
                assert sent_payloads[0]["threshold_pct"] == 80
                assert "content" in sent_payloads[0] and "text" in sent_payloads[0]
                assert sent_payloads[0]["project_tag"] == "alerts-proj"
                assert sent_payloads[0]["owner_email"] == "ops@example.com"

                # 90% -> already sent 80%, no duplicate spam
                next_cost["value"] = 0.05
                assert (await client.post("/v1/chat/completions", headers=key_headers, json=body)).status_code == 200
                if app.state.background_tasks:
                    await asyncio.gather(*list(app.state.background_tasks))
                assert len(sent_payloads) == 1

                # 100% -> triggers 100% alert once
                next_cost["value"] = 0.10
                assert (await client.post("/v1/chat/completions", headers=key_headers, json=body)).status_code == 200
                if app.state.background_tasks:
                    await asyncio.gather(*list(app.state.background_tasks))
                assert len(sent_payloads) == 2
                assert sent_payloads[1]["threshold_pct"] == 100

    asyncio.run(_scenario())


def test_webhook_failure_never_breaks_proxy_or_raises(tmp_path: Path) -> None:
    webhook_url = "https://hooks.example.com/webhook/fail-token"
    payload = build_webhook_payload(
        {
            "burner_key_id": 1,
            "key_name": "k",
            "key_preview": "brk_live...1234",
            "threshold_pct": 80,
            "spent_usd": 0.8,
            "budget_limit_usd": 1.0,
            "usage_pct": 80.0,
        }
    )
    assert "content" in payload and "text" in payload

    def _fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    ok_timeout = asyncio.run(
        send_webhook_alert(
            webhook_url,
            {"threshold_pct": 80},
            client=httpx.AsyncClient(transport=httpx.MockTransport(_fail)),
        )
    )
    assert ok_timeout is False

    # End-to-end: webhook returns 500, proxy still succeeds with 200 OK
    settings = _make_settings(tmp_path, alert_webhook_url=webhook_url)
    app = create_app(settings)
    headers = {"Authorization": f"Bearer {settings.admin_secret}"}

    def _handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == webhook_url:
            return httpx.Response(500, text="webhook down")
        return _mock_chat_response(0.95)

    async def _run() -> None:
        async with app.router.lifespan_context(app):
            await app.state.http_client.aclose()
            app.state.http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                created = (
                    await client.post(
                        "/admin/keys",
                        headers=headers,
                        json={
                            "name": "resilient-key",
                            "budget_limit_usd": 1.0,
                            "ttl_minutes": 30,
                            "allowed_models": ["gpt-4o-mini"],
                        },
                    )
                ).json()
                res = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {created['api_key']}"},
                    json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
                )
                assert res.status_code == 200
                if app.state.background_tasks:
                    results = await asyncio.gather(*list(app.state.background_tasks))
                    assert results == [False]

    asyncio.run(_run())


def test_offline_ed25519_licensing_and_auth_me_plan(tmp_path: Path) -> None:
    priv = Ed25519PrivateKey.generate()
    pub_b64 = _pub_b64(priv)
    other_priv = Ed25519PrivateKey.generate()
    future = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()  # noqa: UP017
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()  # noqa: UP017

    # Default (empty) -> community
    empty = verify_license("", public_key_b64=pub_b64)
    assert empty.plan == "community" and empty.valid is True and empty.reason == "no_license"

    # Valid team license
    team_tok = sign_license({"plan": "team", "org": "Acme", "expires_at": future}, priv)
    team = verify_license(team_tok, public_key_b64=pub_b64)
    assert team.valid is True and team.plan == "team" and team.org == "Acme"
    assert team.has_feature("audit_log") is True
    assert team.has_feature("sso") is False

    # Valid enterprise license
    ent_tok = sign_license({"plan": "enterprise", "org": "MegaCorp", "expires_at": future}, priv)
    ent = verify_license(ent_tok, public_key_b64=pub_b64)
    assert ent.valid is True and ent.plan == "enterprise"
    assert ent.has_feature("rbac") and ent.has_feature("sso") and ent.has_feature("audit_log")

    # Wrong signer -> degrades to community
    bad_sig_tok = sign_license({"plan": "enterprise", "expires_at": future}, other_priv)
    bad = verify_license(bad_sig_tok, public_key_b64=pub_b64)
    assert bad.valid is False and bad.plan == "community" and bad.reason == "invalid_signature"

    # Tampered payload -> degrades to community
    prefix_body, sig = ent_tok.split(".")
    tampered_payload = base64.urlsafe_b64encode(
        json.dumps({"plan": "enterprise", "org": "Evil"}).encode("utf-8")
    ).decode("ascii").rstrip("=")
    tampered = verify_license(f"brk_lic_{tampered_payload}.{sig}", public_key_b64=pub_b64)
    assert tampered.valid is False and tampered.plan == "community"
    assert prefix_body.startswith("brk_lic_")

    # Expired -> degrades to community
    exp_tok = sign_license({"plan": "team", "expires_at": past}, priv)
    exp = verify_license(exp_tok, public_key_b64=pub_b64)
    assert exp.valid is False and exp.plan == "community" and exp.reason == "expired"

    # Malformed -> degrades to community
    assert verify_license("not-a-license", public_key_b64=pub_b64).reason == "invalid_format"

    # /admin/auth/me exposes active plan
    settings = _make_settings(tmp_path, license_key=ent_tok, license_public_key=pub_b64)
    app = create_app(settings)
    with TestClient(app) as client:
        me = client.get(
            "/admin/auth/me",
            headers={"Authorization": f"Bearer {settings.admin_secret}"},
        )
        assert me.status_code == 200
        assert me.json()["plan"] == "enterprise"
