"""Tests for Phase 4: key edit/top-up, master key connection test, and per-key RPM limits."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from config import Settings
from keys import get_db, init_db
from main import create_app


def _make_settings(
    tmp_path: Path,
    *,
    alert_webhook_url: str = "",
) -> Settings:
    return Settings(
        admin_secret="phase4-admin-secret",
        encryption_key=Fernet.generate_key().decode("utf-8"),
        db_path=tmp_path / "phase4.db",
        host="127.0.0.1",
        port=8000,
        cors_origins=("http://127.0.0.1:8000", "http://localhost:8000"),
        public_url="http://127.0.0.1:8000",
        enable_mock_vault=True,
        mock_upstream_url="http://127.0.0.1:8001",
        cookie_secure=False,
        alert_webhook_url=alert_webhook_url,
    )


def _auth_headers() -> dict[str, str]:
    return {"Authorization": "Bearer phase4-admin-secret"}


def _mock_chat_response(cost: float = 0.01) -> httpx.Response:
    return httpx.Response(
        status_code=200,
        json={
            "id": "chatcmpl-p4",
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


def _mock_image_response(cost: float = 0.02) -> httpx.Response:
    return httpx.Response(
        status_code=200,
        json={
            "created": 1700000000,
            "data": [{"url": "https://example.com/img.png"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cost": cost},
        },
    )


def test_patch_key_topup_validation_and_revoked(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    with TestClient(app) as client:
        # Unauthenticated PATCH rejected
        assert client.patch("/admin/keys/1", json={"label": "Nope"}).status_code == 401

        created = client.post(
            "/admin/keys",
            headers=_auth_headers(),
            json={
                "name": "Initial",
                "budget_limit_usd": 1.0,
                "ttl_minutes": 30,
                "max_requests": 10,
                "rpm_limit": 5,
                "project_tag": "alpha",
                "allowed_models": ["*"],
            },
        )
        assert created.status_code == 201
        key_data = created.json()
        key_id = key_data["id"]
        assert key_data["rpm_limit"] == 5

        # Update metadata, limits, and clear max_requests
        res = client.patch(
            f"/admin/keys/{key_id}",
            headers=_auth_headers(),
            json={
                "label": "Renamed",
                "project_tag": "beta",
                "add_budget": 0.5,
                "max_requests": None,
                "rpm_limit": 12,
            },
        )
        assert res.status_code == 200
        updated = res.json()
        assert updated["name"] == "Renamed"
        assert updated["project_tag"] == "beta"
        assert updated["budget_limit_usd"] == 1.5
        assert updated["max_requests"] is None
        assert updated["rpm_limit"] == 12

        # Mutual exclusivity checks
        assert (
            client.patch(
                f"/admin/keys/{key_id}",
                headers=_auth_headers(),
                json={"max_budget": 2.0, "add_budget": 0.5},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/admin/keys/{key_id}",
                headers=_auth_headers(),
                json={"expires_at": "2030-01-01T00:00:00+00:00", "extend_hours": 1},
            ).status_code
            == 400
        )

        # Invalid expires_at
        assert (
            client.patch(
                f"/admin/keys/{key_id}",
                headers=_auth_headers(),
                json={"expires_at": "not-a-date"},
            ).status_code
            == 400
        )

        # Simulate spent_usd = 0.8 and verify max_budget cannot go below spent
        with get_db() as conn:
            conn.execute("UPDATE burner_keys SET spent_usd = 0.8 WHERE id = ?", (key_id,))

        assert (
            client.patch(
                f"/admin/keys/{key_id}",
                headers=_auth_headers(),
                json={"max_budget": 0.5},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/admin/keys/{key_id}",
                headers=_auth_headers(),
                json={"max_budget": 0.8},
            ).status_code
            == 200
        )

        # Revoke and verify PATCH returns 409
        assert (
            client.post(f"/admin/keys/{key_id}/revoke", headers=_auth_headers()).status_code
            == 200
        )
        assert (
            client.patch(
                f"/admin/keys/{key_id}",
                headers=_auth_headers(),
                json={"add_budget": 5.0},
            ).status_code
            == 409
        )

        # Unknown key returns 404
        assert (
            client.patch(
                "/admin/keys/99999",
                headers=_auth_headers(),
                json={"label": "Ghost"},
            ).status_code
            == 404
        )


def test_patch_key_extend_revives_expired_and_resets_alerts(tmp_path: Path) -> None:
    webhook_url = "https://hooks.example.com/burner"
    app = create_app(_make_settings(tmp_path, alert_webhook_url=webhook_url))
    with TestClient(app) as client:
        created = client.post(
            "/admin/keys",
            headers=_auth_headers(),
            json={
                "name": "Alert Reset Key",
                "budget_limit_usd": 1.0,
                "ttl_minutes": 60,
                "allowed_models": ["*"],
            },
        )
        assert created.status_code == 201
        key_id = created.json()["id"]
        raw_key = created.json()["api_key"]

        # Force expired + alert flags set + spent 0.85
        past = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()  # noqa: UP017
        with get_db() as conn:
            conn.execute(
                """
                UPDATE burner_keys
                SET expires_at = ?, spent_usd = 0.85, alert_80_sent = 1, alert_100_sent = 0
                WHERE id = ?
                """,
                (past, key_id),
            )

        # Extend 2 hours from now and top up budget so usage is 0.85 / 2.0 = 42.5% (< 80%)
        res = client.patch(
            f"/admin/keys/{key_id}",
            headers=_auth_headers(),
            json={"extend_hours": 2, "add_budget": 1.0},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "active"
        assert body["budget_limit_usd"] == 2.0

        with get_db() as conn:
            row = conn.execute(
                "SELECT alert_80_sent, alert_100_sent FROM burner_keys WHERE id = ?",
                (key_id,),
            ).fetchone()
        assert int(row["alert_80_sent"]) == 0
        assert int(row["alert_100_sent"]) == 0

        # Spend 0.80 more -> 1.65 / 2.0 = 82.5% -> 80% webhook should trigger again!
        mock_send = AsyncMock(return_value=True)
        with (
            patch.object(
                app.state.http_client,
                "post",
                AsyncMock(return_value=_mock_chat_response(0.80)),
            ),
            patch("alerts.send_webhook_alert", mock_send),
        ):
            chat = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {raw_key}"},
                json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
            )
        assert chat.status_code == 200
        assert mock_send.await_count == 1
        sent_payload = mock_send.await_args.args[1]
        assert sent_payload["threshold_pct"] == 80

        # Verify partial top-up (stays between 80% and 100%) only clears alert_100_sent
        with get_db() as conn:
            conn.execute(
                "UPDATE burner_keys SET alert_80_sent = 1, alert_100_sent = 1 WHERE id = ?",
                (key_id,),
            )
        res2 = client.patch(
            f"/admin/keys/{key_id}",
            headers=_auth_headers(),
            json={"max_budget": 2.0},  # unchanged -> flags stay
        )
        assert res2.status_code == 200
        res3 = client.patch(
            f"/admin/keys/{key_id}",
            headers=_auth_headers(),
            json={"max_budget": 2.05},  # 1.65/2.05 = 80.49% -> alert_100 reset only
        )
        assert res3.status_code == 200
        with get_db() as conn:
            row2 = conn.execute(
                "SELECT alert_80_sent, alert_100_sent FROM burner_keys WHERE id = ?",
                (key_id,),
            ).fetchone()
        assert int(row2["alert_80_sent"]) == 1
        assert int(row2["alert_100_sent"]) == 0


def test_master_key_connection_test_endpoint(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    with TestClient(app) as client:
        assert client.post("/admin/master-keys/1/test").status_code == 401
        assert (
            client.post("/admin/master-keys/9999/test", headers=_auth_headers()).status_code
            == 404
        )

        # 1. Mock vault probe -> GET {mock_upstream_url}/health
        mock_get = AsyncMock(return_value=httpx.Response(status_code=200, json={"status": "ok"}))
        with patch.object(app.state.http_client, "get", mock_get):
            res_mock = client.post("/admin/master-keys/1/test", headers=_auth_headers())
        assert res_mock.status_code == 200
        data_mock = res_mock.json()
        assert data_mock["ok"] is True
        assert isinstance(data_mock["latency_ms"], int)
        assert data_mock["latency_ms"] >= 0
        assert mock_get.await_args.args[0].endswith("/health")

        # 2. Live OpenAI master key: 200 OK
        secret = "sk-super-secret-never-leak-123456"
        mk = client.post(
            "/admin/master-keys",
            headers=_auth_headers(),
            json={
                "name": "OpenAI Test",
                "provider": "openai",
                "base_url": "https://api.openai.com/v1",
                "api_key": secret,
            },
        )
        assert mk.status_code == 201
        mk_id = mk.json()["id"]

        ok_get = AsyncMock(return_value=httpx.Response(status_code=200, json={"data": []}))
        with patch.object(app.state.http_client, "get", ok_get):
            res_ok = client.post(f"/admin/master-keys/{mk_id}/test", headers=_auth_headers())
        assert res_ok.status_code == 200
        assert res_ok.json()["ok"] is True
        assert ok_get.await_args.args[0] == "https://api.openai.com/v1/models"
        assert secret not in res_ok.text

        # 3. Auth failure (401) never leaks key or upstream body
        fail_get = AsyncMock(
            return_value=httpx.Response(
                status_code=401,
                text=f"bad key {secret}",
            )
        )
        with patch.object(app.state.http_client, "get", fail_get):
            res_fail = client.post(f"/admin/master-keys/{mk_id}/test", headers=_auth_headers())
        assert res_fail.status_code == 200
        assert res_fail.json()["ok"] is False
        assert "401" in res_fail.json()["detail"]
        assert secret not in res_fail.text

        # 4. Unreachable host
        err_get = AsyncMock(side_effect=httpx.ConnectError("connection refused"))
        with patch.object(app.state.http_client, "get", err_get):
            res_err = client.post(f"/admin/master-keys/{mk_id}/test", headers=_auth_headers())
        assert res_err.status_code == 200
        assert res_err.json()["ok"] is False
        assert "unreachable" in res_err.json()["detail"].lower()


def test_rpm_limit_migration_sliding_window_and_images(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_rpm.db"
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
            expires_at TEXT NOT NULL,
            is_revoked INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()

    settings = _make_settings(tmp_path)
    settings = Settings(**{**settings.__dict__, "db_path": db_path})
    app = create_app(settings)
    with TestClient(app) as client:
        # Calling init_db again must be idempotent
        init_db()
        with get_db() as db:
            cols = {
                row["name"]
                for row in db.execute("PRAGMA table_info(burner_keys)").fetchall()
            }
        assert "rpm_limit" in cols

        created = client.post(
            "/admin/keys",
            headers=_auth_headers(),
            json={
                "name": "RPM Key",
                "budget_limit_usd": 5.0,
                "ttl_minutes": 60,
                "rpm_limit": 2,
                "allowed_models": ["*"],
            },
        )
        assert created.status_code == 201
        raw_key = created.json()["api_key"]
        assert created.json()["rpm_limit"] == 2

        fake_now = [1000.0]
        mock_post = AsyncMock(
            side_effect=[
                _mock_chat_response(0.01),
                _mock_image_response(0.02),
                _mock_chat_response(0.01),
            ]
        )
        with (
            patch("keys.time.monotonic", side_effect=lambda: fake_now[0]),
            patch.object(app.state.http_client, "post", mock_post),
        ):
            r1 = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {raw_key}"},
                json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "1"}]},
            )
            assert r1.status_code == 200

            fake_now[0] = 1010.0
            r2 = client.post(
                "/v1/images/generations",
                headers={"Authorization": f"Bearer {raw_key}"},
                json={"model": "dall-e-2", "prompt": "a flame key"},
            )
            assert r2.status_code == 200

            # 3rd request within 60s -> 429 + Retry-After, upstream NOT called
            fake_now[0] = 1020.0
            r3 = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {raw_key}"},
                json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "3"}]},
            )
            assert r3.status_code == 429
            assert r3.json()["error"]["code"] == "rate_limit_exceeded"
            retry_after = int(r3.headers["retry-after"])
            assert 1 <= retry_after <= 60
            assert mock_post.await_count == 2

            # Verify 429 logged in request_logs
            logs = client.get("/admin/logs", headers=_auth_headers()).json()
            assert any(log["status_code"] == 429 for log in logs)

            # Advance past the first request's 60s window -> allowed again
            fake_now[0] = 1061.0
            r4 = client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {raw_key}"},
                json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "4"}]},
            )
            assert r4.status_code == 200
            assert mock_post.await_count == 3


def test_duplicate_key_names_and_permanent_clear_logs(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    with TestClient(app) as client:
        # Unauthenticated DELETE /admin/logs rejected
        assert client.delete("/admin/logs").status_code == 401

        k1 = client.post(
            "/admin/keys",
            headers=_auth_headers(),
            json={
                "name": "Alpha Key",
                "budget_limit_usd": 1.0,
                "ttl_minutes": 60,
                "allowed_models": ["*"],
            },
        )
        assert k1.status_code == 201
        k1_id = k1.json()["id"]

        # Duplicate name (case-insensitive / trimmed) rejected on POST
        dup_post = client.post(
            "/admin/keys",
            headers=_auth_headers(),
            json={
                "name": "  alpha key  ",
                "budget_limit_usd": 1.0,
                "ttl_minutes": 60,
                "allowed_models": ["*"],
            },
        )
        assert dup_post.status_code == 409

        k2 = client.post(
            "/admin/keys",
            headers=_auth_headers(),
            json={
                "name": "Beta Key",
                "budget_limit_usd": 1.0,
                "ttl_minutes": 60,
                "allowed_models": ["*"],
            },
        )
        assert k2.status_code == 201
        k2_id = k2.json()["id"]

        # Keeping own name on PATCH is allowed
        same_patch = client.patch(
            f"/admin/keys/{k2_id}",
            headers=_auth_headers(),
            json={"label": "Beta Key"},
        )
        assert same_patch.status_code == 200

        # Renaming to another key's name is rejected with 409
        dup_patch = client.patch(
            f"/admin/keys/{k2_id}",
            headers=_auth_headers(),
            json={"label": "ALPHA KEY"},
        )
        assert dup_patch.status_code == 409

        # Revoking Alpha Key frees its name for reuse
        revoked = client.post(f"/admin/keys/{k1_id}/revoke", headers=_auth_headers())
        assert revoked.status_code == 200
        reused = client.post(
            "/admin/keys",
            headers=_auth_headers(),
            json={
                "name": "Alpha Key",
                "budget_limit_usd": 1.0,
                "ttl_minutes": 60,
                "allowed_models": ["*"],
            },
        )
        assert reused.status_code == 201

        # Seed spend/log row and verify DELETE /admin/logs clears logs without touching key balance
        with get_db() as conn:
            conn.execute(
                "UPDATE burner_keys SET spent_usd = 0.25, request_count = 3 WHERE id = ?",
                (k1_id,),
            )
            conn.execute(
                """
                INSERT INTO request_logs (burner_key_id, burner_key_name, model, status_code, created_at)
                VALUES (?, 'Alpha Key', 'gpt-4o-mini', 200, ?)
                """,
                (k1_id, datetime.now(timezone.utc).isoformat()),  # noqa: UP017
            )
        assert len(client.get("/admin/logs", headers=_auth_headers()).json()) == 1

        cleared = client.delete("/admin/logs", headers=_auth_headers())
        assert cleared.status_code == 200
        assert cleared.json()["deleted"] == 1
        assert client.get("/admin/logs", headers=_auth_headers()).json() == []

        keys = client.get("/admin/keys", headers=_auth_headers()).json()
        alpha = next(k for k in keys if k["id"] == k1_id)
        assert alpha["spent_usd"] == 0.25
        assert alpha["request_count"] == 3


def test_delete_single_and_bulk_inactive_keys(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    with TestClient(app) as client:
        assert client.delete("/admin/keys/1").status_code == 401
        assert client.delete("/admin/keys/inactive").status_code == 401

        active_res = client.post(
            "/admin/keys",
            headers=_auth_headers(),
            json={
                "name": "Active Key",
                "project_tag": "live-proj",
                "budget_limit_usd": 1.0,
                "ttl_minutes": 60,
                "allowed_models": ["*"],
            },
        )
        revoked_res = client.post(
            "/admin/keys",
            headers=_auth_headers(),
            json={
                "name": "Revoked Key",
                "project_tag": "gone-proj",
                "budget_limit_usd": 1.0,
                "ttl_minutes": 60,
                "allowed_models": ["*"],
            },
        )
        expired_res = client.post(
            "/admin/keys",
            headers=_auth_headers(),
            json={
                "name": "Expired Key",
                "project_tag": "old-proj",
                "budget_limit_usd": 1.0,
                "ttl_minutes": 60,
                "allowed_models": ["*"],
            },
        )
        assert active_res.status_code == 201
        assert revoked_res.status_code == 201
        assert expired_res.status_code == 201

        active_id = active_res.json()["id"]
        revoked_id = revoked_res.json()["id"]
        expired_id = expired_res.json()["id"]

        # Active key cannot be deleted
        assert client.delete(f"/admin/keys/{active_id}", headers=_auth_headers()).status_code == 409

        # Revoke one, expire the other, and attach request_logs + reservations
        assert client.post(f"/admin/keys/{revoked_id}/revoke", headers=_auth_headers()).status_code == 200
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()  # noqa: UP017
        now_iso = datetime.now(timezone.utc).isoformat()  # noqa: UP017
        with get_db() as conn:
            conn.execute("UPDATE burner_keys SET expires_at = ? WHERE id = ?", (past, expired_id))
            for kid in (revoked_id, expired_id):
                conn.execute(
                    """
                    INSERT INTO request_logs (burner_key_id, burner_key_name, model, status_code, created_at)
                    VALUES (?, 'test', 'gpt-4o-mini', 200, ?)
                    """,
                    (kid, now_iso),
                )
                conn.execute(
                    "INSERT INTO reservations (burner_key_id, amount_usd, created_at) VALUES (?, 0.01, 1.0)",
                    (kid,),
                )

        # Single delete removes revoked key, its logs, and empty project disappears from analytics
        del_one = client.delete(f"/admin/keys/{revoked_id}", headers=_auth_headers())
        assert del_one.status_code == 200
        assert del_one.json() == {"deleted": True, "id": revoked_id}
        projects = {
            p["project_tag"]
            for p in client.get("/admin/analytics/projects", headers=_auth_headers()).json()
        }
        assert "gone-proj" not in projects
        assert "old-proj" in projects
        assert "live-proj" in projects

        # Bulk delete removes expired key while keeping active key untouched
        del_bulk = client.delete("/admin/keys/inactive", headers=_auth_headers())
        assert del_bulk.status_code == 200
        assert del_bulk.json()["deleted"] == 1
        assert del_bulk.json()["ids"] == [expired_id]

        remaining_ids = [k["id"] for k in client.get("/admin/keys", headers=_auth_headers()).json()]
        assert remaining_ids == [active_id]
        assert client.get("/admin/logs", headers=_auth_headers()).json() == []
        assert client.delete(f"/admin/keys/{revoked_id}", headers=_auth_headers()).status_code == 404


