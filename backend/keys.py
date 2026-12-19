"""SQLite vault, Fernet encryption, contract functions, and /admin API routes (Owner: Selcuk)."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import secrets
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

from auth import require_admin
from config import get_settings
from pricing import (
    PROVIDER_PRESETS,
    SUPPORTED_MODELS,
    calculate_cost,
    detect_provider_from_key,
)

router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
)


def _get_db_path() -> Path:
    return get_settings().db_path


def _get_fernet() -> Fernet:
    return get_settings().fernet


def encrypt_secret(raw_value: str) -> str:
    """Encrypt a master API key using Fernet."""
    return _get_fernet().encrypt(raw_value.encode("utf-8")).decode("utf-8")


def decrypt_secret(token: str) -> str:
    """Decrypt a stored master API key."""
    try:
        return _get_fernet().decrypt(token.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise RuntimeError(
            "Master key could not be decrypted with current BURNER_ENCRYPTION_KEY."
        ) from exc


@contextmanager
def get_db() -> Iterator[sqlite3.Connection]:
    """Open a WAL-mode SQLite connection and handle commit/rollback cleanly."""
    db_path = _get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)  # noqa: UP017


def _parse_utc_iso(raw: str) -> datetime:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC datetime."""
    cleaned = raw.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)  # noqa: UP017
    return dt.astimezone(timezone.utc)  # noqa: UP017


class KeyRpmLimiter:
    """Thread-safe in-memory 60-second sliding window RPM limiter per burner key."""

    def __init__(self, window_seconds: float = 60.0) -> None:
        self._window_seconds = window_seconds
        self._lock = threading.Lock()
        self._hits: dict[tuple[str, int], deque[float]] = {}

    def check_and_record(self, db_key: str, key_id: int, rpm_limit: int) -> tuple[bool, int]:
        """Allow and record a request if under rpm_limit, else return (False, retry_after_sec)."""
        if rpm_limit <= 0:
            return False, max(1, math.ceil(self._window_seconds))
        now = time.monotonic()
        cutoff = now - self._window_seconds
        bucket_key = (db_key, key_id)
        with self._lock:
            dq = self._hits.get(bucket_key)
            if dq is None:
                dq = deque()
                self._hits[bucket_key] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= rpm_limit:
                retry_after = max(1, math.ceil(self._window_seconds - (now - dq[0])))
                return False, retry_after
            dq.append(now)
            return True, 0

    def reset(self, db_key: str | None = None) -> None:
        """Clear recorded RPM timestamps for one DB path or all DB paths."""
        with self._lock:
            if db_key is None:
                self._hits.clear()
            else:
                stale = [k for k in self._hits if k[0] == db_key]
                for k in stale:
                    del self._hits[k]


_RPM_LIMITER = KeyRpmLimiter(window_seconds=60.0)


def reset_rpm_limiter(db_path: Path | None = None) -> None:
    """Clear in-memory RPM buckets (used on init_db and tests)."""
    if db_path is None:
        _RPM_LIMITER.reset()
    else:
        _RPM_LIMITER.reset(str(db_path.resolve()))


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def hash_burner_key(raw_key: str) -> str:
    """Return lowercase SHA-256 hex digest of a raw burner API key."""
    return hashlib.sha256(raw_key.strip().encode("utf-8")).hexdigest()


def _is_sha256_hex(value: str) -> bool:
    return bool(_SHA256_HEX_RE.fullmatch(value or ""))


def lookup_burner_key(conn: sqlite3.Connection, raw_key: str) -> sqlite3.Row | None:
    """Look up a burner_keys row using SHA-256 hash of raw_key."""
    cleaned = (raw_key or "").strip()
    if not cleaned:
        return None
    return conn.execute(
        "SELECT * FROM burner_keys WHERE api_key = ?",
        (hash_burner_key(cleaned),),
    ).fetchone()


def lookup_allowed_models(raw_key: str) -> tuple[list[str] | None, str | None]:
    """Validate a burner key via SHA-256 hash and return its allowed models."""
    cleaned = (raw_key or "").strip()
    if not cleaned:
        return None, "Missing burner API key."
    with get_db() as conn:
        row = lookup_burner_key(conn, cleaned)
    if not row or bool(row["is_revoked"]):
        return None, "Invalid or revoked burner API key."
    expires_at = datetime.fromisoformat(str(row["expires_at"]))
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)  # noqa: UP017
    if _now_utc() >= expires_at:
        return None, "Burner key has expired."
    allowed = json.loads(row["allowed_models"])
    if "*" in allowed:
        return list(SUPPORTED_MODELS), None
    return list(dict.fromkeys(str(m) for m in allowed if str(m).strip())), None


def _mask_key(raw_key: str) -> str:
    cleaned = raw_key.strip()
    if len(cleaned) <= 12:
        return f"{cleaned[:4]}...{cleaned[-2:]}" if len(cleaned) > 6 else "***"
    return f"{cleaned[:8]}...{cleaned[-4:]}"


