"""Reverse proxy routes (/v1/chat/completions, /v1/models, experimental /v1/messages)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any

import anyio
import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from alerts import schedule_budget_alerts
from auth import error_payload
from config import get_settings
from keys import (
    check_key_detailed,
    get_db,
    get_upstream_target,
    lookup_allowed_models,
    record_spend_and_alerts,
    release_reservation,
    release_reservation_with_error,
)
from pricing import calculate_image_cost

router = APIRouter(tags=["proxy"])
logger = logging.getLogger("burner.proxy")

_REVOKE_CHECK_INTERVAL_SEC = 1.0
_CLIENT_DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0)


def _log_upstream_error(
    provider: str,
    upstream_url: str,
    status_code: int,
    body_text: str,
    secret: str,
) -> None:
    """Log upstream error diagnostics server-side with secrets and query strings redacted."""
    safe_url = upstream_url.split("?", 1)[0]
    cleaned = body_text or ""
    if secret:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    snippet = re.sub(r"\s+", " ", cleaned).strip()[:300]
    logger.warning(
        "Upstream error provider=%s status=%s url=%s body=%s",
        provider,
        status_code,
        safe_url,
        snippet,
    )


def _error_response(
    status_code: int,
    code: str,
    message: str,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=error_payload(code, message),
        headers=headers,
    )


def _map_upstream_status(upstream_status: int) -> tuple[int, str, str]:
    if upstream_status == 400:
        return 400, "bad_request", "Upstream provider rejected the request."
    if upstream_status in (401, 403):
        return 502, "upstream_auth_error", "Upstream provider authentication failed."
    if upstream_status == 404:
        return 404, "model_not_found", "Requested model is unavailable upstream."
    if upstream_status == 429:
        return 429, "upstream_rate_limit", "Upstream provider rate limit reached."
    return 502, "upstream_error", "Upstream provider returned an error."


def _extract_burner_key(request: Request) -> str:
    x_api_key = request.headers.get("x-api-key", "").strip()
    if x_api_key:
        return x_api_key
    auth = request.headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _build_openai_url(base_url: str, provider: str) -> str:
    clean = base_url.rstrip("/")
    if clean.endswith("/chat/completions"):
        return clean
    if provider == "mock" and not clean.endswith("/v1"):
        return f"{clean}/v1/chat/completions"
    if clean.endswith(("/v1", "/openai", "/v1beta/openai")):
        return f"{clean}/chat/completions"
    return f"{clean}/v1/chat/completions"


def _build_openai_images_url(base_url: str, provider: str) -> str:
    clean = base_url.rstrip("/")
    if clean.endswith("/images/generations"):
        return clean
    if provider == "mock" and not clean.endswith("/v1"):
        return f"{clean}/v1/images/generations"
    if clean.endswith(("/v1", "/openai", "/v1beta/openai")):
        return f"{clean}/images/generations"
    return f"{clean}/v1/images/generations"


def _build_anthropic_url(base_url: str) -> str:
    clean = base_url.rstrip("/")
    if clean.endswith("/messages"):
        return clean
    if clean.endswith("/v1"):
        return f"{clean}/messages"
    return f"{clean}/v1/messages"


def _build_gemini_base(base_url: str) -> str:
    root = base_url.strip().rstrip("/")
    for suffix in ("/chat/completions", "/v1beta/openai", "/openai", "/v1beta", "/v1"):
        if root.endswith(suffix):
            root = root[: -len(suffix)].rstrip("/")
    return root


def _build_gemini_url(base_url: str, model: str, *, stream: bool = False) -> str:
    root = _build_gemini_base(base_url)
    model_id = model.strip().removeprefix("models/")
    action = "streamGenerateContent?alt=sse" if stream else "generateContent"
    return f"{root}/v1beta/models/{model_id}:{action}"


def _openai_to_gemini_body(body: dict[str, Any]) -> dict[str, Any]:
    system_parts: list[str] = []
    contents: list[dict[str, Any]] = []
    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user")
        text = _flatten_content(msg.get("content"))
        if role == "system":
            if text:
                system_parts.append(text)
        else:
            gemini_role = "model" if role == "assistant" else "user"
            contents.append({"role": gemini_role, "parts": [{"text": text}]})

    out: dict[str, Any] = {
        "contents": contents or [{"role": "user", "parts": [{"text": ""}]}],
    }
    if system_parts:
        out["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}

    gen_config: dict[str, Any] = {}
    max_tok = body.get("max_tokens")
    if max_tok is None:
        max_tok = body.get("max_completion_tokens")
    if max_tok is not None:
        gen_config["maxOutputTokens"] = int(max_tok)
    if "temperature" in body and body["temperature"] is not None:
        gen_config["temperature"] = body["temperature"]
    if "top_p" in body and body["top_p"] is not None:
        gen_config["topP"] = body["top_p"]
    stop = body.get("stop")
    if isinstance(stop, str) and stop:
        gen_config["stopSequences"] = [stop]
    elif isinstance(stop, list) and stop:
        gen_config["stopSequences"] = [str(s) for s in stop if s is not None]
    if gen_config:
        out["generationConfig"] = gen_config
    return out


def _map_gemini_finish_reason(raw_reason: Any) -> str | None:
    if not raw_reason:
        return None
    reason = str(raw_reason).upper()
    if reason == "MAX_TOKENS":
        return "length"
    if reason == "STOP":
        return "stop"
    return None


def _extract_gemini_text_and_usage(data: dict[str, Any]) -> tuple[str, str | None, int, int]:
    candidates = data.get("candidates") or []
    text_parts: list[str] = []
    finish_reason: str | None = None
    if candidates and isinstance(candidates[0], dict):
        cand = candidates[0]
        finish_reason = _map_gemini_finish_reason(cand.get("finishReason"))
        content = cand.get("content") or {}
        for part in content.get("parts") or []:
            if (
                isinstance(part, dict)
                and part.get("thought") is not True
                and isinstance(part.get("text"), str)
            ):
                text_parts.append(part["text"])

    usage = data.get("usageMetadata") or {}
    prompt_tokens = max(0, int(usage.get("promptTokenCount") or 0))
    if usage.get("candidatesTokenCount") is not None:
        completion_tokens = max(0, int(usage.get("candidatesTokenCount") or 0))
    else:
        total = max(0, int(usage.get("totalTokenCount") or 0))
        completion_tokens = max(0, total - prompt_tokens)
    return "".join(text_parts), finish_reason, prompt_tokens, completion_tokens


def _gemini_resp_to_openai(data: dict[str, Any], model: str) -> tuple[dict[str, Any], int, int]:
    text, finish_reason, prompt_tokens, completion_tokens = _extract_gemini_text_and_usage(data)
    resp = {
        "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": finish_reason or "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }
    return resp, prompt_tokens, completion_tokens


def _flatten_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                if "text" in item:
                    parts.append(str(item["text"]))
                elif item.get("type") == "text":
                    parts.append(str(item.get("content", "")))
            else:
                parts.append(str(item))
        return "\n".join(p for p in parts if p)
    return str(content or "")


def _anthropic_to_openai_body(body: dict[str, Any]) -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    system_prompt = body.get("system")
    if system_prompt:
        messages.append({"role": "system", "content": _flatten_content(system_prompt)})

    for msg in body.get("messages") or []:
        messages.append(
            {
                "role": msg.get("role", "user"),
                "content": _flatten_content(msg.get("content")),
            }
        )

    out: dict[str, Any] = {
        "model": body["model"],
        "messages": messages,
        "stream": False,
    }
    if "max_tokens" in body:
        out["max_tokens"] = body["max_tokens"]
    if "temperature" in body:
        out["temperature"] = body["temperature"]
    return out


def _openai_to_anthropic_body(body: dict[str, Any]) -> dict[str, Any]:
    system_parts: list[str] = []
    messages: list[dict[str, Any]] = []
    for msg in body.get("messages") or []:
        role = msg.get("role", "user")
        text = _flatten_content(msg.get("content"))
        if role == "system":
            if text:
                system_parts.append(text)
        else:
            messages.append(
                {
                    "role": "assistant" if role == "assistant" else "user",
                    "content": text,
                }
            )

    out: dict[str, Any] = {
        "model": body["model"],
        "max_tokens": int(body.get("max_tokens") or 1024),
        "messages": messages or [{"role": "user", "content": ""}],
        "stream": False,
    }
    if system_parts:
        out["system"] = "\n\n".join(system_parts)
    if "temperature" in body:
        out["temperature"] = body["temperature"]
    return out


def _openai_resp_to_anthropic(data: dict[str, Any], model: str) -> dict[str, Any]:
    choices = data.get("choices") or []
    text = ""
    if choices:
        text = _flatten_content((choices[0].get("message") or {}).get("content"))
    usage = data.get("usage") or {}
    return {
        "id": data.get("id") or f"msg_{uuid.uuid4().hex[:16]}",
        "type": "message",
        "role": "assistant",
        "model": data.get("model") or model,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens", 0)),
            "output_tokens": int(usage.get("completion_tokens", 0)),
        },
    }


def _anthropic_resp_to_openai(
    data: dict[str, Any], model: str, effective_input_tokens: int, output_tokens: int
) -> dict[str, Any]:
    blocks = data.get("content") or []
    text = "\n".join(
        str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("text")
    )
    return {
        "id": data.get("id") or f"chatcmpl-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": data.get("model") or model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": effective_input_tokens,
            "completion_tokens": output_tokens,
            "total_tokens": effective_input_tokens + output_tokens,
        },
    }


def _extract_anthropic_tokens(usage: dict[str, Any]) -> tuple[int, int]:
    base_input = max(0, int(usage.get("input_tokens") or 0))
    cache_creation = max(0, int(usage.get("cache_creation_input_tokens") or 0))
    cache_read = max(0, int(usage.get("cache_read_input_tokens") or 0))
    # TODO(pricing): pass cache_creation/cache_read separately once pricing.py/keys.py support them.
    input_tokens = base_input + math.ceil(cache_creation * 1.25) + cache_read
    output_tokens = max(0, int(usage.get("output_tokens") or 0))
    return input_tokens, output_tokens


def _estimate_prompt_tokens(body: dict[str, Any]) -> int:
    total_chars = 0
    for msg in body.get("messages") or []:
        if isinstance(msg, dict):
            total_chars += len(_flatten_content(msg.get("content"))) + 12
    return max(1, math.ceil(total_chars / 4))


def _parse_utc_iso(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)  # noqa: UP017
    return dt


def _fetch_key_expiry_sync(key_id: int) -> datetime | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT expires_at FROM burner_keys WHERE id = ?", (key_id,)
        ).fetchone()
    if not row or not row["expires_at"]:
        return None
    return _parse_utc_iso(str(row["expires_at"]))


def _is_key_revoked_sync(key_id: int) -> bool:
    with get_db() as conn:
        row = conn.execute(
            "SELECT is_revoked FROM burner_keys WHERE id = ?", (key_id,)
        ).fetchone()
    return True if not row else bool(row["is_revoked"])


def _extract_usage_cost(usage: Any) -> float | None:
    """Extract numeric USD cost from upstream usage.cost (e.g. OpenRouter)."""
    if not isinstance(usage, dict):
        return None
    raw_cost = usage.get("cost")
    if isinstance(raw_cost, bool) or not isinstance(raw_cost, (int, float)):
        return None
    cost = float(raw_cost)
    if not math.isfinite(cost) or cost < 0:
        return None
    return cost


def _get_http_client(request: Request) -> tuple[httpx.AsyncClient, bool]:
    shared = getattr(request.app.state, "http_client", None)
    if isinstance(shared, httpx.AsyncClient) and not shared.is_closed:
        return shared, False
    return httpx.AsyncClient(timeout=_CLIENT_DEFAULT_TIMEOUT, follow_redirects=False), True


async def _close_owned_client(client: httpx.AsyncClient, owns_client: bool) -> None:
    if owns_client and not client.is_closed:
        await client.aclose()


async def _release_async(key_id: int) -> None:
    with anyio.CancelScope(shield=True):
        await asyncio.to_thread(release_reservation, key_id)


async def _release_with_error_async(
    key_id: int, model: str | None, status_code: int, error_message: str
) -> None:
    with anyio.CancelScope(shield=True):
        await asyncio.to_thread(
            release_reservation_with_error, key_id, model, status_code, error_message
        )


async def _add_spend_async(
    key_id: int,
    model: str,
    input_tokens: int,
    output_tokens: int,
    *,
    explicit_cost_usd: float | None = None,
    app: Any = None,
) -> None:
    with anyio.CancelScope(shield=True):
        _cost, alerts = await asyncio.to_thread(
            record_spend_and_alerts,
            key_id,
            model,
            input_tokens,
            output_tokens,
            explicit_cost_usd=explicit_cost_usd,
        )
        if alerts and app is not None:
            webhook_url = get_settings().alert_webhook_url
            if webhook_url:
                schedule_budget_alerts(app, webhook_url, alerts)


def _extract_sse_chunk_metrics(
    payload: dict[str, Any],
) -> tuple[int | None, int | None, int, float | None]:
    prompt_tok: int | None = None
    completion_tok: int | None = None
    delta_chars = 0
    usage_cost: float | None = None

    usage = payload.get("usage")
    if isinstance(usage, dict):
        if "prompt_tokens" in usage and usage["prompt_tokens"] is not None:
            prompt_tok = max(0, int(usage["prompt_tokens"]))
        if "completion_tokens" in usage and usage["completion_tokens"] is not None:
            completion_tok = max(0, int(usage["completion_tokens"]))
        usage_cost = _extract_usage_cost(usage)

    for choice in payload.get("choices") or ():
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            continue
        content = delta.get("content")
        if isinstance(content, str):
            delta_chars += len(content)
        reasoning = delta.get("reasoning_content")
        if isinstance(reasoning, str):
            delta_chars += len(reasoning)

    return prompt_tok, completion_tok, delta_chars, usage_cost


async def _handle_openai_stream(
    request: Request,
    client: httpx.AsyncClient,
    owns_client: bool,
    key_id: int,
    provider: str,
    upstream_url: str,
    headers: dict[str, str],
    upstream_key: str,
    forward_body: dict[str, Any],
    model: str,
) -> Response:
    existing_opts = forward_body.get("stream_options")
    merged_opts = dict(existing_opts) if isinstance(existing_opts, dict) else {}
    merged_opts["include_usage"] = True
    forward_body["stream_options"] = merged_opts
    forward_body["stream"] = True

    try:
        req = client.build_request("POST", upstream_url, headers=headers, json=forward_body)
        upstream_res = await client.send(req, stream=True)
    except httpx.HTTPError as exc:
        await _close_owned_client(client, owns_client)
        log_msg = (
            "Upstream request timed out."
            if isinstance(exc, httpx.TimeoutException)
            else "Upstream provider is unreachable."
        )
        await _release_with_error_async(key_id, model, 502, log_msg)
        return _error_response(502, "upstream_unreachable", "Upstream provider is unreachable.")

    if not (200 <= upstream_res.status_code < 300):
        err_text = ""
        with contextlib.suppress(httpx.HTTPError):
            raw_bytes = await upstream_res.aread()
            err_text = raw_bytes.decode("utf-8", errors="replace")
        _log_upstream_error(provider, upstream_url, upstream_res.status_code, err_text, upstream_key)
        await upstream_res.aclose()
        await _close_owned_client(client, owns_client)
        status_out, code_out, msg_out = _map_upstream_status(upstream_res.status_code)
        await _release_with_error_async(
            key_id,
            model,
            status_out,
            f"Upstream HTTP {upstream_res.status_code}: {msg_out}",
        )
        return _error_response(status_out, code_out, msg_out)

    expires_at = await asyncio.to_thread(_fetch_key_expiry_sync, key_id)

    async def _sse_stream() -> AsyncIterator[str]:
        settled = False
        prompt_tokens: int | None = None
        completion_tokens: int | None = None
        explicit_cost: float | None = None
        output_chars = 0
        saw_content = False
        stream_error: str | None = None
        last_revoke_check = time.monotonic()

        try:
            async for line in upstream_res.aiter_lines():
                if expires_at is not None and datetime.now(timezone.utc) >= expires_at:  # noqa: UP017
                    break

                now_mono = time.monotonic()
                if now_mono - last_revoke_check >= _REVOKE_CHECK_INTERVAL_SEC:
                    last_revoke_check = now_mono
                    if await asyncio.to_thread(_is_key_revoked_sync, key_id):
                        break

                if await request.is_disconnected():
                    break

                if line.startswith("data:"):
                    raw_data = line[5:].strip()
                    if raw_data and raw_data != "[DONE]":
                        try:
                            chunk = json.loads(raw_data)
                        except ValueError:
                            chunk = None
                        if isinstance(chunk, dict):
                            p_tok, c_tok, d_chars, u_cost = _extract_sse_chunk_metrics(chunk)
                            if p_tok is not None:
                                prompt_tokens = p_tok
                            if c_tok is not None:
                                completion_tokens = c_tok
                            if u_cost is not None:
                                explicit_cost = u_cost
                            if d_chars > 0:
                                output_chars += d_chars
                                saw_content = True

                yield f"{line}\n"
        except httpx.HTTPError as exc:
            stream_error = (
                "Upstream stream timed out."
                if isinstance(exc, httpx.TimeoutException)
                else "Upstream stream interrupted."
            )
        except asyncio.CancelledError:
            pass
        finally:
            with anyio.CancelScope(shield=True):
                with contextlib.suppress(httpx.HTTPError):
                    await upstream_res.aclose()
                with contextlib.suppress(httpx.HTTPError):
                    await _close_owned_client(client, owns_client)

                if not settled:
                    settled = True
                    if (
                        explicit_cost is not None
                        or prompt_tokens is not None
                        or completion_tokens is not None
                    ):
                        await _add_spend_async(
                            key_id,
                            model,
                            prompt_tokens or 0,
                            completion_tokens or 0,
                            explicit_cost_usd=explicit_cost,
                            app=request.app,
                        )
                    elif saw_content or output_chars > 0:
                        await _add_spend_async(
                            key_id,
                            model,
                            _estimate_prompt_tokens(forward_body),
                            max(1, math.ceil(output_chars / 4)),
                            app=request.app,
                        )
                    elif stream_error is not None:
                        await _release_with_error_async(key_id, model, 502, stream_error)
                    else:
                        await _release_async(key_id)

    return StreamingResponse(
        _sse_stream(),
        status_code=200,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


async def _handle_gemini_stream(
    request: Request,
    client: httpx.AsyncClient,
    owns_client: bool,
    key_id: int,
    provider: str,
    upstream_url: str,
    headers: dict[str, str],
    upstream_key: str,
    gemini_body: dict[str, Any],
    original_body: dict[str, Any],
    model: str,
) -> Response:
    try:
        req = client.build_request("POST", upstream_url, headers=headers, json=gemini_body)
        upstream_res = await client.send(req, stream=True)
    except httpx.HTTPError as exc:
        await _close_owned_client(client, owns_client)
        log_msg = (
            "Upstream request timed out."
            if isinstance(exc, httpx.TimeoutException)
            else "Upstream provider is unreachable."
        )
        await _release_with_error_async(key_id, model, 502, log_msg)
        return _error_response(502, "upstream_unreachable", "Upstream provider is unreachable.")

    if not (200 <= upstream_res.status_code < 300):
        err_text = ""
        with contextlib.suppress(httpx.HTTPError):
            raw_bytes = await upstream_res.aread()
            err_text = raw_bytes.decode("utf-8", errors="replace")
        _log_upstream_error(provider, upstream_url, upstream_res.status_code, err_text, upstream_key)
        await upstream_res.aclose()
        await _close_owned_client(client, owns_client)
        status_out, code_out, msg_out = _map_upstream_status(upstream_res.status_code)
        await _release_with_error_async(
            key_id,
            model,
            status_out,
            f"Upstream HTTP {upstream_res.status_code}: {msg_out}",
        )
        return _error_response(status_out, code_out, msg_out)

    expires_at = await asyncio.to_thread(_fetch_key_expiry_sync, key_id)
    stream_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created_ts = int(time.time())

    async def _gemini_sse() -> AsyncIterator[str]:
        settled = False
        prompt_tokens: int | None = None
        completion_tokens: int | None = None
        output_chars = 0
        saw_content = False
        stream_error: str | None = None
        last_revoke_check = time.monotonic()

        try:
            async for line in upstream_res.aiter_lines():
                if expires_at is not None and datetime.now(timezone.utc) >= expires_at:  # noqa: UP017
                    break

                now_mono = time.monotonic()
                if now_mono - last_revoke_check >= _REVOKE_CHECK_INTERVAL_SEC:
                    last_revoke_check = now_mono
                    if await asyncio.to_thread(_is_key_revoked_sync, key_id):
                        break

                if await request.is_disconnected():
                    break

                if not line.startswith("data:"):
                    continue
                raw_data = line[5:].strip()
                if not raw_data or raw_data == "[DONE]":
                    continue
                try:
                    payload = json.loads(raw_data)
                except ValueError:
                    continue
                if not isinstance(payload, dict):
                    continue

                text, finish_reason, p_tok, c_tok = _extract_gemini_text_and_usage(payload)
                if payload.get("usageMetadata"):
                    prompt_tokens = p_tok
                    completion_tokens = c_tok

                if text or finish_reason:
                    if text:
                        output_chars += len(text)
                        saw_content = True
                    delta: dict[str, Any] = {"content": text} if text else {}
                    chunk = {
                        "id": stream_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": delta,
                                "finish_reason": finish_reason,
                            }
                        ],
                    }
                    yield f"data: {json.dumps(chunk)}\n\n"

            yield "data: [DONE]\n\n"
        except httpx.HTTPError as exc:
            stream_error = (
                "Upstream stream timed out."
                if isinstance(exc, httpx.TimeoutException)
                else "Upstream stream interrupted."
            )
        except asyncio.CancelledError:
            pass
        finally:
            with anyio.CancelScope(shield=True):
                with contextlib.suppress(httpx.HTTPError):
                    await upstream_res.aclose()
                with contextlib.suppress(httpx.HTTPError):
                    await _close_owned_client(client, owns_client)

                if not settled:
                    settled = True
                    if prompt_tokens is not None or completion_tokens is not None:
                        await _add_spend_async(
                            key_id,
                            model,
                            prompt_tokens or 0,
                            completion_tokens or 0,
                            app=request.app,
                        )
                    elif saw_content or output_chars > 0:
                        await _add_spend_async(
                            key_id,
                            model,
                            _estimate_prompt_tokens(original_body),
                            max(1, math.ceil(output_chars / 4)),
                            app=request.app,
                        )
                    elif stream_error is not None:
                        await _release_with_error_async(key_id, model, 502, stream_error)
                    else:
                        await _release_async(key_id)

    return StreamingResponse(
        _gemini_sse(),
        status_code=200,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


async def _handle_proxy_request(request: Request, caller_protocol: str) -> Response:
    try:
        body: dict[str, Any] = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _error_response(400, "invalid_request_error", "Request body must be valid JSON.")

    if not isinstance(body, dict):
        return _error_response(400, "invalid_request_error", "Request body must be a JSON object.")

    want_stream = body.get("stream") is True
    requested_model = str(body.get("model") or "").strip()
    if not requested_model:
        return _error_response(400, "invalid_request_error", "Field 'model' is required.")

    burner_key = _extract_burner_key(request)
    key_id, err_status, err_msg, retry_after = await asyncio.to_thread(
        check_key_detailed, burner_key, requested_model
    )
    if err_status is not None or key_id is None:
        if err_status == 402:
            err_code = (
                "request_limit_exceeded"
                if "request limit" in (err_msg or "").lower()
                else "budget_exceeded"
            )
        else:
            err_code = {
                401: "authentication_error",
                403: "permission_error",
                429: "rate_limit_exceeded",
            }.get(err_status or 401, "burner_key_error")
        err_headers = (
            {"Retry-After": str(retry_after)}
            if err_status == 429 and retry_after is not None
            else None
        )
        return _error_response(
            err_status or 401, err_code, err_msg or "Access denied.", headers=err_headers
        )

    target = await asyncio.to_thread(get_upstream_target, key_id)
    provider = target["provider"]
    upstream_protocol = caller_protocol if target["protocol"] == "mock" else target["protocol"]
    base_url = target["base_url"]
    upstream_key = target["api_key"]

    if not upstream_key and provider != "custom":
        await _release_async(key_id)
        return _error_response(500, "configuration_error", "Upstream master key is not configured.")

    if want_stream and (
        caller_protocol != "openai" or upstream_protocol not in ("openai", "gemini")
    ):
        await _release_async(key_id)
        return _error_response(
            400,
            "unsupported_stream",
            "Streaming is supported only on /v1/chat/completions with OpenAI/Gemini upstreams.",
        )

    if upstream_protocol == "gemini":
        upstream_url = _build_gemini_url(base_url, requested_model, stream=want_stream)
        headers = {
            "x-goog-api-key": upstream_key,
            "content-type": "application/json",
        }
        openai_body = (
            dict(body) if caller_protocol == "openai" else _anthropic_to_openai_body(body)
        )
        forward_body = _openai_to_gemini_body(openai_body)
    elif upstream_protocol == "anthropic":
        upstream_url = _build_anthropic_url(base_url)
        headers = {
            "x-api-key": upstream_key,
            "anthropic-version": request.headers.get("anthropic-version", "2023-06-01"),
            "content-type": "application/json",
        }
        forward_body = (
            dict(body) if caller_protocol == "anthropic" else _openai_to_anthropic_body(body)
        )
        forward_body["model"] = requested_model
    else:
        upstream_url = _build_openai_url(base_url, provider)
        headers = {
            "Authorization": f"Bearer {upstream_key}",
            "content-type": "application/json",
        }
        forward_body = (
            dict(body) if caller_protocol == "openai" else _anthropic_to_openai_body(body)
        )
        forward_body["model"] = requested_model

    client, owns_client = _get_http_client(request)

    if want_stream and upstream_protocol == "gemini":
        return await _handle_gemini_stream(
            request=request,
            client=client,
            owns_client=owns_client,
            key_id=key_id,
            provider=provider,
            upstream_url=upstream_url,
            headers=headers,
            upstream_key=upstream_key,
            gemini_body=forward_body,
            original_body=openai_body,
            model=requested_model,
        )

    if want_stream:
        return await _handle_openai_stream(
            request=request,
            client=client,
            owns_client=owns_client,
            key_id=key_id,
            provider=provider,
            upstream_url=upstream_url,
            headers=headers,
            upstream_key=upstream_key,
            forward_body=forward_body,
            model=requested_model,
        )

    if upstream_protocol != "gemini":
        forward_body["stream"] = False
        forward_body.pop("stream_options", None)

    try:
        upstream_res = await client.post(upstream_url, headers=headers, json=forward_body)
    except httpx.HTTPError as exc:
        await _close_owned_client(client, owns_client)
        log_msg = (
            "Upstream request timed out."
            if isinstance(exc, httpx.TimeoutException)
            else "Upstream provider is unreachable."
        )
        await _release_with_error_async(key_id, requested_model, 502, log_msg)
        return _error_response(502, "upstream_unreachable", "Upstream provider is unreachable.")

    await _close_owned_client(client, owns_client)

    if not (200 <= upstream_res.status_code < 300):
        _log_upstream_error(
            provider, upstream_url, upstream_res.status_code, upstream_res.text, upstream_key
        )
        status_out, code_out, msg_out = _map_upstream_status(upstream_res.status_code)
        await _release_with_error_async(
            key_id,
            requested_model,
            status_out,
            f"Upstream HTTP {upstream_res.status_code}: {msg_out}",
        )
        return _error_response(status_out, code_out, msg_out)

    try:
        raw_response = upstream_res.json()
    except ValueError:
        await _release_with_error_async(
            key_id, requested_model, 502, "Upstream returned invalid JSON."
        )
        return _error_response(502, "upstream_invalid_response", "Upstream returned invalid JSON.")

    if not isinstance(raw_response, dict):
        await _release_with_error_async(
            key_id, requested_model, 502, "Upstream returned unexpected payload."
        )
        return _error_response(
            502, "upstream_invalid_response", "Upstream returned unexpected payload."
        )

    if upstream_protocol == "gemini":
        openai_resp, input_tokens, output_tokens = _gemini_resp_to_openai(
            raw_response, requested_model
        )
        explicit_cost = None
        final_body = (
            openai_resp
            if caller_protocol == "openai"
            else _openai_resp_to_anthropic(openai_resp, requested_model)
        )
    elif upstream_protocol == "anthropic":
        usage = raw_response.get("usage") or {}
        input_tokens, output_tokens = _extract_anthropic_tokens(usage)
        explicit_cost = _extract_usage_cost(usage)
        final_body = (
            dict(raw_response)
            if caller_protocol == "anthropic"
            else _anthropic_resp_to_openai(raw_response, requested_model, input_tokens, output_tokens)
        )
    else:
        usage = raw_response.get("usage") or {}
        input_tokens = max(0, int(usage.get("prompt_tokens") or 0))
        output_tokens = max(0, int(usage.get("completion_tokens") or 0))
        explicit_cost = _extract_usage_cost(usage)
        final_body = (
            dict(raw_response)
            if caller_protocol == "openai"
            else _openai_resp_to_anthropic(raw_response, requested_model)
        )

    final_body["model"] = requested_model
    await _add_spend_async(
        key_id,
        requested_model,
        input_tokens,
        output_tokens,
        explicit_cost_usd=explicit_cost,
        app=request.app,
    )
    return JSONResponse(status_code=200, content=final_body)


@router.get("/v1/models")
async def list_burner_models(request: Request) -> JSONResponse:
    """OpenAI-compatible /v1/models listing allowed models for a valid Burner Key."""
    burner_key = _extract_burner_key(request)
    if not burner_key:
        return _error_response(401, "authentication_error", "Missing burner API key.")

    models, err_msg = await asyncio.to_thread(lookup_allowed_models, burner_key)
    if err_msg is not None or models is None:
        return _error_response(401, "authentication_error", err_msg or "Invalid burner API key.")

    return JSONResponse(
        status_code=200,
        content={
            "object": "list",
            "data": [
                {
                    "id": m,
                    "object": "model",
                    "created": 1700000000,
                    "owned_by": "burner-key",
                }
                for m in models
            ],
        },
    )


@router.post("/v1/images/generations")
async def proxy_openai_images_generations(request: Request) -> Response:
    """OpenAI-compatible /v1/images/generations passthrough with budget & request limits."""
    try:
        body: dict[str, Any] = await request.json()
    except (ValueError, UnicodeDecodeError):
        return _error_response(400, "invalid_request_error", "Request body must be valid JSON.")

    if not isinstance(body, dict):
        return _error_response(400, "invalid_request_error", "Request body must be a JSON object.")

    requested_model = str(body.get("model") or "dall-e-2").strip() or "dall-e-2"
    burner_key = _extract_burner_key(request)
    key_id, err_status, err_msg, retry_after = await asyncio.to_thread(
        check_key_detailed, burner_key, requested_model
    )
    if err_status is not None or key_id is None:
        if err_status == 402:
            err_code = (
                "request_limit_exceeded"
                if "request limit" in (err_msg or "").lower()
                else "budget_exceeded"
            )
        else:
            err_code = {
                401: "authentication_error",
                403: "permission_error",
                429: "rate_limit_exceeded",
            }.get(err_status or 401, "burner_key_error")
        err_headers = (
            {"Retry-After": str(retry_after)}
            if err_status == 429 and retry_after is not None
            else None
        )
        return _error_response(
            err_status or 401, err_code, err_msg or "Access denied.", headers=err_headers
        )

    target = await asyncio.to_thread(get_upstream_target, key_id)
    provider = target["provider"]
    upstream_protocol = target["protocol"]
    base_url = target["base_url"]
    upstream_key = target["api_key"]

    if not upstream_key and provider != "custom":
        await _release_async(key_id)
        return _error_response(500, "configuration_error", "Upstream master key is not configured.")

    if upstream_protocol in ("anthropic", "gemini"):
        msg = "Image generation is not supported on Anthropic/Gemini-only vaults."
        await _release_with_error_async(key_id, requested_model, 400, msg)
        return _error_response(400, "unsupported_endpoint", msg)

    upstream_url = _build_openai_images_url(base_url, provider)
    headers = {
        "Authorization": f"Bearer {upstream_key}",
        "content-type": "application/json",
    }
    client, owns_client = _get_http_client(request)

    try:
        upstream_res = await client.post(upstream_url, headers=headers, json=body)
    except httpx.HTTPError as exc:
        await _close_owned_client(client, owns_client)
        log_msg = (
            "Upstream request timed out."
            if isinstance(exc, httpx.TimeoutException)
            else "Upstream provider is unreachable."
        )
        await _release_with_error_async(key_id, requested_model, 502, log_msg)
        return _error_response(502, "upstream_unreachable", "Upstream provider is unreachable.")

    await _close_owned_client(client, owns_client)

    if not (200 <= upstream_res.status_code < 300):
        _log_upstream_error(
            provider, upstream_url, upstream_res.status_code, upstream_res.text, upstream_key
        )
        status_out, code_out, msg_out = _map_upstream_status(upstream_res.status_code)
        await _release_with_error_async(
            key_id,
            requested_model,
            status_out,
            f"Upstream HTTP {upstream_res.status_code}: {msg_out}",
        )
        return _error_response(status_out, code_out, msg_out)

    try:
        raw_response = upstream_res.json()
    except ValueError:
        await _release_with_error_async(
            key_id, requested_model, 502, "Upstream returned invalid JSON."
        )
        return _error_response(502, "upstream_invalid_response", "Upstream returned invalid JSON.")

    if not isinstance(raw_response, dict):
        await _release_with_error_async(
            key_id, requested_model, 502, "Upstream returned unexpected payload."
        )
        return _error_response(
            502, "upstream_invalid_response", "Upstream returned unexpected payload."
        )

    usage = raw_response.get("usage") or {}
    explicit_cost = _extract_usage_cost(usage)
    input_tokens = max(0, int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0))
    output_tokens = max(0, int(usage.get("completion_tokens") or usage.get("output_tokens") or 0))
    if explicit_cost is None:
        data_items = raw_response.get("data")
        raw_n = len(data_items) if isinstance(data_items, list) and data_items else body.get("n")
        try:
            count = max(1, int(raw_n or 1))
        except (TypeError, ValueError):
            count = 1
        explicit_cost = calculate_image_cost(
            requested_model,
            count=count,
            quality=str(body.get("quality") or "") or None,
            size=str(body.get("size") or "") or None,
        )

    await _add_spend_async(
        key_id,
        requested_model,
        input_tokens,
        output_tokens,
        explicit_cost_usd=explicit_cost,
        app=request.app,
    )
    return JSONResponse(status_code=200, content=raw_response)


@router.post("/v1/messages")
async def proxy_anthropic_messages(request: Request) -> Response:
    """Experimental Anthropic-compatible /v1/messages non-streaming proxy endpoint."""
    return await _handle_proxy_request(request, caller_protocol="anthropic")


@router.post("/v1/chat/completions")
async def proxy_openai_chat_completions(request: Request) -> Response:
    """OpenAI-compatible /v1/chat/completions proxy endpoint with real SSE passthrough."""
    return await _handle_proxy_request(request, caller_protocol="openai")
