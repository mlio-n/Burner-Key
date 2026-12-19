<p align="center">
  <img src="docs/banner.svg" alt="Burner Key — Virtual Credit Cards for Your AI API Keys" width="100%" />
</p>

# 🔥 Burner Key — AI BYOK Reverse Proxy & Kontrol Paneli

> **Tek cümleyle ne yapar?**  
> 3. parti BYOK (Bring Your Own Key) uygulamalarına gerçek AI API anahtarınızı (**OpenAI, OpenRouter, Anthropic Claude, Google Gemini, Groq, DeepSeek veya Ollama**) vermek yerine; **bütçe limitli, süreli (TTL), izinli model kısıtlı ve tek tıkla yakılabilen (Kill Switch)** geçici `brk_live_...` anahtarları üretir ve tüm trafiği tek bir Zero-Ops Python/SQLite reverse proxy üzerinden geçirir.

---

## ✨ Öne Çıkan Özellikler

- **Zero-Ops Tek Süreç Mimari:** Postgres/Redis gerekmez; FastAPI + SQLite (WAL + `BEGIN IMMEDIATE` atomik rezervasyon) + paylaşılan `httpx.AsyncClient` bağlantı havuzu.
- **Gerçek SSE Passthrough:** `/v1/chat/completions` için `stream: true` isteklerini tamponlamadan anlık aktarır, akış sırasında `Kill Switch` / TTL dolumunu izler ve `stream_options.include_usage` ile maliyet hesaplar.
- **Fernet Şifreli Master Key Kasası:** Gerçek sağlayıcı anahtarlarınız `BURNER_ENCRYPTION_KEY` ile şifrelenerek SQLite'ta saklanır, istemcilere asla gönderilmez.
- **Admin Kimlik Doğrulama:** Tüm `/admin/*` uçları `BURNER_ADMIN_SECRET` tabanlı `HttpOnly` + `SameSite=Lax` oturum çerezi (arayüzden giriş) veya `Authorization: Bearer` başlığı ile korunur; IP bazlı login rate-limiting ve CSRF origin kontrolü içerir.
- **SDK Dostu HTTP `402` Bütçe & İstek Limiti:** Bütçe veya anahtar başına `max_requests` limiti dolduğunda `429` yerine **`402 Payment Required`** (`budget_exceeded` / `request_limit_exceeded`) döner; böylece OpenAI/JS SDK'ları otomatik retry döngüsüne girmez.
- **Gerçek `usage.cost` & Görsel Endpoint Desteği:** Upstream yanıtında `usage.cost` (ör. OpenRouter) varsa token tahmini yerine doğrudan bu gerçek maliyet düşülür. `/v1/images/generations` ucu da bütçe/istek kalkanı altında passthrough olarak çalışır.
- **SHA-256 Hash'li Burner Key Güvenliği:** Veritabanında `burner_keys.api_key` düz metin yerine SHA-256 hash olarak saklanır (eski düz metin satırları açılışta otomatik ve idempotent olarak hash'lenir). Tarayıcıda ham anahtarlar `localStorage` yerine `sessionStorage`'da tutulur ve çıkışta silinir.
- **Proje Etiketleme, Maliyet Özeti & CSV Dışa Aktarma:** Anahtarlara `project_tag` ve `owner_email` eklenebilir; `GET /admin/analytics/projects` proje bazlı harcama/istek/durum özetini, `GET /admin/export/csv` ise formül enjeksiyonu korumalı CSV çıktısını döner.
- **Arka Plan Bütçe Uyarıları (%80 / %100):** `BURNER_ALERT_WEBHOOK_URL` tanımlıysa eşik aşımlarında Discord/Slack uyumlu bildirim non-blocking arka plan görevi olarak gönderilir ve anahtar bazında tekilleştirilir (`alert_80_sent`, `alert_100_sent`). Webhook hatası proxy yanıtını etkilemez.
- **Çevrimdışı Open-Core Lisans Sözleşmesi:** `backend/licensing.py` Ed25519 imzalı lisansları sıfır ağ çağrısıyla doğrular ve `/admin/auth/me` yanıtında `plan` bilgisini (varsayılan `"community"`) döndürür. Hiçbir Community özelliği kısıtlanmaz.
- **Hazır BYOK Konfigürasyon & Model Allowlist:** Kontrol panelinde `allowed_models` seçici ve yeni anahtar için tek tıkla kopyalanabilir `Cursor / Cline`, `Python`, `OpenRouter / JS`, `curl` sekmeleri yer alır.
- **Sansürlenmiş Hata & Canlı Log Görünürlüğü:** Upstream `4xx/5xx`, timeout ve ağ hataları iç URL veya anahtar sızdırmadan istemciye döndürülür ve anında `request_logs` tablosuna (canlı panele) kaydedilir.
- **Build Adımı Olmayan Arayüz:** Koyu tema öncelikli Vanilla JS + CSS kontrol paneli ve gömülü `/v1/chat/completions` simülatörü.