def init_db() -> None:
    """Create master_keys, burner_keys, and request_logs tables and seed default Mock vault."""
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS master_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                provider TEXT NOT NULL,
                base_url TEXT NOT NULL,
                encrypted_api_key TEXT NOT NULL,
                key_preview TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS burner_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                master_key_id INTEGER NOT NULL DEFAULT 1 REFERENCES master_keys(id) ON DELETE RESTRICT,
                name TEXT NOT NULL,
                api_key TEXT UNIQUE NOT NULL,
                key_preview TEXT NOT NULL,
                allowed_models TEXT NOT NULL,
                budget_limit_usd REAL NOT NULL,
                spent_usd REAL NOT NULL DEFAULT 0.0,
                request_count INTEGER NOT NULL DEFAULT 0,
                max_requests INTEGER DEFAULT NULL,
                rpm_limit INTEGER DEFAULT NULL,
                project_tag TEXT DEFAULT NULL,
                owner_email TEXT DEFAULT NULL,
                alert_80_sent INTEGER NOT NULL DEFAULT 0,
                alert_100_sent INTEGER NOT NULL DEFAULT 0,
                expires_at TEXT NOT NULL,
                is_revoked INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS request_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                burner_key_id INTEGER REFERENCES burner_keys(id) ON DELETE SET NULL,
                burner_key_name TEXT,
                project_tag TEXT DEFAULT NULL,
                owner_email TEXT DEFAULT NULL,
                model TEXT,
                status_code INTEGER NOT NULL,
                error_message TEXT,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL NOT NULL DEFAULT 0.0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS reservations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                burner_key_id INTEGER NOT NULL REFERENCES burner_keys(id) ON DELETE CASCADE,
                amount_usd REAL NOT NULL,
                created_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_reservations_key ON reservations(burner_key_id);
            CREATE INDEX IF NOT EXISTS idx_burner_keys_api_key ON burner_keys(api_key);
            CREATE INDEX IF NOT EXISTS idx_request_logs_id ON request_logs(id DESC);
            """
        )

        # Safe migration for existing databases created before master_keys existed
        cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(burner_keys)").fetchall()
        }
        if "master_key_id" not in cols:
            conn.execute(
                "ALTER TABLE burner_keys ADD COLUMN master_key_id INTEGER NOT NULL DEFAULT 1"
            )
        if "request_count" not in cols:
            conn.execute(
                "ALTER TABLE burner_keys ADD COLUMN request_count INTEGER NOT NULL DEFAULT 0"
            )
        if "max_requests" not in cols:
            conn.execute(
                "ALTER TABLE burner_keys ADD COLUMN max_requests INTEGER DEFAULT NULL"
            )
        if "rpm_limit" not in cols:
            conn.execute(
                "ALTER TABLE burner_keys ADD COLUMN rpm_limit INTEGER DEFAULT NULL"
            )
        if "project_tag" not in cols:
            conn.execute(
                "ALTER TABLE burner_keys ADD COLUMN project_tag TEXT DEFAULT NULL"
            )
        if "owner_email" not in cols:
            conn.execute(
                "ALTER TABLE burner_keys ADD COLUMN owner_email TEXT DEFAULT NULL"
            )
        if "alert_80_sent" not in cols:
            conn.execute(
                "ALTER TABLE burner_keys ADD COLUMN alert_80_sent INTEGER NOT NULL DEFAULT 0"
            )
        if "alert_100_sent" not in cols:
            conn.execute(
                "ALTER TABLE burner_keys ADD COLUMN alert_100_sent INTEGER NOT NULL DEFAULT 0"
            )

        log_cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(request_logs)").fetchall()
        }
        if "project_tag" not in log_cols:
            conn.execute(
                "ALTER TABLE request_logs ADD COLUMN project_tag TEXT DEFAULT NULL"
            )
        if "owner_email" not in log_cols:
            conn.execute(
                "ALTER TABLE request_logs ADD COLUMN owner_email TEXT DEFAULT NULL"
            )

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_burner_keys_project_tag ON burner_keys(project_tag)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_request_logs_project_tag ON request_logs(project_tag)"
        )

        # Idempotent migration: hash any legacy plaintext burner_keys.api_key values.
        legacy_rows = conn.execute("SELECT id, api_key FROM burner_keys").fetchall()
        for legacy in legacy_rows:
            stored = str(legacy["api_key"] or "")
            if stored and not _is_sha256_hex(stored):
                conn.execute(
                    "UPDATE burner_keys SET api_key = ? WHERE id = ?",
                    (hash_burner_key(stored), int(legacy["id"])),
                )

        settings = get_settings()
        reset_rpm_limiter(settings.db_path)
        existing_masters = conn.execute("SELECT COUNT(*) FROM master_keys").fetchone()[0]
        if existing_masters == 0 and settings.enable_mock_vault:
            default_upstream = settings.mock_upstream_url
            mock_secret = "sk-mock-burner-key"
            conn.execute(
                """
                INSERT INTO master_keys (
                    name, provider, base_url, encrypted_api_key, key_preview, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    "Mock / Test Kasası (Ücretsiz)",
                    "mock",
                    default_upstream,
                    encrypt_secret(mock_secret),
                    _mask_key(mock_secret),
                    _now_utc().isoformat(),
                ),
            )


def _row_get(row: sqlite3.Row, col: str, default: Any = None) -> Any:
    """Safely read an optional column from a sqlite3.Row."""
    try:
        return row[col]
    except IndexError:
        return default


def _normalize_optional_text(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    return cleaned or None


def _row_max_requests(row: sqlite3.Row) -> int | None:
    """Safely read optional max_requests column from a sqlite3.Row."""
    raw = _row_get(row, "max_requests")
    return int(raw) if raw is not None else None


def _row_rpm_limit(row: sqlite3.Row) -> int | None:
    """Safely read optional rpm_limit column from a sqlite3.Row."""
    raw = _row_get(row, "rpm_limit")
    return int(raw) if raw is not None else None


def _compute_status(row: sqlite3.Row, now: datetime | None = None) -> str:
    current = now or _now_utc()
    if bool(row["is_revoked"]):
        return "revoked"
    expires_at = datetime.fromisoformat(row["expires_at"])
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)  # noqa: UP017
    if current >= expires_at:
        return "expired"
    if float(row["spent_usd"]) >= float(row["budget_limit_usd"]):
        return "budget_exceeded"
    max_requests = _row_max_requests(row)
    if max_requests is not None and int(row["request_count"]) >= max_requests:
        return "request_limit_exceeded"
    return "active"


def _log_request(
    conn: sqlite3.Connection,
    burner_key_id: int | None,
    burner_key_name: str | None,
    model: str | None,
    status_code: int,
    error_message: str | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_usd: float = 0.0,
    project_tag: str | None = None,
    owner_email: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO request_logs (
            burner_key_id, burner_key_name, project_tag, owner_email, model, status_code,
            error_message, input_tokens, output_tokens, cost_usd, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            burner_key_id,
            burner_key_name,
            project_tag,
            owner_email,
            model,
            status_code,
            error_message,
            input_tokens,
            output_tokens,
            cost_usd,
            _now_utc().isoformat(),
        ),
    )


# ---------------------------------------------------------------------------
# Contract Functions (Muzaffer <-> Selcuk)
# ---------------------------------------------------------------------------


# In-flight budget reservations: stops parallel requests from overspending a budget.
RESERVATION_TTL_SECONDS = 120.0
DEFAULT_ESTIMATE_TOKENS = (500, 500)  # (input, output) used before a key has any history


def _estimate_request_cost(row: sqlite3.Row, model: str) -> float:
    """Estimate one request's cost: the key's average so far, or a default guess."""
    count = int(row["request_count"])
    if count > 0:
        return float(row["spent_usd"]) / count
    return calculate_cost(model, *DEFAULT_ESTIMATE_TOKENS)


