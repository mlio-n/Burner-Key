"""Non-blocking Discord/Slack compatible budget alert webhooks."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger("burner_key.alerts")

_ALERT_TIMEOUT = httpx.Timeout(connect=3.0, read=5.0, write=5.0, pool=3.0)


def _redact_url_host(url: str) -> str:
    """Return scheme + host only so webhook tokens in path/query are never logged."""
    try:
        parsed = urlsplit(url)
        return f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else "webhook"
    except ValueError:
        return "webhook"


def build_webhook_payload(alert: dict[str, Any]) -> dict[str, Any]:
    """Build a Discord (`content`) and Slack (`text`) compatible alert JSON payload."""
    threshold = int(alert.get("threshold_pct") or 80)
    key_name = str(alert.get("key_name") or "Burner Key")
    key_preview = str(alert.get("key_preview") or "***")
    spent = float(alert.get("spent_usd") or 0.0)
    budget = float(alert.get("budget_limit_usd") or 0.0)
    usage_pct = float(alert.get("usage_pct") or threshold)
    project_tag = str(alert.get("project_tag") or "").strip() or "untagged"
    owner_email = str(alert.get("owner_email") or "").strip()

    level = "BUDGET EXHAUSTED" if threshold >= 100 else "BUDGET WARNING"
    lines = [
        f"[Burner Key] {level} ({threshold}%)",
        f"Key: {key_name} ({key_preview})",
        f"Project: {project_tag}",
        f"Spend: ${spent:.4f} / ${budget:.4f} ({usage_pct:.1f}%)",
    ]
    if owner_email:
        lines.append(f"Owner: {owner_email}")
    message = "\n".join(lines)

    return {
        "content": message,
        "text": message,
        "event": "budget_threshold_reached",
        "threshold_pct": threshold,
        "burner_key_id": alert.get("burner_key_id"),
        "burner_key_name": key_name,
        "key_preview": key_preview,
        "project_tag": project_tag,
        "owner_email": owner_email or None,
        "spent_usd": round(spent, 6),
        "budget_limit_usd": round(budget, 6),
        "usage_pct": round(usage_pct, 2),
    }


async def send_webhook_alert(
    webhook_url: str,
    alert: dict[str, Any],
    client: httpx.AsyncClient | None = None,
) -> bool:
    """POST one budget alert payload without raising into request handlers."""
    if not webhook_url:
        return False
    payload = build_webhook_payload(alert)
    owns_client = client is None or client.is_closed
    target_client = (
        httpx.AsyncClient(timeout=_ALERT_TIMEOUT, follow_redirects=False)
        if owns_client
        else client
    )
    try:
        res = await target_client.post(
            webhook_url,
            json=payload,
            timeout=_ALERT_TIMEOUT,
        )
        if not (200 <= res.status_code < 300):
            logger.warning(
                "Budget alert webhook returned HTTP %s (host=%s, threshold=%s%%).",
                res.status_code,
                _redact_url_host(webhook_url),
                alert.get("threshold_pct"),
            )
            return False
        return True
    except (httpx.HTTPError, OSError, ValueError) as exc:
        logger.warning(
            "Budget alert webhook failed (%s, host=%s, threshold=%s%%).",
            type(exc).__name__,
            _redact_url_host(webhook_url),
            alert.get("threshold_pct"),
        )
        return False
    finally:
        if owns_client and not target_client.is_closed:
            await target_client.aclose()


def schedule_budget_alerts(
    app: Any,
    webhook_url: str,
    alerts: list[dict[str, Any]],
) -> list[asyncio.Task[bool]]:
    """Schedule non-blocking background webhook tasks tracked on app.state."""
    if not webhook_url or not alerts:
        return []
    tasks: set[asyncio.Task[bool]] | None = getattr(app.state, "background_tasks", None)
    if tasks is None:
        tasks = set()
        app.state.background_tasks = tasks
    shared_client = getattr(app.state, "http_client", None)
    created: list[asyncio.Task[bool]] = []
    for alert in alerts:
        task = asyncio.create_task(
            send_webhook_alert(webhook_url, alert, client=shared_client)
        )
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        created.append(task)
    return created