---

## 🏗️ Sistem Mimarisi

```text
┌──────────────────────────────────────────────────────────────────┐
│  BYOK Uygulaması (Cursor / Cline / OpenAI SDK) veya Simülatör    │
│  POST /v1/chat/completions  (Authorization: Bearer brk_live_...) │
│  GET  /v1/models            (Authorization: Bearer brk_live_...) │
└───────────────────────────────┬──────────────────────────────────┘
                                ▼
┌──────────────────────────────────────────────────────────────────┐
│            Burner Key Reverse Proxy & Admin Panel (:8000)        │
│                                                                  │
│  • Admin UI Auth: /admin/auth/login -> HttpOnly Session Cookie   │
│  • Proxy Kontrolleri (SQLite BEGIN IMMEDIATE atomik kilit):      │
│      1. Anahtar aktif & geçerli mi? ──▶ Hayır: 401               │
│      2. Süre (TTL) dolmuş mu?       ──▶ Evet:  401               │
│      3. Model izinli listede mi?    ──▶ Hayır: 403               │
│      4. Bütçe / rezervasyon dolu mu?──▶ Evet:  402               │
│                                                                  │
│  🔐 Master Key çözülür ──▶ Gerçek SSE / JSON passthrough         │
│  💰 Token usage ile maliyet düşülür, hatalar request_logs'a      │
│     sansürlenerek yazılır (400 / 404 / 429 / 502)                │
└───────────────────────────────┬──────────────────────────────────┘
                                │
             ┌──────────────────┼──────────────────┐
             ▼                  ▼                  ▼
      Mock AI (:8001)     OpenAI / OpenRouter   Anthropic Claude
      (Ücretsiz SSE Test) Gemini / Groq / DeepSeek (/v1/messages)
```

---

## 🌐 Desteklenen Sağlayıcılar

| Sağlayıcı ID | İsim | Protokol | Anahtar Öneki |
| :--- | :--- | :--- | :--- |
| `mock` | Mock / Test Sunucusu (Ücretsiz) | Mock | `sk-mock...` (`BURNER_ENABLE_MOCK_VAULT=true`) |
| `openai` | OpenAI | OpenAI | `sk-...`, `sk-proj-...` |
| `openrouter` | OpenRouter | OpenAI Uyumlu | `sk-or-v1-...` |
| `anthropic` | Anthropic (Claude) | Anthropic | `sk-ant-...` |
| `gemini` | Google Gemini | OpenAI Uyumlu | `AIza...` |
| `groq` | Groq | OpenAI Uyumlu | `gsk_...` |
| `deepseek` | DeepSeek | OpenAI Uyumlu | `sk-...` |
| `custom` | Özel (Ollama / Yerel LLM) | OpenAI Uyumlu | İsteğe bağlı |

> **Not:** `/v1/chat/completions` gerçek SSE streaming destekler. `/v1/messages` deneysel non-streaming uç noktasıdır (`stream: true` isteği `400 unsupported_stream` döner).

---

## ⚡ 2 Dakikada Kurulum ve Çalıştırma

### 1. Ortam Değişkenlerini Hazırlayın (Tüm Yöntemler İçin)

```bash
cp .env.example .env
```

Ardından tek komutla rastgele `BURNER_ADMIN_SECRET` ve geçerli bir `BURNER_ENCRYPTION_KEY` (Fernet) üretip `.env` dosyanıza yazın:

```bash
python -c "import pathlib, secrets; from cryptography.fernet import Fernet; p = pathlib.Path('.env'); t = p.read_text(encoding='utf-8'); t = t.replace('change-me-to-a-long-random-secret', secrets.token_urlsafe(24)); t = t.replace('BURNER_ENCRYPTION_KEY=\n', f'BURNER_ENCRYPTION_KEY={Fernet.generate_key().decode()}\n'); p.write_text(t, encoding='utf-8'); print('Hazir! Admin secret (.env):', [l for l in t.splitlines() if l.startswith('BURNER_ADMIN_SECRET=')][0])"
```

> **İpucu:** `BURNER_ADMIN_SECRET` ve `BURNER_ENCRYPTION_KEY` boş veya geçersizse uygulama **fail-fast** olarak başlamayı reddeder. `BURNER_CORS_ORIGINS` içinde `*` kullanımı güvenlik nedeniyle yasaktır.

---

### Seçenek A — Docker Compose (Önerilen, Tek Komut)

SQLite veritabanı `burner_data` Docker volume'u ile `/data/burner_keys.db` konumunda kalıcı olarak saklanır:

```bash
docker compose up -d --build
```

- **Arayüz & Proxy:** `http://127.0.0.1:8000`
- **Sağlık Kontrolü:** `http://127.0.0.1:8000/health`
- **Durdurma:** `docker compose down` (veriler volume'da korunur)
- **Logları İzleme:** `docker compose logs -f burner-key`

---

### Seçenek B — Tek Tıkla Yerel Başlatma (Mock AI Dahil)

- **Windows:** `start.bat` dosyasına çift tıklayın.
- **macOS:** `start.command` dosyasına çift tıklayın.
- **Linux / macOS Terminal:** `./start.sh`

Bu betikler `backend/.venv` kurulumunu yapar, kök `.env` yoksa otomatik oluşturur (`BURNER_ENABLE_MOCK_VAULT=true`), Mock AI (`:8001`) ve Burner Key Proxy (`:8000`) sunucularını başlatır.

---

### Seçenek C — Manuel Python Kurulumu

```bash
python -m venv backend/.venv
# Windows: backend\.venv\Scripts\pip install -r backend/requirements.txt
# macOS/Linux: backend/.venv/bin/pip install -r backend/requirements.txt

# Terminal 1 (Opsiyonel Mock AI :8001):
backend/.venv/bin/python backend/mock_upstream.py

# Terminal 2 (Burner Key Proxy & UI :8000):
backend/.venv/bin/python backend/main.py
```

---

## 🔐 Admin Kimlik Doğrulama Akışı

1. Tarayıcıda `http://127.0.0.1:8000` adresini açtığınızda **Admin Girişi** ekranı görünür.
2. `.env` dosyanızdaki `BURNER_ADMIN_SECRET` değerini girin (`POST /admin/auth/login`).
3. Sunucu `HttpOnly` + `SameSite=Lax` çerezi (`burner_admin_session`) ayarlar; frontend tüm `/admin/*` çağrılarını `credentials: "include"` ile yapar.
4. Oturum açıldığında panel `GET /admin/auth/me` ucundan `{ authenticated, role, public_url }` bilgisini okuyarak kopyalanabilir endpoint adreslerini yapılandırır. (`/health` ucu unauthenticated olduğu için `public_url` sızdırmaz.)
5. Herhangi bir `/admin/*` isteği `401` dönerse arayüz polling'i durdurur ve otomatik olarak giriş ekranına döner. Sağ üstteki çıkış ikonu `POST /admin/auth/logout` çağrısıyla oturumu sonlandırır.

CLI veya otomasyon script'lerinde cookie yerine `Authorization: Bearer <BURNER_ADMIN_SECRET>` başlığını kullanabilirsiniz:

```bash
curl -H "Authorization: Bearer $BURNER_ADMIN_SECRET" http://127.0.0.1:8000/admin/keys
```

---

## 🚀 Gerçek SSE Streaming & BYOK Kullanım Örnekleri

### 1. OpenRouter Master Key Ekleme & Burner Key Üretme

Panelden **Yeni Anahtar → Gerçek → OpenRouter** yolunu izleyebileceğiniz gibi doğrudan API ile de oluşturabilirsiniz:

```bash
# 1) OpenRouter Master Key'i şifreli kasaya ekleyin
curl -X POST http://127.0.0.1:8000/admin/master-keys \
  -H "Authorization: Bearer $BURNER_ADMIN_SECRET" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "OpenRouter Prod",
    "provider": "openrouter",
    "api_key": "sk-or-v1-GERCEK_ANAHTARINIZ"
  }'

# 2) $0.25 bütçeli, 60 dk ömürlü Burner Key üretin (dönen api_key yalnızca 1 kez gösterilir)
curl -X POST http://127.0.0.1:8000/admin/keys \
  -H "Authorization: Bearer $BURNER_ADMIN_SECRET" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Cursor Oturumum",
    "master_key_id": 1,
    "budget_limit_usd": 0.25,
    "ttl_minutes": 60,
    "max_requests": 100,
    "allowed_models": ["openai/gpt-4o-mini", "anthropic/claude-3.5-sonnet"]
  }'
```

### 2. `curl` ile Gerçek SSE Streaming İsteği

```bash
curl -N http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer brk_live_BURNER_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "openai/gpt-4o-mini",
    "stream": true,
    "messages": [{"role": "user", "content": "Merhaba, tek cümlede kendini tanıt."}]
  }'
```

### 3. OpenAI Python SDK / Cursor / Cline ile Kullanım

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8000/v1",
    api_key="brk_live_BURNER_KEY",
)