def check_key_detailed(
    key: str, model: str
) -> tuple[int | None, int | None, str | None, int | None]:
    """Validate a burner key for a target model with optional Retry-After seconds.

    Returns:
        (key_id, None, None, None) if valid.
        (None, status_code, error_message, retry_after) if invalid (401/402/403/429).
    """
    cleaned_key = (key or "").strip()
    if not cleaned_key:
        with get_db() as conn:
            _log_request(conn, None, None, model, 401, "Missing API key.")
        return None, 401, "Missing burner API key.", None

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")  # lock: check + reserve must be one atomic step
        row = lookup_burner_key(conn, cleaned_key)

        if not row:
            _log_request(conn, None, None, model, 401, "Invalid burner API key.")
            return None, 401, "Invalid burner API key.", None

        if bool(row["is_revoked"]):
            msg = "Burner key has been revoked."
            _log_request(
                conn,
                row["id"],
                row["name"],
                model,
                401,
                msg,
                project_tag=_row_get(row, "project_tag"),
                owner_email=_row_get(row, "owner_email"),
            )
            return None, 401, msg, None

        expires_at = _parse_utc_iso(str(row["expires_at"]))
        if _now_utc() >= expires_at:
            msg = "Burner key has expired."
            _log_request(
                conn,
                row["id"],
                row["name"],
                model,
                401,
                msg,
                project_tag=_row_get(row, "project_tag"),
                owner_email=_row_get(row, "owner_email"),
            )
            return None, 401, msg, None

        allowed_models = json.loads(row["allowed_models"])
        if "*" not in allowed_models and model not in allowed_models:
            msg = f"Model '{model}' is not allowed for this burner key."
            _log_request(
                conn,
                row["id"],
                row["name"],
                model,
                403,
                msg,
                project_tag=_row_get(row, "project_tag"),
                owner_email=_row_get(row, "owner_email"),
            )
            return None, 403, msg, None

        spent = float(row["spent_usd"])
        budget = float(row["budget_limit_usd"])
        now_ts = time.time()
        conn.execute(
            "DELETE FROM reservations WHERE created_at < ?",
            (now_ts - RESERVATION_TTL_SECONDS,),
        )
        pending = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount_usd), 0.0) FROM reservations WHERE burner_key_id = ?",
            (row["id"],),
        ).fetchone()
        pending_count, pending_usd = int(pending[0]), float(pending[1])
        max_requests = _row_max_requests(row)
        if max_requests is not None and (int(row["request_count"]) + pending_count) >= max_requests:
            msg = "Burner key request limit exceeded."
            _log_request(
                conn,
                row["id"],
                row["name"],
                model,
                402,
                msg,
                project_tag=_row_get(row, "project_tag"),
                owner_email=_row_get(row, "owner_email"),
            )
            return None, 402, msg, None

        budget_cap = budget / 4.0  # a single reservation never holds more than 25% of the budget
        estimate = min(_estimate_request_cost(row, model), budget_cap)

        # Block when the budget is spent, or when requests already in flight
        # have reserved the rest of it.
        if spent >= budget or (pending_count > 0 and spent + pending_usd + estimate > budget):
            msg = "Burner key budget limit exceeded."
            _log_request(
                conn,
                row["id"],
                row["name"],
                model,
                402,
                msg,
                project_tag=_row_get(row, "project_tag"),
                owner_email=_row_get(row, "owner_email"),
            )
            return None, 402, msg, None

        rpm_limit = _row_rpm_limit(row)
        if rpm_limit is not None:
            db_key = str(_get_db_path().resolve())
            allowed, retry_after = _RPM_LIMITER.check_and_record(
                db_key, int(row["id"]), rpm_limit
            )
            if not allowed:
                msg = f"Burner key rate limit exceeded ({rpm_limit} RPM)."
                _log_request(
                    conn,
                    row["id"],
                    row["name"],
                    model,
                    429,
                    msg,
                    project_tag=_row_get(row, "project_tag"),
                    owner_email=_row_get(row, "owner_email"),
                )
                return None, 429, msg, retry_after

        conn.execute(
            "INSERT INTO reservations (burner_key_id, amount_usd, created_at) VALUES (?, ?, ?)",
            (row["id"], estimate, now_ts),
        )
        return int(row["id"]), None, None, None


def check_key(key: str, model: str) -> tuple[int | None, int | None, str | None]:
    """Validate a burner key for a target model.

    Returns:
        (key_id, None, None) if valid.
        (None, status_code, error_message) if invalid (401/402/403/429).
    """
    key_id, status_code, err_msg, _retry_after = check_key_detailed(key, model)
    return key_id, status_code, err_msg


def get_upstream_target(key_id: int) -> dict[str, str]:
    """Resolve and decrypt the upstream Master Key configuration for a Burner Key."""
    with get_db() as conn:
        row = conn.execute(
            """
            SELECT mk.provider, mk.base_url, mk.encrypted_api_key
            FROM burner_keys bk
            LEFT JOIN master_keys mk ON bk.master_key_id = mk.id
            WHERE bk.id = ?
            """,
            (key_id,),
        ).fetchone()

        if not row or not row["provider"]:
            row = conn.execute(
                "SELECT provider, base_url, encrypted_api_key FROM master_keys ORDER BY id ASC LIMIT 1"
            ).fetchone()

    settings = get_settings()
    if not row:
        return {
            "provider": "mock",
            "protocol": "mock",
            "base_url": settings.mock_upstream_url,
            "api_key": "sk-mock-burner-key",
        }

    provider = row["provider"]
    preset = PROVIDER_PRESETS.get(provider, PROVIDER_PRESETS["custom"])
    base_url = row["base_url"].strip().rstrip("/")
    if provider == "mock":
        base_url = settings.mock_upstream_url

    return {
        "provider": provider,
        "protocol": preset["protocol"],
        "base_url": base_url,
        "api_key": decrypt_secret(row["encrypted_api_key"]),
    }


def _release_oldest_reservation(conn: sqlite3.Connection, key_id: int) -> None:
    conn.execute(
        "DELETE FROM reservations WHERE id = "
        "(SELECT id FROM reservations WHERE burner_key_id = ? ORDER BY id LIMIT 1)",
        (key_id,),
    )


def release_reservation(key_id: int) -> None:
    """Free one pending reservation. Call it when an approved request fails upstream."""
    with get_db() as conn:
        _release_oldest_reservation(conn, key_id)


