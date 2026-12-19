"""Mock AI upstream server supporting OpenAI SSE streaming and non-streaming responses."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

app = FastAPI(title="Burner Key Mock Upstream (OpenAI & Anthropic)", version="0.1.0")

_DEFAULT_ANTHROPIC_MODEL = "claude-haiku-5-5"
_DEFAULT_OPENAI_MODEL = "gpt-4o-mini"


def _stream_delay_seconds() -> float:
    raw = (os.getenv("BURNER_MOCK_STREAM_DELAY_MS") or "20").strip()
    try:
        ms = max(0.0, float(raw))
    except ValueError:
        ms = 20.0
    return ms / 1000.0


def _extract_last_user_text(messages: list[dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "user":
            content = msg.get("content", "")
            if isinstance(content, list):
                return " ".join(
                    str(part.get("text", "")) for part in content if isinstance(part, dict)
                )
            return str(content)
    return ""


def _estimate_tokens(text: str, minimum: int = 16) -> int:
    return max(minimum, math.ceil(len(text) / 4))


@app.get("/health")
def health() -> dict[str, str]:
    """Return mock server health."""
    return {"status": "ok", "service": "mock_ai_upstream"}


@app.post("/v1/messages")
async def mock_anthropic_messages(request: Request) -> JSONResponse:
    """Return a deterministic Anthropic /v1/messages response."""
    body: dict[str, Any] = await request.json()
    model = str(body.get("model") or _DEFAULT_ANTHROPIC_MODEL)
    messages = body.get("messages") or []

    last_user_text = _extract_last_user_text(messages)
    preview = last_user_text[:100] + ("..." if len(last_user_text) > 100 else "")
    reply_text = (
        f"[Mock Upstream • {model}] Request reached proxy safely. "
        f'Prompt summary: "{preview or "Empty message"}"'
    )
    input_tokens = _estimate_tokens(last_user_text, minimum=120)
    output_tokens = _estimate_tokens(reply_text, minimum=64)

    return JSONResponse(
        status_code=200,
        content={
            "id": f"msg_mock_{uuid.uuid4().hex[:16]}",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": reply_text}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            },
        },
    )


@app.post("/v1/chat/completions")
async def mock_openai_chat_completions(request: Request) -> Response:
    """Return OpenAI-compatible JSON or real SSE chunks for /v1/chat/completions."""
    body: dict[str, Any] = await request.json()
    model = str(body.get("model") or _DEFAULT_OPENAI_MODEL)
    messages = body.get("messages") or []
    want_stream = body.get("stream") is True
    stream_opts = body.get("stream_options")
    include_usage = isinstance(stream_opts, dict) and bool(stream_opts.get("include_usage"))

    last_user_text = _extract_last_user_text(messages)
    preview = last_user_text[:100] + ("..." if len(last_user_text) > 100 else "")
    reply_text = (
        f"[Mock Upstream • {model}] OpenAI request processed via proxy. "
        f'Prompt summary: "{preview or "Empty message"}"'
    )
    prompt_tokens = _estimate_tokens(last_user_text, minimum=100)
    completion_tokens = _estimate_tokens(reply_text, minimum=64)

    if not want_stream:
        return JSONResponse(
            status_code=200,
            content={
                "id": f"chatcmpl-mock-{uuid.uuid4().hex[:12]}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": reply_text},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            },
        )

    chunk_id = f"chatcmpl-mock-{uuid.uuid4().hex[:12]}"
    created = int(time.time())
    delay = _stream_delay_seconds()
    pieces = re.findall(r"\S+\s*|\s+", reply_text)

    async def _stream_events() -> AsyncIterator[str]:
        base = {
            "id": chunk_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
        }
        yield (
            f"data: {json.dumps({**base, 'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': ''}, 'finish_reason': None}]})}\n\n"
        )
        for piece in pieces:
            if delay > 0:
                await asyncio.sleep(delay)
            yield (
                f"data: {json.dumps({**base, 'choices': [{'index': 0, 'delta': {'content': piece}, 'finish_reason': None}]})}\n\n"
            )
        yield (
            f"data: {json.dumps({**base, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]})}\n\n"
        )
        if include_usage:
            yield (
                f"data: {json.dumps({**base, 'choices': [], 'usage': {'prompt_tokens': prompt_tokens, 'completion_tokens': completion_tokens, 'total_tokens': prompt_tokens + completion_tokens}})}\n\n"
            )
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        _stream_events(),
        status_code=200,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/v1/images/generations")
async def mock_openai_images_generations(request: Request) -> JSONResponse:
    """Return a deterministic OpenAI-compatible image generation response."""
    body: dict[str, Any] = await request.json()
    prompt = str(body.get("prompt") or "").strip()
    try:
        raw_n = int(body.get("n") or 1)
    except (TypeError, ValueError):
        raw_n = 1
    count = max(1, min(4, raw_n))
    revised = prompt[:100]
    return JSONResponse(
        status_code=200,
        content={
            "created": int(time.time()),
            "data": [
                {
                    "url": "https://mock.burner.local/generated.png",
                    "revised_prompt": revised,
                }
                for _ in range(count)
            ],
        },
    )


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("MOCK_UPSTREAM_PORT") or os.getenv("FAKE_CLAUDE_PORT", "8001"))
    uvicorn.run("mock_upstream:app", host="127.0.0.1", port=port, reload=False)