stream = client.chat.completions.create(
    model="gpt-4o-mini",  # veya OpenRouter için "openai/gpt-4o-mini"
    messages=[{"role": "user", "content": "Kodumu özetle."}],
    stream=True,
)

for chunk in stream:
    delta = chunk.choices[0].delta.content if chunk.choices else None
    if delta:
        print(delta, end="", flush=True)
```

---

## 🚨 Standart Hata Formatı ve HTTP Durum Kodları

Tüm API ve proxy hataları aynı sansürlenmiş JSON zarfını döner:

```json
{
  "error": {
    "code": "budget_exceeded",
    "message": "Burner key budget limit exceeded."
  }
}
```

| HTTP | `error.code` | Anlamı |
| :--- | :--- | :--- |
| `400` | `invalid_request_error` / `unsupported_stream` / `bad_request` | Geçersiz istek veya desteklenmeyen streaming uç noktası |
| `401` | `authentication_error` | Eksik/geçersiz/yakılmış (`revoked`) veya süresi dolmuş (`expired`) anahtar |
| `402` | `budget_exceeded` / `request_limit_exceeded` | Burner Key bütçe veya `max_requests` istek limiti doldu (SDK retry fırtınasını önlemek için `429` yerine `402`) |
| `403` | `permission_error` / `forbidden` | Model bu anahtar için izinli değil veya CSRF origin reddedildi |
| `404` | `model_not_found` / `not_found` | İstenen model veya kaynak bulunamadı |
| `429` | `upstream_rate_limit` / `rate_limit_exceeded` | Upstream sağlayıcı hız limiti veya çok fazla başarısız admin login denemesi |
| `502` | `upstream_unreachable` / `upstream_auth_error` / `upstream_error` | Upstream bağlantı, timeout, kimlik doğrulama veya sunucu hatası (loglanır, sır sızdırmaz) |

---

## 📡 HTTP API Özeti

| Method & Yol | Auth | Açıklama |
| :--- | :--- | :--- |
| `GET /health` | Public | Minimal sağlık kontrolü (`{"status": "ok", "version": "..."}`) |
| `POST /admin/auth/login` | Public (Rate-Limited) | `BURNER_ADMIN_SECRET` ile oturum çerezi açar |
| `POST /admin/auth/logout` | Admin | Oturum çerezini temizler |
| `GET /admin/auth/me` | Admin | Oturumu doğrular, `public_url` ve `plan` bilgisini döndürür |
| `GET /admin/analytics/projects` | Admin | `project_tag` bazlı harcama, istek ve aktif/yakılan anahtar özeti |
| `GET /admin/export/csv` | Admin | Log ve maliyet verilerini CSV injection korumalı dışa aktarır (`?project_tag=`) |
| `GET /admin/providers` | Admin | Desteklenen sağlayıcılar ve varsayılan modeller |
| `GET /admin/models` | Admin | Desteklenen model listesi (`?provider=...`) |
| `POST /admin/master-keys` | Admin | Gerçek API anahtarını Fernet ile şifreleyip kasaya ekler |
| `GET /admin/master-keys` | Admin | Kayıtlı Master Key'leri maskelenmiş listeler |
| `DELETE /admin/master-keys/{id}` | Admin | Bağlı burner key'i olmayan Master Key'i siler |
| `POST /admin/keys` | Admin | Yeni Burner Key üretir (`api_key` tek seferlik döner) |
| `GET /admin/keys` | Admin | Tüm Burner Key'leri canlı durum ve harcamalarıyla listeler |
| `POST /admin/keys/{id}/revoke` | Admin | **Kill Switch:** Anahtarı anında yakar |
| `GET /admin/logs` | Admin | Başarılı istekler, `401/402/403` engellemeler ve upstream hata logları |
| `BURNER_ALERT_WEBHOOK_URL` | Opsiyonel (`.env`) | Discord/Slack webhook URL'i (%80 ve %100 bütçe uyarıları) |
| `BURNER_LICENSE_KEY` | Opsiyonel (`.env`) | Çevrimdışı Ed25519 lisans anahtarı (varsayılan: `community`) |
| `GET /v1/models` | Burner Key | Anahtarın izinli model listesi |
| `POST /v1/chat/completions` | Burner Key | OpenAI uyumlu proxy (gerçek SSE passthrough + `usage.cost` takibi) |
| `POST /v1/images/generations` | Burner Key | OpenAI uyumlu görsel üretimi passthrough (bütçe, `usage.cost` ve görsel fiyatı takibi) |
| `POST /v1/messages` | Burner Key | Deneysel Anthropic uyumlu non-streaming proxy |

---

## 🧪 Test ve Lint

```bash
# Geliştirme bağımlılıklarını yükle
pip install -r backend/requirements-dev.txt