def release_reservation_with_error(
    key_id: int,
    model: str | None,
    status_code: int,
    error_message: str,
) -> None:
    """Release one pending reservation and record an upstream/proxy error in request_logs."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT name, project_tag, owner_email FROM burner_keys WHERE id = ?", (key_id,)
        ).fetchone()
        key_name = row["name"] if row else None
        project_tag = _row_get(row, "project_tag") if row else None
        owner_email = _row_get(row, "owner_email") if row else None
        _release_oldest_reservation(conn, key_id)
        _log_request(
            conn=conn,
            burner_key_id=key_id,
            burner_key_name=key_name,
            model=model,
            status_code=status_code,
            error_message=error_message[:500],
            project_tag=project_tag,
            owner_email=owner_email,
        )


def _compute_spend_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    explicit_cost_usd: float | None = None,
) -> float:
    if (
        explicit_cost_usd is not None
        and not isinstance(explicit_cost_usd, bool)
        and math.isfinite(explicit_cost_usd)
        and explicit_cost_usd >= 0
    ):
        return round(float(explicit_cost_usd), 6)
    return calculate_cost(model, input_tokens, output_tokens)


def record_spend_and_alerts(
    key_id: int,
    model: str,
    input_tokens: int,
    output_tokens: int,
    *,
    explicit_cost_usd: float | None = None,
) -> tuple[float, list[dict[str, Any]]]:
    """Record usage/spend atomically and return deduplicated 80%/100% webhook alerts."""
    cost_usd = _compute_spend_cost(model, input_tokens, output_tokens, explicit_cost_usd)
    alerts_enabled = bool(get_settings().alert_webhook_url)
    alerts: list[dict[str, Any]] = []

    with get_db() as conn:
        conn.execute(
            """
            UPDATE burner_keys
            SET spent_usd = ROUND(spent_usd + ?, 6),
                request_count = request_count + 1
            WHERE id = ?
            """,
            (cost_usd, key_id),
        )
        row = conn.execute(
            """
            SELECT id, name, key_preview, project_tag, owner_email,
                   spent_usd, budget_limit_usd, alert_80_sent, alert_100_sent
            FROM burner_keys
            WHERE id = ?
            """,
            (key_id,),
        ).fetchone()
        key_name = row["name"] if row else None
        project_tag = _row_get(row, "project_tag") if row else None
        owner_email = _row_get(row, "owner_email") if row else None
        _release_oldest_reservation(conn, key_id)
        _log_request(
            conn=conn,
            burner_key_id=key_id,
            burner_key_name=key_name,
            model=model,
            status_code=200,
            error_message=None,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
            project_tag=project_tag,
            owner_email=owner_email,
        )

        if alerts_enabled and row is not None:
            budget = float(row["budget_limit_usd"] or 0.0)
            spent = float(row["spent_usd"] or 0.0)
            if budget > 0:
                usage_pct = (spent / budget) * 100.0
                base_alert = {
                    "burner_key_id": int(row["id"]),
                    "key_name": row["name"],
                    "key_preview": row["key_preview"],
                    "project_tag": project_tag,
                    "owner_email": owner_email,
                    "spent_usd": spent,
                    "budget_limit_usd": budget,
                    "usage_pct": usage_pct,
                }
                if usage_pct >= 100.0:
                    cur = conn.execute(
                        """
                        UPDATE burner_keys
                        SET alert_80_sent = 1, alert_100_sent = 1
                        WHERE id = ? AND alert_100_sent = 0
                        """,
                        (key_id,),
                    )
                    if cur.rowcount == 1:
                        alerts.append({**base_alert, "threshold_pct": 100})
                elif usage_pct >= 80.0:
                    cur = conn.execute(
                        """
                        UPDATE burner_keys
                        SET alert_80_sent = 1
                        WHERE id = ? AND alert_80_sent = 0
                        """,
                        (key_id,),
                    )
                    if cur.rowcount == 1:
                        alerts.append({**base_alert, "threshold_pct": 80})

    return cost_usd, alerts


def add_spend(
    key_id: int,
    model: str,
    input_tokens: int,
    output_tokens: int,
    *,
    explicit_cost_usd: float | None = None,
) -> float:
    """Record token usage and USD spend for an approved request."""
    cost_usd, _alerts = record_spend_and_alerts(
        key_id,
        model,
        input_tokens,
        output_tokens,
        explicit_cost_usd=explicit_cost_usd,
    )
    return cost_usd


# ---------------------------------------------------------------------------
# Admin Schemas & Endpoints
# ---------------------------------------------------------------------------


class CreateMasterKeyRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    provider: str = Field(default="auto", min_length=1, max_length=40)
    base_url: str | None = Field(default=None, max_length=300)
    api_key: str = Field(..., min_length=3, max_length=500)


class MasterKeyOut(BaseModel):
    id: int
    name: str
    provider: str
    protocol: str
    base_url: str
    key_preview: str
    created_at: str


class MasterKeyTestOut(BaseModel):
    ok: bool
    latency_ms: int
    detail: str


class CreateKeyRequest(BaseModel):
    master_key_id: int | None = None
    name: str = Field(..., min_length=1, max_length=120)
    budget_limit_usd: float = Field(default=0.05, gt=0)
    ttl_minutes: int = Field(default=60, ge=1, le=43200)
    max_requests: int | None = Field(default=None, ge=1, le=1_000_000)
    rpm_limit: int | None = Field(default=None, ge=1, le=100_000)
    project_tag: str | None = Field(default=None, max_length=80)
    owner_email: str | None = Field(default=None, max_length=160)
    allowed_models: list[str] = Field(
        default_factory=lambda: ["claude-haiku-5-5"], min_length=1
    )


class UpdateKeyRequest(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=120)
    name: str | None = Field(default=None, min_length=1, max_length=120)
    max_budget: float | None = Field(default=None, gt=0)
    budget_limit_usd: float | None = Field(default=None, gt=0)
    add_budget: float | None = Field(default=None, gt=0)
    expires_at: str | None = Field(default=None, max_length=64)
    extend_hours: float | None = Field(default=None, gt=0, le=720)
    max_requests: int | None = Field(default=None, ge=1, le=1_000_000)
    rpm_limit: int | None = Field(default=None, ge=1, le=100_000)
    project_tag: str | None = Field(default=None, max_length=80)


class KeySummaryOut(BaseModel):
    id: int
    master_key_id: int
    master_key_name: str
    provider: str
    name: str
    key_preview: str
    project_tag: str | None = None
    owner_email: str | None = None
    allowed_models: list[str]
    budget_limit_usd: float
    spent_usd: float
    request_count: int
    max_requests: int | None = None
    rpm_limit: int | None = None
    expires_at: str
    is_revoked: bool
    status: str
    created_at: str


class CreateKeyOut(KeySummaryOut):
    api_key: str


class RequestLogOut(BaseModel):
    id: int
    burner_key_id: int | None
    burner_key_name: str | None
    project_tag: str | None = None
    owner_email: str | None = None
    model: str | None
    status_code: int
    error_message: str | None
    input_tokens: int
    output_tokens: int
    cost_usd: float
    created_at: str


class ProjectAnalyticsOut(BaseModel):
    project_tag: str
    total_spent_usd: float
    total_budget_usd: float
    request_count: int
    key_count: int
    active_keys: int
    revoked_keys: int
    inactive_keys: int


def _row_to_master_out(row: sqlite3.Row) -> MasterKeyOut:
    provider = row["provider"]
    preset = PROVIDER_PRESETS.get(provider, PROVIDER_PRESETS["custom"])
    return MasterKeyOut(
        id=int(row["id"]),
        name=row["name"],
        provider=provider,
        protocol=preset["protocol"],
        base_url=row["base_url"],
        key_preview=row["key_preview"],
        created_at=row["created_at"],
    )


def _row_to_summary(row: sqlite3.Row) -> KeySummaryOut:
    return KeySummaryOut(
        id=int(row["id"]),
        master_key_id=int(row["master_key_id"]),
        master_key_name=row["master_key_name"] or "Mock / Test Kasası",
        provider=row["provider"] or "mock",
        name=row["name"],
        key_preview=row["key_preview"],
        project_tag=_row_get(row, "project_tag"),
        owner_email=_row_get(row, "owner_email"),
        allowed_models=json.loads(row["allowed_models"]),
        budget_limit_usd=float(row["budget_limit_usd"]),
        spent_usd=round(float(row["spent_usd"]), 6),
        request_count=int(row["request_count"]),
        max_requests=_row_max_requests(row),
        rpm_limit=_row_rpm_limit(row),
        expires_at=row["expires_at"],
        is_revoked=bool(row["is_revoked"]),
        status=_compute_status(row),
        created_at=row["created_at"],
    )


@router.get("/providers", response_model=list[dict[str, Any]])
def list_providers() -> list[dict[str, Any]]:
    """Return supported AI providers, default base URLs, and preset models."""
    return list(PROVIDER_PRESETS.values())


@router.get("/models", response_model=list[str])
def list_supported_models(provider: str | None = Query(default=None)) -> list[str]:
    """Return supported models, optionally filtered by provider."""
    if provider and provider in PROVIDER_PRESETS:
        return list(PROVIDER_PRESETS[provider]["models"])
    return SUPPORTED_MODELS


@router.post("/master-keys", response_model=MasterKeyOut, status_code=status.HTTP_201_CREATED)
def create_master_key(payload: CreateMasterKeyRequest) -> MasterKeyOut:
    """Encrypt and store a new upstream Master API Key (OpenAI, Claude, Gemini, Groq, etc.)."""
    raw_key = payload.api_key.strip()
    provider = payload.provider.strip().lower()
    if provider == "auto":
        provider = detect_provider_from_key(raw_key)
    if provider not in PROVIDER_PRESETS:
        provider = "custom"

    preset = PROVIDER_PRESETS[provider]
    base_url = (payload.base_url or preset["default_base_url"]).strip().rstrip("/")
    encrypted = encrypt_secret(raw_key)
    preview = _mask_key(raw_key)
    created_at = _now_utc().isoformat()

    with get_db() as conn:
        cursor = conn.execute(
            """
            INSERT INTO master_keys (
                name, provider, base_url, encrypted_api_key, key_preview, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                payload.name.strip(),
                provider,
                base_url,
                encrypted,
                preview,
                created_at,
            ),
        )
        row = conn.execute(
            "SELECT * FROM master_keys WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
    return _row_to_master_out(row)


@router.get("/master-keys", response_model=list[MasterKeyOut])
def list_master_keys() -> list[MasterKeyOut]:
    """List all stored Master Keys without revealing raw secrets."""
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM master_keys ORDER BY id DESC").fetchall()
    return [_row_to_master_out(r) for r in rows]


def _build_master_test_probe(
    provider: str,
    protocol: str,
    base_url: str,
    api_key: str,
) -> tuple[str, dict[str, str], bool]:
    """Build a lightweight GET probe URL and headers without exposing secrets."""
    settings = get_settings()
    clean_base = base_url.strip().rstrip("/")
    if provider == "mock" or protocol == "mock":
        mock_base = settings.mock_upstream_url.strip().rstrip("/")
        return f"{mock_base}/health", {}, True

    if protocol == "gemini" or provider == "gemini":
        native_root = clean_base
        for suffix in ("/chat/completions", "/v1beta/openai", "/openai", "/v1beta", "/v1"):
            if native_root.endswith(suffix):
                native_root = native_root[: -len(suffix)].rstrip("/")
        probe_url = f"{native_root}/v1beta/models"
        headers = {"x-goog-api-key": api_key} if api_key else {}
        return probe_url, headers, False

    if protocol == "anthropic":
        probe_url = (
            f"{clean_base}/models"
            if clean_base.endswith("/v1")
            else f"{clean_base}/v1/models"
        )
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }
        return probe_url, headers, False

    if clean_base.endswith("/models"):
        probe_url = clean_base
    elif clean_base.endswith(("/v1", "/openai", "/v1beta/openai")):
        probe_url = f"{clean_base}/models"
    else:
        probe_url = f"{clean_base}/v1/models"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    return probe_url, headers, False


