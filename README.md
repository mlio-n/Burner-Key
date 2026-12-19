<p align="center">
  <img src="docs/banner.svg" alt="Burner Key — Virtual Credit Cards for Your AI API Keys" width="100%" />
</p>

[![CI](https://github.com/mlio-n/Burner-Key/actions/workflows/ci.yml/badge.svg)](https://github.com/mlio-n/Burner-Key/actions/workflows/ci.yml)

# 🔥 Burner Key — AI BYOK Reverse Proxy & Control Panel

> **What does it do in one sentence?**  
> Instead of handing your real AI API keys (**OpenAI, OpenRouter, Anthropic Claude, Google Gemini, Groq, DeepSeek, or Ollama**) to third-party BYOK (Bring Your Own Key) apps, Burner Key mints temporary `brk_live_...` keys with **budget caps, request limits, TTL expiry, model allowlists, and a one-click Kill Switch**, routing all traffic through a single Zero-Ops Python/SQLite reverse proxy.

---

## Key Features

- **Zero-Ops Single-Process Architecture:** No Postgres or Redis required — FastAPI + SQLite (WAL mode + `BEGIN IMMEDIATE` atomic reservations) + a shared `httpx.AsyncClient` connection pool.
- **Real SSE Passthrough:** Streams `stream: true` requests on `/v1/chat/completions` without buffering, monitors `Kill Switch` and TTL expiry mid-stream, and tracks costs via `stream_options.include_usage`.
- **Fernet-Encrypted Master Key Vault:** Real upstream provider keys are encrypted at rest with `BURNER_ENCRYPTION_KEY` in SQLite and never leave the server.
- **Admin Authentication:** All `/admin/*` endpoints are protected with `BURNER_ADMIN_SECRET` via `HttpOnly` + `SameSite=Lax` session cookies (web UI login) or `Authorization: Bearer` headers, complete with per-IP login rate limiting and CSRF origin checks.
- **SDK-Friendly HTTP `402` Budget & Request Limits:** Returns **`402 Payment Required`** (`budget_exceeded` / `request_limit_exceeded`) instead of `429` when a key hits its budget or `max_requests` cap, preventing OpenAI/JS SDKs from entering automatic retry loops.
- **Exact `usage.cost` & Image Generation Support:** When an upstream returns `usage.cost` (e.g., OpenRouter), Burner Key bills that exact amount instead of a token estimate. `/v1/images/generations` is also supported as a passthrough endpoint under the same budget and request-limit shield.
- **SHA-256 Hashed Burner Keys:** `burner_keys.api_key` values are stored as SHA-256 digests in SQLite (legacy plaintext rows are automatically and idempotently hashed on startup). In the browser, raw keys stay in `sessionStorage` and are cleared on logout.
- **Project Tagging, Cost Analytics & CSV Export:** Tag keys with `project_tag` and `owner_email`; query per-project spend, request counts, and active/revoked key totals via `GET /admin/analytics/projects`, or export formula-injection-safe logs via `GET /admin/export/csv`.
- **Background Budget Alerts (80% & 100%):** When `BURNER_ALERT_WEBHOOK_URL` is configured, crossing 80% or 100% spend dispatches a non-blocking Discord/Slack-compatible webhook in the background, deduplicated per key (`alert_80_sent`, `alert_100_sent`). Webhook failures never affect proxy latency or responses.
- **Offline Open-Core Licensing Contract:** `backend/licensing.py` verifies Ed25519-signed licenses completely offline (zero phone-home) and exposes `plan` (default `"community"`) via `/admin/auth/me`. Zero Community features are locked or paywalled.
- **Ready-to-Copy BYOK Configs & Model Allowlist:** Configure `allowed_models` directly in the UI and copy ready-made snippets for `Cursor / Cline`, `Python`, `OpenRouter / JS`, and `curl` in one click.
- **Redacted Errors & Live Log Visibility:** Upstream `4xx/5xx`, timeout, and network errors are returned cleanly without leaking internal URLs or secrets and recorded immediately in `request_logs` for the live dashboard.
- **Zero-Build Frontend:** Dark-first Vanilla JS + CSS control panel with a built-in `/v1/chat/completions` third-party app simulator.

---

## System Architecture

```text
┌──────────────────────────────────────────────────────────────────┐
│  BYOK App (Cursor / Cline / OpenAI SDK) or Built-in Simulator    │
│  POST /v1/chat/completions   (Authorization: Bearer brk_live_..) │
│  POST /v1/images/generations (Authorization: Bearer brk_live_..) │
│  GET  /v1/models             (Authorization: Bearer brk_live_..) │
└───────────────────────────────┬──────────────────────────────────┘
                                ▼
┌──────────────────────────────────────────────────────────────────┐
│            Burner Key Reverse Proxy & Admin Panel (:8000)        │
│                                                                  │
│  * Admin UI Auth: /admin/auth/login -> HttpOnly Session Cookie   │
│  * Proxy Guards (SQLite BEGIN IMMEDIATE atomic lock):            │
│      1. Key active & valid (SHA-256)? -> No:  401                │
│      2. TTL expired?                  -> Yes: 401                │
│      3. Model in allowlist?           -> No:  403                │
│      4. Budget or max_requests hit?   -> Yes: 402                │
│                                                                  │
│  [Vault] Decrypt Master Key -> Real SSE / JSON passthrough       │
│  [Meter] Bill usage.cost / tokens -> Log redacted errors (502)   │
│  [Alert] Non-blocking 80% / 100% Discord/Slack webhook task      │
└───────────────────────────────┬──────────────────────────────────┘
                                │
             ┌──────────────────┼──────────────────┐
             ▼                  ▼                  ▼
      Mock AI (:8001)     OpenAI / OpenRouter   Anthropic Claude
      (Free SSE Testing)  Gemini / Groq / DeepSeek (/v1/messages)
```

---

## Supported Providers

| Provider ID | Name | Protocol | Key Prefix |
| :--- | :--- | :--- | :--- |
| `mock` | Mock / Test Server (Free) | Mock | `sk-mock...` (`BURNER_ENABLE_MOCK_VAULT=true`) |
| `openai` | OpenAI | OpenAI | `sk-...`, `sk-proj-...` |
| `openrouter` | OpenRouter | OpenAI-Compatible | `sk-or-v1-...` |
| `anthropic` | Anthropic (Claude) | Anthropic | `sk-ant-...` |
| `gemini` | Google Gemini | OpenAI-Compatible | `AIza...` |
| `groq` | Groq | OpenAI-Compatible | `gsk_...` |
| `deepseek` | DeepSeek | OpenAI-Compatible | `sk-...` |
| `custom` | Custom (Ollama / Local LLM) | OpenAI-Compatible | Optional |

> **Note:** `/v1/chat/completions` supports real SSE streaming. `/v1/messages` is an experimental non-streaming endpoint (`stream: true` returns `400 unsupported_stream`).

---

## 2-Minute Quickstart

### 1. Prepare Environment Variables (All Install Methods)

```bash
cp .env.example .env
```

Generate a random `BURNER_ADMIN_SECRET` and a valid Fernet `BURNER_ENCRYPTION_KEY` in one command:

```bash
python -c "import pathlib, secrets; from cryptography.fernet import Fernet; p = pathlib.Path('.env'); t = p.read_text(encoding='utf-8'); t = t.replace('change-me-to-a-long-random-secret', secrets.token_urlsafe(24)); t = t.replace('BURNER_ENCRYPTION_KEY=\n', f'BURNER_ENCRYPTION_KEY={Fernet.generate_key().decode()}\n'); p.write_text(t, encoding='utf-8'); print('Ready! Admin secret (.env):', [l for l in t.splitlines() if l.startswith('BURNER_ADMIN_SECRET=')][0])"
```

> **Note:** The app fails fast on startup if `BURNER_ADMIN_SECRET` or `BURNER_ENCRYPTION_KEY` is missing or invalid. Wildcard `*` is forbidden in `BURNER_CORS_ORIGINS`.

---

### Option A — Docker Compose (Recommended, Single Command)

The SQLite database is persisted in the `burner_data` Docker volume at `/data/burner_keys.db`:

```bash
docker compose up -d --build
```

- **UI & Proxy:** `http://127.0.0.1:8000`
- **Health Check:** `http://127.0.0.1:8000/health`
- **Stop:** `docker compose down` (data persists in volume)
- **Logs:** `docker compose logs -f burner-key`

---

### Option B — One-Click Local Start (Includes Mock AI)

- **Windows:** Double-click `start.bat`.
- **macOS:** Double-click `start.command`.
- **Linux / macOS Terminal:** `./start.sh`

These scripts set up `backend/.venv`, auto-create `.env` if missing (`BURNER_ENABLE_MOCK_VAULT=true`), and launch both Mock AI (`:8001`) and Burner Key Proxy & UI (`:8000`).

---

### Option C — Manual Python Setup

```bash
python -m venv backend/.venv
# Windows: backend\.venv\Scripts\pip install -r backend/requirements.txt
# macOS/Linux: backend/.venv/bin/pip install -r backend/requirements.txt

# Terminal 1 (Optional Mock AI :8001):
backend/.venv/bin/python backend/mock_upstream.py

# Terminal 2 (Burner Key Proxy & UI :8000):
backend/.venv/bin/python backend/main.py
```

---

## Admin Authentication Flow

1. Open `http://127.0.0.1:8000` to see the **Admin Login** screen.
2. Enter your `BURNER_ADMIN_SECRET` from `.env` (`POST /admin/auth/login`).
3. The server sets an `HttpOnly` + `SameSite=Lax` cookie (`burner_admin_session`); the frontend sends all `/admin/*` requests with `credentials: "include"`.
4. After login, the dashboard fetches `GET /admin/auth/me` to read `{ authenticated, role, public_url, plan }`. (`/health` remains minimal and never leaks `public_url`.)
5. Any `401` on `/admin/*` stops polling and returns to the login gate. Clicking logout calls `POST /admin/auth/logout` and clears session keys from `sessionStorage`.

For CLI scripts and automation, pass `Authorization: Bearer <BURNER_ADMIN_SECRET>`:

```bash
curl -H "Authorization: Bearer $BURNER_ADMIN_SECRET" http://127.0.0.1:8000/admin/keys
```

---

## Real SSE Streaming & BYOK Examples

### 1. Add an OpenRouter Master Key & Mint a Burner Key

You can do this from the UI (**New Key -> Live -> OpenRouter**) or via the API:

```bash
# 1) Store an OpenRouter Master Key in the encrypted vault
curl -X POST http://127.0.0.1:8000/admin/master-keys \
  -H "Authorization: Bearer $BURNER_ADMIN_SECRET" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "OpenRouter Prod",
    "provider": "openrouter",
    "api_key": "sk-or-v1-YOUR_REAL_KEY"
  }'

# 2) Mint a $0.25, 60-minute, 100-request Burner Key (raw api_key is returned once)
curl -X POST http://127.0.0.1:8000/admin/keys \
  -H "Authorization: Bearer $BURNER_ADMIN_SECRET" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Cursor Session",
    "project_tag": "banana-studio",
    "owner_email": "dev@team.com",
    "master_key_id": 1,
    "budget_limit_usd": 0.25,
    "ttl_minutes": 60,
    "max_requests": 100,
    "allowed_models": ["openai/gpt-4o-mini", "anthropic/claude-3.5-sonnet"]
  }'
```

### 2. Real SSE Streaming with `curl`

```bash
curl -N http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer brk_live_BURNER_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "openai/gpt-4o-mini",
    "stream": true,
    "messages": [{"role": "user", "content": "Introduce yourself in one sentence."}]
  }'
```

### 3. OpenAI Python SDK / Cursor / Cline

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8000/v1",
    api_key="brk_live_BURNER_KEY",
)

stream = client.chat.completions.create(
    model="gpt-4o-mini",  # or "openai/gpt-4o-mini" for OpenRouter
    messages=[{"role": "user", "content": "Summarize my code."}],
    stream=True,
)

for chunk in stream:
    delta = chunk.choices[0].delta.content if chunk.choices else None
    if delta:
        print(delta, end="", flush=True)
```

---

## Standard Error Format & HTTP Status Codes

All API and proxy errors return the same redacted JSON envelope:

```json
{
  "error": {
    "code": "budget_exceeded",
    "message": "Burner key budget limit exceeded."
  }
}
```

| HTTP | `error.code` | Meaning |
| :--- | :--- | :--- |
| `400` | `invalid_request_error` / `unsupported_stream` / `bad_request` | Malformed payload or unsupported streaming endpoint |
| `401` | `authentication_error` | Missing, invalid, revoked, or expired key |
| `402` | `budget_exceeded` / `request_limit_exceeded` | Burner key budget or `max_requests` cap reached (`402` prevents SDK `429` retry storms) |
| `403` | `permission_error` / `forbidden` | Model not in key allowlist or CSRF origin rejected |
| `404` | `model_not_found` / `not_found` | Requested model or resource not found |
| `429` | `upstream_rate_limit` / `rate_limit_exceeded` | Upstream provider rate limit or admin login rate limit |
| `502` | `upstream_unreachable` / `upstream_auth_error` / `upstream_error` | Upstream network, timeout, auth, or server failure (logged, redacted) |

---

## HTTP API Reference

| Method & Path | Auth | Description |
| :--- | :--- | :--- |
| `GET /health` | Public | Minimal health check (`{"status": "ok", "version": "..."}`) |
| `POST /admin/auth/login` | Public (Rate-Limited) | Authenticates with `BURNER_ADMIN_SECRET` and sets session cookie |
| `POST /admin/auth/logout` | Admin | Clears admin session cookie |
| `GET /admin/auth/me` | Admin | Verifies session and returns `public_url` and `plan` |
| `GET /admin/analytics/projects` | Admin | Per-project spend, request count, and active/revoked key summary |
| `GET /admin/export/csv` | Admin | Exports logs and spend as formula-injection-safe CSV (`?project_tag=`) |
| `GET /admin/providers` | Admin | Supported providers and preset model lists |
| `GET /admin/models` | Admin | Supported models (`?provider=...`) |
| `POST /admin/master-keys` | Admin | Encrypts and stores an upstream Master API Key |
| `GET /admin/master-keys` | Admin | Lists stored Master Keys with masked previews |
| `DELETE /admin/master-keys/{id}` | Admin | Deletes an unused Master Key |
| `POST /admin/keys` | Admin | Mints a new Burner Key (`api_key` returned once, stored as SHA-256) |
| `GET /admin/keys` | Admin | Lists all Burner Keys with live status, spend, tags, and limits |
| `POST /admin/keys/{id}/revoke` | Admin | **Kill Switch:** Immediately revokes a Burner Key |
| `GET /admin/logs` | Admin | Recent proxy requests, `401/402/403` blocks, and upstream errors |
| `GET /v1/models` | Burner Key | Allowed models for the caller's Burner Key |
| `POST /v1/chat/completions` | Burner Key | OpenAI-compatible proxy (real SSE passthrough + `usage.cost`) |
| `POST /v1/images/generations` | Burner Key | OpenAI-compatible image generation passthrough with budget tracking |
| `POST /v1/messages` | Burner Key | Experimental Anthropic-compatible non-streaming proxy |

### Optional Environment Variables

| Variable | Description |
| :--- | :--- |
| `BURNER_ALERT_WEBHOOK_URL` | Discord/Slack-compatible webhook URL for 80% and 100% budget alerts |
| `BURNER_LICENSE_KEY` | Offline Ed25519 license token for future enterprise add-ons (default: `community`) |
| `BURNER_LICENSE_PUBLIC_KEY` | Optional Ed25519 public key override (base64url, 32 bytes) |

---

## Testing & Linting

```bash
# Install dev dependencies
pip install -r backend/requirements-dev.txt

# Run the full test suite
pytest -v

# Run linter
ruff check backend tests
```

---

## Project Structure

```text
Burner-Key/
├── backend/
│   ├── main.py               # FastAPI entrypoint, lifespan httpx pool, background task cleanup
│   ├── config.py             # Fail-fast environment validation (BURNER_*)
│   ├── auth.py               # Admin cookie/Bearer auth, rate limiter, CSRF checks
│   ├── keys.py               # SQLite WAL, Fernet vault, SHA-256 keys, reservations, /admin/*
│   ├── proxy.py              # /v1/chat/completions SSE, /v1/images/generations, usage.cost, logging
│   ├── pricing.py            # Provider catalog, token & image cost calculators
│   ├── alerts.py             # Non-blocking 80% / 100% Discord/Slack budget webhooks
│   ├── licensing.py          # Offline Ed25519 Open-Core license verifier (zero phone-home)
│   ├── mock_upstream.py      # Free local SSE & image mock upstream server (:8001)
│   ├── requirements.txt      # Runtime dependencies
│   └── requirements-dev.txt  # Dev dependencies (pytest, ruff)
├── frontend/
│   ├── assets/               # SVG icon and horizontal wordmark logo
│   ├── favicon.svg           # Browser tab SVG favicon
│   ├── index.html            # App shell, Admin Login gate, topbar
│   ├── api.js                # /admin/* credentials: "include" client + /v1/chat/completions
│   ├── dashboard.js          # Auth, KPIs, Project Summary, CSV export, BYOK tabs, Kill Switch
│   ├── simulator.js          # Built-in 3rd-party BYOK simulator (401 & 402 scenarios)
│   ├── layout.js             # Dark/light theme toggle and magnetic-snap panel resizers
│   └── styles.css            # Minimalist dark-first developer UI theme
├── docs/
│   └── banner.svg            # GitHub README hero banner (1280x400)
├── tests/
│   ├── test_auth_and_config.py
│   ├── test_proxy_engine.py
│   └── test_phase3_team_alerts_licensing.py
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── .env.example
├── pyproject.toml
├── start.bat / start.sh / start.command
└── README.md
```

---

## Security Note

Never commit real API keys, `.env`, `*.key`, or `*.db` files (all are excluded via `.gitignore`).