# Tüm testleri çalıştır (auth, config, SSE passthrough, 402 bütçe limiti, upstream error logging)
pytest -v

# Kod kalitesi kontrolü
ruff check backend tests
```

---

## 📂 Klasör Yapısı

```text
Burner-Key/
├── backend/
│   ├── main.py               # FastAPI giriş noktası, lifespan httpx havuzu, hata yakalayıcılar
│   ├── config.py             # Fail-fast ortam doğrulaması (BURNER_*)
│   ├── auth.py               # Admin cookie/Bearer auth, rate limiter, CSRF kontrolü
│   ├── keys.py               # SQLite WAL, Fernet kasa, BEGIN IMMEDIATE rezervasyon, /admin/*
│   ├── proxy.py              # /v1/chat/completions gerçek SSE passthrough, redaction, error logging
│   ├── pricing.py            # Sağlayıcı kataloğu ve token maliyet hesaplayıcı
│   ├── mock_upstream.py      # Ücretsiz gerçek SSE destekli yerel test sunucusu (:8001)
│   ├── requirements.txt      # Çalışma zamanı bağımlılıkları
│   └── requirements-dev.txt  # Test ve lint bağımlılıkları (pytest, ruff)
├── frontend/
│   ├── index.html            # Ana kabuk, Admin Login kapısı, topbar
│   ├── api.js                # /admin/* credentials: "include" istemcisi + /v1/chat/completions
│   ├── dashboard.js          # Login/Logout, KPI şeridi, drawer, Kill Switch, canlı loglar
│   ├── simulator.js          # 3. parti BYOK simülatörü (401 Yanmış Anahtar & 402 Sonsuz Döngü)
│   ├── layout.js             # Koyu/açık tema ve manyetik hizalı sütun ayırıcılar
│   └── styles.css            # Modern minimalist koyu tema
├── tests/
│   ├── test_auth_and_config.py
│   └── test_proxy_engine.py
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── .env.example
├── pyproject.toml
├── start.bat / start.sh / start.command
└── README.md
```

---

## 🔒 Güvenlik Notu

Gerçek API anahtarlarınızı, `.env` dosyasını, `*.key` ve `*.db` dosyalarını asla commit etmeyin (`.gitignore` içinde tanımlıdır).