@router.post("/master-keys/{master_id}/test", response_model=MasterKeyTestOut)
async def test_master_key(master_id: int, request: Request) -> MasterKeyTestOut:
    """Probe a stored Master Key's provider without leaking the raw secret."""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM master_keys WHERE id = ?", (master_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Master key not found.")

    provider = str(row["provider"])
    preset = PROVIDER_PRESETS.get(provider, PROVIDER_PRESETS["custom"])
    protocol = str(preset["protocol"])
    base_url = str(row["base_url"])

    try:
        api_key = decrypt_secret(str(row["encrypted_api_key"]))
    except RuntimeError:
        return MasterKeyTestOut(
            ok=False,
            latency_ms=0,
            detail="Master key could not be decrypted.",
        )

    probe_url, headers, is_mock = _build_master_test_probe(provider, protocol, base_url, api_key)
    shared = getattr(request.app.state, "http_client", None)
    owns_client = not (isinstance(shared, httpx.AsyncClient) and not shared.is_closed)
    client = (
        httpx.AsyncClient(timeout=10.0, follow_redirects=False) if owns_client else shared
    )

    started = time.perf_counter()
    try:
        res = await client.get(probe_url, headers=headers, timeout=10.0)
        latency_ms = max(0, round((time.perf_counter() - started) * 1000))
    except httpx.TimeoutException:
        latency_ms = max(0, round((time.perf_counter() - started) * 1000))
        return MasterKeyTestOut(
            ok=False,
            latency_ms=latency_ms,
            detail="Connection timed out.",
        )
    except httpx.HTTPError:
        latency_ms = max(0, round((time.perf_counter() - started) * 1000))
        return MasterKeyTestOut(
            ok=False,
            latency_ms=latency_ms,
            detail="Upstream host is unreachable.",
        )
    finally:
        if owns_client and not client.is_closed:
            await client.aclose()

    if 200 <= res.status_code < 300:
        return MasterKeyTestOut(
            ok=True,
            latency_ms=latency_ms,
            detail="Mock upstream reachable." if is_mock else "Connection verified.",
        )
    if res.status_code in (401, 403):
        return MasterKeyTestOut(
            ok=False,
            latency_ms=latency_ms,
            detail=f"Authentication failed (HTTP {res.status_code}).",
        )
    if res.status_code == 429:
        return MasterKeyTestOut(
            ok=False,
            latency_ms=latency_ms,
            detail="Upstream rate limit reached (HTTP 429).",
        )
    return MasterKeyTestOut(
        ok=False,
        latency_ms=latency_ms,
        detail=f"Upstream returned HTTP {res.status_code}.",
    )


@router.delete("/master-keys/{master_id}")
def delete_master_key(master_id: int) -> dict[str, Any]:
    """Delete an unused Master Key (keeps at least one vault entry)."""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM master_keys WHERE id = ?", (master_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Master key not found.")

        total = conn.execute("SELECT COUNT(*) FROM master_keys").fetchone()[0]
        if total <= 1:
            raise HTTPException(
                status_code=400, detail="Cannot delete the last remaining master key."
            )

        in_use = conn.execute(
            "SELECT COUNT(*) FROM burner_keys WHERE master_key_id = ?", (master_id,)
        ).fetchone()[0]
        if in_use > 0:
            raise HTTPException(
                status_code=409,
                detail="Cannot delete a master key that still has linked burner keys.",
            )

        conn.execute("DELETE FROM master_keys WHERE id = ?", (master_id,))
    return {"deleted": True, "id": master_id}


@router.post("/keys", response_model=CreateKeyOut, status_code=status.HTTP_201_CREATED)
def create_key(payload: CreateKeyRequest) -> CreateKeyOut:
    """Create a new scoped, budget-limited, expiring burner key."""
    cleaned_models = [m.strip() for m in payload.allowed_models if m.strip()]
    if not cleaned_models:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="At least one allowed model must be selected.",
        )

    now = _now_utc()
    created_at = now.isoformat()
    expires_at = (now + timedelta(minutes=payload.ttl_minutes)).isoformat()
    raw_key = f"brk_live_{secrets.token_urlsafe(24)}"
    preview = _mask_key(raw_key)

    with get_db() as conn:
        master_id = payload.master_key_id
        if master_id is None:
            default_master = conn.execute(
                "SELECT id FROM master_keys WHERE provider = 'mock' ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if not default_master:
                default_master = conn.execute(
                    "SELECT id FROM master_keys ORDER BY id ASC LIMIT 1"
                ).fetchone()
            if not default_master:
                raise HTTPException(status_code=400, detail="No master key available.")
            master_id = int(default_master["id"])
        else:
            master_exists = conn.execute(
                "SELECT id FROM master_keys WHERE id = ?", (master_id,)
            ).fetchone()
            if not master_exists:
                raise HTTPException(status_code=404, detail="Master key not found.")

        cleaned_name = payload.name.strip()
        existing = conn.execute(
            "SELECT id FROM burner_keys WHERE LOWER(TRIM(name)) = LOWER(?) AND is_revoked = 0",
            (cleaned_name,),
        ).fetchone()
        if existing:
            raise HTTPException(
                status_code=409,
                detail="A burner key with this name already exists.",
            )

        project_tag = _normalize_optional_text(payload.project_tag)
        owner_email = _normalize_optional_text(payload.owner_email)
        cursor = conn.execute(
            """
            INSERT INTO burner_keys (
                master_key_id, name, api_key, key_preview, allowed_models,
                budget_limit_usd, spent_usd, request_count, max_requests, rpm_limit,
                project_tag, owner_email, alert_80_sent, alert_100_sent,
                expires_at, is_revoked, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 0.0, 0, ?, ?, ?, ?, 0, 0, ?, 0, ?)
            """,
            (
                master_id,
                cleaned_name,
                hash_burner_key(raw_key),
                preview,
                json.dumps(cleaned_models),
                float(payload.budget_limit_usd),
                payload.max_requests,
                payload.rpm_limit,
                project_tag,
                owner_email,
                expires_at,
                created_at,
            ),
        )
        row = conn.execute(
            """
            SELECT bk.*, mk.name AS master_key_name, mk.provider AS provider
            FROM burner_keys bk
            LEFT JOIN master_keys mk ON bk.master_key_id = mk.id
            WHERE bk.id = ?
            """,
            (cursor.lastrowid,),
        ).fetchone()

    summary = _row_to_summary(row)
    return CreateKeyOut(**summary.model_dump(), api_key=raw_key)


@router.get("/keys", response_model=list[KeySummaryOut])
def list_keys() -> list[KeySummaryOut]:
    """List all burner keys newest-first with live computed status."""
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT bk.*, mk.name AS master_key_name, mk.provider AS provider
            FROM burner_keys bk
            LEFT JOIN master_keys mk ON bk.master_key_id = mk.id
            ORDER BY bk.id DESC
            """
        ).fetchall()
    return [_row_to_summary(r) for r in rows]


@router.patch("/keys/{key_id}", response_model=KeySummaryOut)
def update_key(key_id: int, payload: UpdateKeyRequest) -> KeySummaryOut:
    """Update a non-revoked burner key (top-up budget, extend TTL, limits, label, project)."""
    fields_set = payload.model_fields_set
    has_abs_budget = (
        "max_budget" in fields_set and payload.max_budget is not None
    ) or ("budget_limit_usd" in fields_set and payload.budget_limit_usd is not None)
    has_add_budget = "add_budget" in fields_set and payload.add_budget is not None
    if has_abs_budget and has_add_budget:
        raise HTTPException(
            status_code=400,
            detail="Provide either max_budget or add_budget, not both.",
        )

    has_abs_expiry = "expires_at" in fields_set and payload.expires_at is not None
    has_extend = "extend_hours" in fields_set and payload.extend_hours is not None
    if has_abs_expiry and has_extend:
        raise HTTPException(
            status_code=400,
            detail="Provide either expires_at or extend_hours, not both.",
        )

    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM burner_keys WHERE id = ?", (key_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Burner key not found.")
        if bool(row["is_revoked"]):
            raise HTTPException(
                status_code=409, detail="Cannot edit a revoked burner key."
            )

        current_budget = float(row["budget_limit_usd"])
        current_spent = float(row["spent_usd"])
        current_expires_dt = _parse_utc_iso(str(row["expires_at"]))

        new_budget = current_budget
        if has_abs_budget:
            raw_budget = (
                payload.max_budget
                if payload.max_budget is not None
                else payload.budget_limit_usd
            )
            new_budget = round(float(raw_budget), 6)
        elif has_add_budget:
            new_budget = round(current_budget + float(payload.add_budget), 6)

        if not math.isfinite(new_budget) or new_budget <= 0:
            raise HTTPException(status_code=400, detail="Budget must be greater than zero.")
        if new_budget + 1e-12 < current_spent:
            raise HTTPException(
                status_code=400,
                detail="Budget limit cannot be lower than current spent_usd.",
            )

        new_expires_dt = current_expires_dt
        if has_abs_expiry:
            try:
                new_expires_dt = _parse_utc_iso(str(payload.expires_at))
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail="Invalid expires_at ISO-8601 timestamp."
                ) from exc
        elif has_extend:
            base_dt = max(current_expires_dt, _now_utc())
            new_expires_dt = base_dt + timedelta(hours=float(payload.extend_hours))

        new_name = str(row["name"])
        if "label" in fields_set and payload.label is not None:
            new_name = payload.label.strip()
        elif "name" in fields_set and payload.name is not None:
            new_name = payload.name.strip()
        if not new_name:
            raise HTTPException(status_code=400, detail="Key label cannot be empty.")

        dup = conn.execute(
            """
            SELECT id FROM burner_keys
            WHERE LOWER(TRIM(name)) = LOWER(?) AND id != ? AND is_revoked = 0
            """,
            (new_name, key_id),
        ).fetchone()
        if dup:
            raise HTTPException(
                status_code=409,
                detail="A burner key with this name already exists.",
            )

        new_max_requests = (
            payload.max_requests if "max_requests" in fields_set else _row_max_requests(row)
        )
        new_rpm_limit = (
            payload.rpm_limit if "rpm_limit" in fields_set else _row_rpm_limit(row)
        )
        new_project_tag = (
            _normalize_optional_text(payload.project_tag)
            if "project_tag" in fields_set
            else _row_get(row, "project_tag")
        )

        new_alert_80 = int(_row_get(row, "alert_80_sent", 0) or 0)
        new_alert_100 = int(_row_get(row, "alert_100_sent", 0) or 0)
        if new_budget > current_budget or new_expires_dt > current_expires_dt:
            usage_pct = (current_spent / new_budget) * 100.0 if new_budget > 0 else 100.0
            if usage_pct < 80.0:
                new_alert_80 = 0
                new_alert_100 = 0
            elif usage_pct < 100.0:
                new_alert_100 = 0

        conn.execute(
            """
            UPDATE burner_keys
            SET name = ?,
                budget_limit_usd = ?,
                expires_at = ?,
                max_requests = ?,
                rpm_limit = ?,
                project_tag = ?,
                alert_80_sent = ?,
                alert_100_sent = ?
            WHERE id = ?
            """,
            (
                new_name,
                new_budget,
                new_expires_dt.isoformat(),
                new_max_requests,
                new_rpm_limit,
                new_project_tag,
                new_alert_80,
                new_alert_100,
                key_id,
            ),
        )
        updated = conn.execute(
            """
            SELECT bk.*, mk.name AS master_key_name, mk.provider AS provider
            FROM burner_keys bk
            LEFT JOIN master_keys mk ON bk.master_key_id = mk.id
            WHERE bk.id = ?
            """,
            (key_id,),
        ).fetchone()
    return _row_to_summary(updated)


@router.post("/keys/{key_id}/revoke", response_model=KeySummaryOut)
def revoke_key(key_id: int) -> KeySummaryOut:
    """Immediately revoke a burner key (Kill Switch)."""
    with get_db() as conn:
        row = conn.execute("SELECT id FROM burner_keys WHERE id = ?", (key_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Burner key not found.")
        conn.execute("UPDATE burner_keys SET is_revoked = 1 WHERE id = ?", (key_id,))
        updated = conn.execute(
            """
            SELECT bk.*, mk.name AS master_key_name, mk.provider AS provider
            FROM burner_keys bk
            LEFT JOIN master_keys mk ON bk.master_key_id = mk.id
            WHERE bk.id = ?
            """,
            (key_id,),
        ).fetchone()
    return _row_to_summary(updated)


@router.delete("/keys/inactive")
def delete_inactive_keys() -> dict[str, Any]:
    """Permanently delete all revoked and expired burner keys and their related logs."""
    now = _now_utc()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT id, is_revoked, expires_at FROM burner_keys"
        ).fetchall()
        inactive_ids = [
            int(r["id"])
            for r in rows
            if bool(r["is_revoked"]) or now >= _parse_utc_iso(str(r["expires_at"]))
        ]
        if not inactive_ids:
            return {"deleted": 0, "ids": []}
        placeholders = ",".join("?" for _ in inactive_ids)
        conn.execute(
            f"DELETE FROM request_logs WHERE burner_key_id IN ({placeholders})",
            inactive_ids,
        )
        conn.execute(
            f"DELETE FROM reservations WHERE burner_key_id IN ({placeholders})",
            inactive_ids,
        )
        conn.execute(
            f"DELETE FROM burner_keys WHERE id IN ({placeholders})",
            inactive_ids,
        )
    return {"deleted": len(inactive_ids), "ids": inactive_ids}


@router.delete("/keys/{key_id}")
def delete_key(key_id: int) -> dict[str, Any]:
    """Permanently delete one revoked or expired burner key and its related logs."""
    now = _now_utc()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id, is_revoked, expires_at FROM burner_keys WHERE id = ?",
            (key_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Burner key not found.")
        is_inactive = bool(row["is_revoked"]) or now >= _parse_utc_iso(str(row["expires_at"]))
        if not is_inactive:
            raise HTTPException(
                status_code=409,
                detail="Revoke the key before deleting it.",
            )
        conn.execute("DELETE FROM request_logs WHERE burner_key_id = ?", (key_id,))
        conn.execute("DELETE FROM reservations WHERE burner_key_id = ?", (key_id,))
        conn.execute("DELETE FROM burner_keys WHERE id = ?", (key_id,))
    return {"deleted": True, "id": key_id}


@router.delete("/logs")
def clear_logs() -> dict[str, Any]:
    """Permanently delete all rows from request_logs without affecting key balances."""
    with get_db() as conn:
        cur = conn.execute("DELETE FROM request_logs")
    return {"deleted": int(cur.rowcount)}


@router.get("/logs", response_model=list[RequestLogOut])
def list_logs(limit: int = Query(default=50, ge=1, le=200)) -> list[RequestLogOut]:
    """Return recent proxy request logs."""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM request_logs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [
        RequestLogOut(
            id=int(r["id"]),
            burner_key_id=r["burner_key_id"],
            burner_key_name=r["burner_key_name"],
            project_tag=_row_get(r, "project_tag"),
            owner_email=_row_get(r, "owner_email"),
            model=r["model"],
            status_code=int(r["status_code"]),
            error_message=r["error_message"],
            input_tokens=int(r["input_tokens"]),
            output_tokens=int(r["output_tokens"]),
            cost_usd=round(float(r["cost_usd"]), 6),
            created_at=r["created_at"],
        )
        for r in rows
    ]


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")


def _csv_safe_cell(value: Any) -> str:
    """Neutralize spreadsheet formula injection in CSV cells."""
    if value is None:
        return ""
    text = str(value)
    if not text:
        return ""
    if text[0] in _CSV_FORMULA_PREFIXES or text.lstrip()[0:1] in _CSV_FORMULA_PREFIXES:
        return f"'{text}"
    return text


@router.get("/analytics/projects", response_model=list[ProjectAnalyticsOut])
def project_analytics() -> list[ProjectAnalyticsOut]:
    """Aggregate spend, request counts, and key status counts grouped by project_tag."""
    now = _now_utc()
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT project_tag, budget_limit_usd, spent_usd, request_count, expires_at,
                   is_revoked, max_requests
            FROM burner_keys
            """
        ).fetchall()

    buckets: dict[str, dict[str, Any]] = {}
    for row in rows:
        raw_tag = _normalize_optional_text(_row_get(row, "project_tag"))
        tag = raw_tag or "untagged"
        bucket = buckets.setdefault(
            tag,
            {
                "project_tag": tag,
                "total_spent_usd": 0.0,
                "total_budget_usd": 0.0,
                "request_count": 0,
                "key_count": 0,
                "active_keys": 0,
                "revoked_keys": 0,
                "inactive_keys": 0,
            },
        )
        bucket["total_spent_usd"] += float(row["spent_usd"] or 0.0)
        bucket["total_budget_usd"] += float(row["budget_limit_usd"] or 0.0)
        bucket["request_count"] += int(row["request_count"] or 0)
        bucket["key_count"] += 1
        key_status = _compute_status(row, now)
        if key_status == "active":
            bucket["active_keys"] += 1
        elif key_status == "revoked":
            bucket["revoked_keys"] += 1
        else:
            bucket["inactive_keys"] += 1

    results = [
        ProjectAnalyticsOut(
            project_tag=b["project_tag"],
            total_spent_usd=round(b["total_spent_usd"], 6),
            total_budget_usd=round(b["total_budget_usd"], 6),
            request_count=b["request_count"],
            key_count=b["key_count"],
            active_keys=b["active_keys"],
            revoked_keys=b["revoked_keys"],
            inactive_keys=b["inactive_keys"],
        )
        for b in buckets.values()
    ]
    results.sort(key=lambda item: (-item.total_spent_usd, -item.request_count, item.project_tag))
    return results


@router.get("/export/csv")
def export_logs_csv(
    project_tag: str | None = Query(default=None, max_length=80),
    limit: int = Query(default=10000, ge=1, le=100000),
) -> Response:
    """Export request logs and cost data as formula-injection-safe CSV."""
    cleaned_tag = _normalize_optional_text(project_tag)
    with get_db() as conn:
        if cleaned_tag == "untagged":
            rows = conn.execute(
                """
                SELECT id, created_at, project_tag, owner_email, burner_key_name,
                       model, status_code, input_tokens, output_tokens, cost_usd, error_message
                FROM request_logs
                WHERE project_tag IS NULL OR TRIM(project_tag) = ''
                ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        elif cleaned_tag:
            rows = conn.execute(
                """
                SELECT id, created_at, project_tag, owner_email, burner_key_name,
                       model, status_code, input_tokens, output_tokens, cost_usd, error_message
                FROM request_logs
                WHERE project_tag = ?
                ORDER BY id DESC LIMIT ?
                """,
                (cleaned_tag, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, created_at, project_tag, owner_email, burner_key_name,
                       model, status_code, input_tokens, output_tokens, cost_usd, error_message
                FROM request_logs
                ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        [
            "id",
            "created_at",
            "project_tag",
            "owner_email",
            "burner_key_name",
            "model",
            "status_code",
            "input_tokens",
            "output_tokens",
            "cost_usd",
            "error_message",
        ]
    )
    for r in rows:
        writer.writerow(
            [
                int(r["id"]),
                _csv_safe_cell(r["created_at"]),
                _csv_safe_cell(_row_get(r, "project_tag") or "untagged"),
                _csv_safe_cell(_row_get(r, "owner_email")),
                _csv_safe_cell(r["burner_key_name"]),
                _csv_safe_cell(r["model"]),
                int(r["status_code"]),
                int(r["input_tokens"]),
                int(r["output_tokens"]),
                f"{round(float(r['cost_usd'] or 0.0), 6):.6f}",
                _csv_safe_cell(r["error_message"]),
            ]
        )

    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="burner-key-logs.csv"'},
    )
