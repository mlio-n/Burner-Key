/**
 * Admin Control Panel: slide-over key generator drawer, active key list
 * (live TTL countdown, quota meter, Kill Switch) and live proxy logs.
 * Owner: Kerim
 */

import {
  adminLogin,
  adminLogout,
  clearLogs,
  createKey,
  createMasterKey,
  deleteInactiveKeys,
  deleteKey,
  deleteMasterKey,
  downloadLogsCsv,
  fetchAdminMe,
  fetchKeys,
  fetchLogs,
  fetchMasterKeys,
  fetchModels,
  fetchProjectAnalytics,
  fetchProviders,
  revokeKey,
  testMasterKey,
  updateKey,
} from "./api.js";
import { applyStaticI18n, getLang, localizeErrorMessage, t } from "./i18n.js";

const EYE_ICON = `<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M1 8s2.5-5 7-5 7 5 7 5-2.5 5-7 5-7-5-7-5z" fill="none" stroke="currentColor" stroke-width="1.3"/><circle cx="8" cy="8" r="1.75" fill="currentColor"/></svg>`;
const EYE_OFF_ICON = `<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M1 8s2.5-5 7-5 7 5 7 5-2.5 5-7 5-7-5-7-5z" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M2 14L14 2" stroke="currentColor" stroke-width="1.3"/></svg>`;
const PAUSE_ICON = `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" aria-hidden="true"><rect x="3.5" y="3" width="3" height="10" rx="0.8" fill="currentColor"/><rect x="9.5" y="3" width="3" height="10" rx="0.8" fill="currentColor"/></svg>`;
const PLAY_ICON = `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" aria-hidden="true"><path d="M4.5 3.25v9.5l8-4.75-8-4.75Z" fill="currentColor"/></svg>`;
const CLEAR_ICON = `<svg viewBox="0 0 16 16" width="13" height="13" fill="none" aria-hidden="true"><path d="M3 4.5h10M6 4.5V3.25c0-.41.34-.75.75-.75h2.5c.41 0 .75.34.75.75V4.5m1.5 0-.6 7.6a1.25 1.25 0 0 1-1.25 1.15H6.35a1.25 1.25 0 0 1-1.25-1.15L4.5 4.5" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

const KEY_TEMPLATES = {
  quick: { nameKey: "keys.tplQuick", budget: 0.05, ttl: 15, maxRequests: 10 },
  cursor: { nameKey: "keys.tplCursor", budget: 2.0, ttl: 120, maxRequests: 200 },
};

// Providers offered in "Live" mode (mock has its own tab; custom needs a base URL).
const LIVE_EXCLUDED = new Set(["mock", "custom"]);

// Every burner key may call any model by default; backend treats "*" as a wildcard.
const ALL_MODELS = ["*"];

const REQ_LIMIT_OPTIONS = [
  ["drawer.reqLimitUnlimited", "unlimited", true],
  ["10", 10, false],
  ["50", 50, false],
  ["200", 200, false],
  ["drawer.reqLimitCustom", "custom", true],
];

const TTL_OPTIONS = [
  ["15m", 15, false],
  ["1h", 60, false],
  ["24h", 1440, false],
  ["drawer.ttlCustom", "custom", true],
];

const TTL_UNITS = [
  ["drawer.ttlUnitMin", "min", 1],
  ["drawer.ttlUnitHour", "hour", 60],
  ["drawer.ttlUnitDay", "day", 1440],
];

const MAX_TTL_MINUTES = 43200;

const QUOTA_OPTIONS = [
  ["$0.005", 0.005, false],
  ["$0.05", 0.05, false],
  ["$0.50", 0.5, false],
  ["$5.00", 5, false],
  ["drawer.quotaCustom", "custom", true],
];

const BURN_CONFIRM_MS = 3000;
const METER_CELLS = 20;

const state = {
  ttl: 60,
  ttlCustom: false,
  ttlUnit: "min",
  budget: 0.005,
  budgetCustom: false,
  reqLimit: "unlimited",
  reqLimitCustom: false,
  modelScope: "all",
  availableModels: [],
  configTab: "cursor",
  configSampleModel: "gpt-4o-mini",
  submitting: false,
  filter: "active",
  keys: [],
  logs: [],
  logFilter: "all",
  logsPaused: false,
  logClearedBeforeId: 0,
  pendingClearLogs: false,
  clearLogsTimer: null,
  clearingLogs: false,
  pendingBurnId: null,
  burnTimer: null,
  burningId: null,
  pendingRevokeAll: false,
  revokeAllTimer: null,
  revokingAll: false,
  logsSig: "",
  projectsSig: "",
  // id -> raw key, persisted in sessionStorage (see loadRawKeys); filled in initDashboard.
  rawKeys: new Map(),
  // Current value of the simulator's X-API-Key field (sent by simulator.js via burner:sim-key).
  simKey: "",
  // Vault: "mock" uses the free local mock vault, "live" a real provider master key.
  vaultMode: "mock",
  liveVault: "new", // "new" = key typed into the form, otherwise a saved master key id
  vaults: [],
  vaultTests: new Map(), // id -> { ok, latency_ms, detail }
  testingVaultIds: new Set(),
  pendingDeleteVaultId: null,
  deleteVaultTimer: null,
  deletingVaultId: null,
  vaultActionError: "",
  vaultErrorTimer: null,
  editingKeyId: null,
  deleteModalState: null, // { mode: "single", key } | { mode: "bulk", count, hasSpend }
  deletingKeys: false,
  providers: [],
  publicUrl: "http://127.0.0.1:8000",
  plan: "community",
  projectAnalytics: [],
  authenticated: false,
};

const rowSigs = new Map();

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

// "claude-3-5-haiku-20241022" -> "claude-3-5-haiku", "llama-3.3-70b-versatile" -> "llama-3.3-70b"
function modelLabel(model) {
  return String(model)
    .replace(/-\d{8}$/, "")
    .replace(/-(versatile|latest|instruct|preview)$/, "");
}

function selectKeyInSimulator(apiKey, provider = null) {
  window.dispatchEvent(new CustomEvent("burner:select-key", { detail: { apiKey, provider } }));
}

function switchToSimulatorIfDashboard() {
  if (document.body.dataset.view === "dashboard") {
    document.querySelector('button[data-view-mode="simulator"]')?.click();
  }
}

/* ---------- Full (raw) keys ----------
   The backend returns the raw key only once (POST /admin/keys) and masks it in GET /admin/keys.
   We keep raw keys in sessionStorage by key id so they survive the 2s polling within this tab
   without persisting across browser sessions, and drop any legacy localStorage copy. */

const RAW_KEYS_STORAGE = "burner:rawKeys";

// Same masking as backend keys._mask_key()
function maskKey(raw) {
  const c = String(raw).trim();
  if (c.length <= 12) return c.length > 6 ? `${c.slice(0, 4)}...${c.slice(-2)}` : "***";
  return `${c.slice(0, 8)}...${c.slice(-4)}`;
}

function loadRawKeys() {
  try {
    localStorage.removeItem(RAW_KEYS_STORAGE);
  } catch {
    // ignore storage errors
  }
  try {
    const obj = JSON.parse(sessionStorage.getItem(RAW_KEYS_STORAGE) || "{}");
    return new Map(Object.entries(obj).map(([id, raw]) => [Number(id), String(raw)]));
  } catch {
    return new Map();
  }
}

function saveRawKeys() {
  try {
    sessionStorage.setItem(RAW_KEYS_STORAGE, JSON.stringify(Object.fromEntries(state.rawKeys)));
  } catch {
    // storage unavailable: keys still work for this page session
  }
}

function clearRawKeys() {
  state.rawKeys.clear();
  try {
    sessionStorage.removeItem(RAW_KEYS_STORAGE);
    localStorage.removeItem(RAW_KEYS_STORAGE);
  } catch {
    // ignore storage errors
  }
}

function rawKeyFor(k) {
  const raw = state.rawKeys.get(k.id);
  return raw && maskKey(raw) === k.key_preview ? raw : null;
}

// Drop stored keys that are gone, mismatched, revoked, or expired (keeps quota-hit keys for top-up).
function pruneRawKeys(keys) {
  const byId = new Map(keys.map((k) => [k.id, k]));
  let changed = false;
  for (const [id, raw] of state.rawKeys) {
    const row = byId.get(id);
    if (
      !row ||
      maskKey(raw) !== row.key_preview ||
      row.is_revoked ||
      row.status === "expired"
    ) {
      state.rawKeys.delete(id);
      changed = true;
    }
  }
  if (changed) saveRawKeys();
}

function emitSavedKeys() {
  const list = state.keys
    .filter((k) => k.status === "active")
    .map((k) => {
      const apiKey = rawKeyFor(k);
      if (!apiKey) return null;
      return {
        id: k.id,
        name: k.name,
        apiKey,
        provider: k.provider || "mock",
        expires_at: k.expires_at || null,
      };
    })
    .filter(Boolean);
  window.dispatchEvent(new CustomEvent("burner:saved-keys", { detail: { keys: list } }));
}

function formatUsd4(val) {
  const n = Number(val) || 0;
  if (n <= 0) return "$0.0000";
  if (n < 0.0001) return "<$0.0001";
  return `$${n.toFixed(4)}`;
}

function formatTime(iso) {
  if (!iso) return "--:--:--";
  const locale = getLang() === "en" ? "en-US" : "tr-TR";
  return new Date(iso).toLocaleTimeString(locale, {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

function formatCountdown(ms) {
  const total = Math.floor(ms / 1000);
  if (total <= 0) return t("keys.timeExpired");
  if (total < 60) return `${total}${t("keys.unitSec")}`;
  if (total < 3600) {
    const m = Math.floor(total / 60);
    const s = total % 60;
    return `${m}${t("keys.unitMin")} ${String(s).padStart(2, "0")}${t("keys.unitSec")}`;
  }
  if (total < 86400) {
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    return `${h}${t("keys.unitHour")} ${m}${t("keys.unitMin")}`;
  }
  const days = Math.floor(total / 86400);
  if (days > 365) {
    const y = Math.floor(days / 365);
    const remDays = days % 365;
    return `${y}${t("keys.unitYear")} ${remDays}${t("keys.unitDay")}`;
  }
  const remHours = Math.floor((total % 86400) / 3600);
  return `${days}${t("keys.unitDay")} ${remHours}${t("keys.unitHour")}`;
}

function formatExpiryTooltip(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  const dateStr = `${pad(d.getDate())}.${pad(d.getMonth() + 1)}.${d.getFullYear()} ${pad(
    d.getHours()
  )}:${pad(d.getMinutes())}`;
  return t("keys.expiryPrefix", { date: dateStr });
}

function formatUsdReadout(val) {
  if (val < 0.001) return `$${Number(val.toFixed(6))}`;
  if (val < 1) return `$${val.toFixed(3)}`;
  return Math.abs(val * 100 - Math.round(val * 100)) < 1e-9
    ? `$${val.toFixed(2)}`
    : `$${val.toFixed(3)}`;
}

function segButtons(options, current) {
  return options
    .map(([label, value, isKey]) => {
      const text = isKey ? t(label) : label;
      const attr = isKey ? ` data-i18n="${label}"` : "";
      return `<button type="button" data-val="${value}" aria-pressed="${value === current}"${attr}>${text}</button>`;
    })
    .join("");
}

function renderShell(root) {
  root.innerHTML = `
    <div class="dash-wrap">
      <div class="dash-main">
        <section class="panel panel-keys">
          <header class="panel-head">
            <h2 data-i18n="keys.title">Anahtarlar</h2>
            <div class="panel-actions">
              <button id="revokeAllBtn" type="button" class="btn-revoke-all" hidden>Tümünü İptal Et</button>
              <button id="clearInactiveBtn" type="button" class="btn-clear-inactive" hidden></button>
              <div id="keyFilter" class="seg" role="group" aria-label="Anahtar filtresi">
                <button type="button" data-val="active" aria-pressed="true"><span data-i18n="keys.filterActive">Aktif</span> <span class="seg-count" id="countActive">0</span></button>
                <button type="button" data-val="all" aria-pressed="false"><span data-i18n="keys.filterAll">Tümü</span> <span class="seg-count" id="countAll">0</span></button>
              </div>
              <button id="openKeyDrawerBtn" class="btn-new-key btn-new-key-panel" type="button">
                <svg viewBox="0 0 16 16" width="13" height="13" fill="none" aria-hidden="true">
                  <path d="M8 3.25v9.5M3.25 8h9.5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>
                </svg>
                <span data-i18n="nav.newKey">New Key</span>
              </button>
            </div>
          </header>
          <div class="panel-body">
            <table class="tbl key-tbl">
              <thead>
                <tr>
                  <th data-i18n="keys.colKey">Anahtar</th>
                  <th data-i18n="keys.colQuota">Kota</th>
                  <th data-i18n="keys.colRemaining">Kalan</th>
                  <th class="r" data-i18n="keys.colActions">Kill Switch</th>
                </tr>
              </thead>
              <tbody id="keysTableBody">
                <tr class="empty"><td colspan="4" data-i18n="keys.loading">Yükleniyor…</td></tr>
              </tbody>
            </table>
          </div>
        </section>

        <div
          id="dashResizer"
          class="col-resizer"
          role="separator"
          tabindex="0"
          aria-orientation="vertical"
          aria-label="Anahtarlar ile Canlı Loglar arasındaki genişlik"
          aria-valuemin="30"
          aria-valuemax="70"
          hidden
        ></div>

        <section class="panel panel-log">
          <header class="panel-head">
            <div class="panel-title-group">
              <h2 data-i18n="logs.title">Canlı Loglar</h2>
              <span id="livePill" class="live-pill"><span class="pulse-dot" aria-hidden="true"></span><span id="livePillText">Canlı</span></span>
            </div>
            <div class="log-controls">
              <div id="logFilter" class="seg seg-xs" role="group" aria-label="Log durum filtresi">
                <button type="button" data-val="all" aria-pressed="true" data-i18n="logs.filterAll">Tümü</button>
                <button type="button" data-val="2xx" aria-pressed="false">200</button>
                <button type="button" data-val="4xx" aria-pressed="false" data-i18n="logs.filterErr">Hata</button>
              </div>
              <button
                id="logPauseBtn"
                class="icon-btn icon-btn-sm"
                type="button"
                aria-pressed="false"
                title="Akışı Duraklat"
                aria-label="Akışı Duraklat"
              >${PAUSE_ICON}</button>
              <button
                id="logClearBtn"
                class="icon-btn icon-btn-sm log-clear-btn"
                type="button"
                data-i18n-title="logs.clearTitle"
                data-i18n-aria="logs.clearTitle"
                title="Logları Temizle"
                aria-label="Logları Temizle"
              >${CLEAR_ICON}</button>
            </div>
          </header>
          <div class="panel-body">
            <table class="tbl log-tbl">
              <thead>
                <tr>
                  <th data-i18n="logs.colTime">Saat</th>
                  <th data-i18n="logs.colCode">Kod</th>
                  <th data-i18n="logs.colKey">Anahtar</th>
                  <th data-i18n="logs.colDetail">Detay</th>
                  <th class="r" data-i18n="logs.colCost">Maliyet</th>
                </tr>
              </thead>
              <tbody id="logsTableBody">
                <tr class="empty"><td colspan="5" data-i18n="logs.empty">Henüz istek yok</td></tr>
              </tbody>
            </table>
          </div>
        </section>
      </div>
    </div>
  `;
}

function renderDrawer() {
  const host = document.getElementById("drawer-root");
  if (!host) return;

  host.innerHTML = `
    <div id="drawerBackdrop" class="drawer-backdrop" aria-hidden="true"></div>
    <aside
      id="keyDrawer"
      class="drawer"
      role="dialog"
      aria-modal="true"
      aria-labelledby="drawerTitle"
      aria-hidden="true"
    >
      <header class="drawer-head">
        <div>
          <h2 id="drawerTitle" data-i18n="drawer.title">Yeni Anahtar</h2>
          <p class="drawer-sub" data-i18n="drawer.sub">Bütçe ve süre kısıtlı geçici erişim anahtarı oluşturun.</p>
        </div>
        <button id="closeDrawerBtn" class="icon-btn" type="button" data-i18n-aria="drawer.close" data-i18n-title="drawer.close" aria-label="Kapat" title="Kapat (Esc)">
          <svg viewBox="0 0 16 16" width="15" height="15" fill="none" aria-hidden="true">
            <path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>
          </svg>
        </button>
      </header>

      <form id="createKeyForm" class="drawer-body" autocomplete="off">
        <div class="field">
          <label class="label" for="keyName" data-i18n="drawer.nameLabel">Etiket / Uygulama</label>
          <input id="keyName" class="input" type="text" required maxlength="80" placeholder="Cursor BYOK Demo" />
        </div>

        <div class="field-grid-2">
          <div class="field">
            <label class="label" for="keyProjectTag" data-i18n="drawer.projectLabel">Proje Etiketi</label>
            <input id="keyProjectTag" class="input mono" type="text" maxlength="80" placeholder="my-project" />
          </div>
          <div class="field">
            <label class="label" for="keyOwnerEmail" data-i18n="drawer.ownerLabel">Sahip E-posta</label>
            <input id="keyOwnerEmail" class="input" type="email" maxlength="160" placeholder="dev@ekip.com" />
          </div>
        </div>

        <div class="field">
          <div class="label">
            <span data-i18n="drawer.vaultLabel">Kasa (Master Key)</span>
            <span id="vaultBadge" class="badge">Mock</span>
          </div>
          <div id="vaultTabs" class="seg full" role="group" aria-label="Kasa modu">
            <button type="button" data-val="mock" aria-pressed="true" data-i18n="drawer.vaultMock">Mock</button>
            <button type="button" data-val="live" aria-pressed="false" data-i18n="drawer.vaultLive">Gerçek</button>
          </div>
          <div id="vaultMockPane" class="vault-pane">
            <div id="vaultList" class="opts one">
              <div class="opt"><span class="txt muted" data-i18n="keys.loading">Yükleniyor…</span></div>
            </div>
          </div>
          <div id="vaultLivePane" class="vault-pane" hidden>
            <div id="liveSaved" class="opts one"></div>
            <div id="liveNewRow" class="live-new">
              <select id="liveProvider" class="select" aria-label="Provider"></select>
              <div class="secret-row">
                <input
                  id="liveKey"
                  class="input mono"
                  type="password"
                  autocomplete="off"
                  spellcheck="false"
                  placeholder="Master API Key"
                  aria-label="Master API Key"
                />
                <button id="liveKeyEye" class="eye" type="button" data-i18n-aria="auth.showKey" aria-label="Anahtarı göster" aria-pressed="false">${EYE_ICON}</button>
              </div>
            </div>
            <p class="hint" data-i18n="drawer.vaultHint">Anahtar yerel backend'de şifrelenip saklanır, tarayıcıda tutulmaz. Gerçek anahtar ile yapılan istekler kredi harcar.</p>
          </div>
          <p id="vaultActionError" class="form-error vault-action-err" hidden></p>
        </div>

        <div class="field">
          <div class="label"><span data-i18n="drawer.ttlLabel">Süre (TTL)</span><b id="ttlReadout"></b></div>
          <div id="ttlSeg" class="seg full" role="group" aria-label="TTL">
            ${segButtons(TTL_OPTIONS, state.ttlCustom ? "custom" : state.ttl)}
          </div>
          <div id="ttlCustomRow" class="custom-row" hidden>
            <input
              id="ttlCustomVal"
              class="custom-num mono"
              type="number"
              min="1"
              step="1"
              value="30"
              inputmode="numeric"
              aria-label="Custom TTL"
            />
            <div id="ttlUnitSeg" class="seg custom-units" role="group" aria-label="TTL unit">
              ${TTL_UNITS.map(
                ([labelKey, key]) =>
                  `<button type="button" data-val="${key}" aria-pressed="${key === state.ttlUnit}" data-i18n="${labelKey}">${t(labelKey)}</button>`
              ).join("")}
            </div>
          </div>
        </div>

        <div class="field">
          <div class="label"><span data-i18n="drawer.quotaLabel">Kota (USD)</span><b id="quotaReadout"></b></div>
          <div id="quotaSeg" class="seg full compact" role="group" aria-label="Quota">
            ${segButtons(QUOTA_OPTIONS, state.budgetCustom ? "custom" : state.budget)}
          </div>
          <div id="quotaCustomRow" class="custom-row custom-row-prefix" hidden>
            <span class="custom-prefix" aria-hidden="true">$</span>
            <input
              id="quotaCustomVal"
              class="custom-num mono"
              type="number"
              step="0.001"
              min="0.001"
              placeholder="0.25"
              inputmode="decimal"
              aria-label="Custom quota (USD)"
            />
          </div>
        </div>

        <div class="field">
          <div class="label"><span data-i18n="drawer.reqLimitLabel">İstek Limiti</span><b id="reqLimitReadout"></b></div>
          <div id="reqLimitSeg" class="seg full compact" role="group" aria-label="Request limit">
            ${segButtons(REQ_LIMIT_OPTIONS, state.reqLimitCustom ? "custom" : state.reqLimit)}
          </div>
          <div id="reqLimitCustomRow" class="custom-row" hidden>
            <input
              id="reqLimitCustomVal"
              class="custom-num mono"
              type="number"
              min="1"
              max="1000000"
              step="1"
              value="25"
              inputmode="numeric"
              aria-label="Custom request limit"
            />
            <span class="custom-unit-label" data-i18n="drawer.reqLimitUnit">istek</span>
          </div>
        </div>

        <div class="field">
          <div class="label"><span data-i18n="drawer.rpmLabel">RPM Limit (req/min)</span><b id="rpmLimitReadout"></b></div>
          <input
            id="keyRpmLimit"
            class="input mono"
            type="number"
            min="1"
            max="100000"
            step="1"
            inputmode="numeric"
            data-i18n-placeholder="drawer.rpmPlaceholder"
            placeholder="Optional (e.g. 60)"
            aria-label="RPM limit"
          />
        </div>

        <div class="field">
          <div class="label"><span data-i18n="drawer.modelsLabel">İzinli Modeller</span><b id="modelScopeReadout"></b></div>
          <div id="modelScopeSeg" class="seg full" role="group" aria-label="Allowed models">
            <button type="button" data-val="all" aria-pressed="true" data-i18n="drawer.modelsAll">Tüm Modeller (*)</button>
            <button type="button" data-val="custom" aria-pressed="false" data-i18n="drawer.modelsSelected">Seçili</button>
          </div>
          <div id="modelScopePane" class="model-scope-pane" hidden>
            <div id="modelCheckList" class="model-checks"></div>
            <input
              id="customModelsInput"
              class="input mono"
              type="text"
              data-i18n-placeholder="drawer.modelsPlaceholder"
              placeholder="Özel modeller: openai/gpt-4o-mini, dall-e-3"
              aria-label="Custom models"
            />
          </div>
        </div>

        <p id="formError" class="form-error" hidden></p>

        <button id="createKeyBtn" type="submit" class="btn-primary btn-block">
          <span data-i18n="drawer.createBtn">Anahtar Üret</span>
        </button>

        <section id="newKeyBanner" class="reveal" hidden>
          <div class="reveal-head">
            <span id="revealHeadTitle" data-i18n="banner.oneTime">Tek Seferlik · Şimdi Kopyala</span>
            <button id="closeBannerBtn" class="reveal-close" type="button" data-i18n-aria="drawer.close" aria-label="Kapat">×</button>
          </div>
          <div class="reveal-rows">
            <div class="reveal-row">
              <div class="reveal-meta"><span lang="en">API Key</span></div>
              <div class="reveal-line">
                <code id="newKeyValue" class="reveal-code"></code>
                <button id="copyNewKeyBtn" class="reveal-copy" type="button" data-copy-kind="key" data-i18n="banner.copy">Kopyala</button>
              </div>
            </div>
            <div class="reveal-row">
              <div class="reveal-meta"><span lang="en">Base URL</span><span class="muted">Chatbox / Cursor / Cline</span></div>
              <div class="reveal-line">
                <code id="revealBaseUrlVal" class="reveal-code"></code>
                <button class="reveal-copy" type="button" data-copy-kind="base" data-i18n="banner.copy">Kopyala</button>
              </div>
            </div>
          </div>
          <div class="config-box">
            <div class="config-tabs-bar">
              <div id="configTabs" class="seg seg-xs config-tabs" role="group" aria-label="BYOK config">
                <button type="button" data-val="cursor" aria-pressed="true">Cursor / Cline</button>
                <button type="button" data-val="python" aria-pressed="false">Python</button>
                <button type="button" data-val="js" aria-pressed="false">OpenRouter / JS</button>
                <button type="button" data-val="curl" aria-pressed="false">curl</button>
              </div>
              <button id="copyConfigSnippetBtn" class="reveal-copy" type="button" data-i18n="banner.copy">Kopyala</button>
            </div>
            <pre id="configSnippet" class="config-snippet mono"></pre>
          </div>
          <div class="reveal-footer">
            <button id="sendToSimBtn" type="button" class="btn-secondary" data-i18n="banner.sendToSim">Simülatöre Aktar →</button>
          </div>
        </section>
      </form>
    </aside>
  `;
}

function getResolvedTtl() {
  const minUnit = t("drawer.ttlUnitMin");
  if (!state.ttlCustom) {
    return { valid: true, minutes: state.ttl, readout: `${state.ttl} ${minUnit}` };
  }
  const input = document.getElementById("ttlCustomVal");
  const raw = input ? input.value.trim() : "";
  if (!raw) {
    return { valid: false, minutes: null, readout: t("drawer.ttlInvalid") };
  }
  const val = Number(raw);
  if (!Number.isFinite(val) || val <= 0 || !Number.isInteger(val)) {
    return { valid: false, minutes: null, readout: t("drawer.ttlInvalid") };
  }
  const [unitLabelKey, , multiplier] =
    TTL_UNITS.find(([, key]) => key === state.ttlUnit) || TTL_UNITS[0];
  const minutes = val * multiplier;
  if (minutes > MAX_TTL_MINUTES) {
    return { valid: false, minutes: null, readout: t("drawer.ttlMax") };
  }
  const readout =
    state.ttlUnit === "min"
      ? `${val} ${minUnit}`
      : `${val} ${t(unitLabelKey)} (${minutes} ${minUnit})`;
  return { valid: true, minutes, readout };
}

function getResolvedBudget() {
  if (!state.budgetCustom) {
    return { valid: true, budget: state.budget, readout: `$${state.budget.toFixed(3)}` };
  }
  const input = document.getElementById("quotaCustomVal");
  const raw = input ? input.value.trim() : "";
  if (!raw) {
    return { valid: false, budget: null, readout: t("drawer.quotaEnter") };
  }
  const val = Number(raw);
  if (!Number.isFinite(val) || val <= 0) {
    return { valid: false, budget: null, readout: t("drawer.ttlInvalid") };
  }
  return { valid: true, budget: val, readout: formatUsdReadout(val) };
}

function getResolvedReqLimit() {
  if (!state.reqLimitCustom) {
    if (state.reqLimit === "unlimited") {
      return { valid: true, maxRequests: null, readout: t("drawer.reqLimitUnlimited") };
    }
    const n = Number(state.reqLimit);
    return { valid: true, maxRequests: n, readout: t("drawer.reqLimitReadout", { count: n }) };
  }
  const input = document.getElementById("reqLimitCustomVal");
  const raw = input ? input.value.trim() : "";
  if (!raw) {
    return { valid: false, maxRequests: null, readout: t("drawer.reqLimitEnter") };
  }
  const val = Number(raw);
  if (!Number.isFinite(val) || !Number.isInteger(val) || val < 1 || val > 1_000_000) {
    return { valid: false, maxRequests: null, readout: "1–1,000,000" };
  }
  return { valid: true, maxRequests: val, readout: t("drawer.reqLimitReadout", { count: val }) };
}

function getResolvedRpmLimit() {
  const input = document.getElementById("keyRpmLimit");
  const raw = input ? input.value.trim() : "";
  if (!raw) {
    return { valid: true, rpmLimit: null, readout: t("drawer.rpmUnlimited") };
  }
  const val = Number(raw);
  if (!Number.isFinite(val) || !Number.isInteger(val) || val < 1 || val > 100_000) {
    return { valid: false, rpmLimit: null, readout: "1–100,000" };
  }
  return { valid: true, rpmLimit: val, readout: t("keys.rpmBadge", { rpm: val }) };
}

function getResolvedAllowedModels() {
  if (state.modelScope === "all") {
    return { valid: true, models: ALL_MODELS, readout: t("drawer.modelsAllReadout") };
  }
  const checked = Array.from(document.querySelectorAll('input[name="allowedModel"]:checked')).map(
    (el) => el.value.trim()
  );
  const extraRaw = document.getElementById("customModelsInput")?.value || "";
  const extra = extraRaw
    .split(",")
    .map((m) => m.trim())
    .filter(Boolean);
  const unique = Array.from(new Set([...checked, ...extra].filter(Boolean)));
  if (!unique.length) {
    return { valid: false, models: [], readout: t("drawer.modelsPickOne") };
  }
  return {
    valid: true,
    models: unique,
    readout: t("drawer.modelsCountReadout", { count: unique.length }),
  };
}

function syncCustomControls() {
  const ttlRow = document.getElementById("ttlCustomRow");
  const quotaRow = document.getElementById("quotaCustomRow");
  const reqRow = document.getElementById("reqLimitCustomRow");
  const modelPane = document.getElementById("modelScopePane");
  const ttlReadout = document.getElementById("ttlReadout");
  const quotaReadout = document.getElementById("quotaReadout");
  const reqReadout = document.getElementById("reqLimitReadout");
  const rpmReadout = document.getElementById("rpmLimitReadout");
  const modelReadout = document.getElementById("modelScopeReadout");
  const btn = document.getElementById("createKeyBtn");
  if (!ttlRow || !quotaRow || !ttlReadout || !quotaReadout || !btn) return;

  ttlRow.hidden = !state.ttlCustom;
  quotaRow.hidden = !state.budgetCustom;
  if (reqRow) reqRow.hidden = !state.reqLimitCustom;
  if (modelPane) modelPane.hidden = state.modelScope !== "custom";

  const ttlInfo = getResolvedTtl();
  const budgetInfo = getResolvedBudget();
  const reqInfo = getResolvedReqLimit();
  const rpmInfo = getResolvedRpmLimit();
  const modelsInfo = getResolvedAllowedModels();

  ttlReadout.textContent = ttlInfo.readout;
  ttlReadout.classList.toggle("is-invalid", !ttlInfo.valid);
  ttlRow.classList.toggle("is-invalid", state.ttlCustom && !ttlInfo.valid);

  quotaReadout.textContent = budgetInfo.readout;
  quotaReadout.classList.toggle("is-invalid", !budgetInfo.valid);
  quotaRow.classList.toggle("is-invalid", state.budgetCustom && !budgetInfo.valid);

  if (reqReadout && reqRow) {
    reqReadout.textContent = reqInfo.readout;
    reqReadout.classList.toggle("is-invalid", !reqInfo.valid);
    reqRow.classList.toggle("is-invalid", state.reqLimitCustom && !reqInfo.valid);
  }

  if (rpmReadout) {
    rpmReadout.textContent = rpmInfo.readout;
    rpmReadout.classList.toggle("is-invalid", !rpmInfo.valid);
  }

  if (modelReadout) {
    modelReadout.textContent = modelsInfo.readout;
    modelReadout.classList.toggle("is-invalid", !modelsInfo.valid);
  }

  btn.disabled =
    state.submitting ||
    !ttlInfo.valid ||
    !budgetInfo.valid ||
    !reqInfo.valid ||
    !rpmInfo.valid ||
    !modelsInfo.valid;
  btn.classList.toggle("is-busy", state.submitting);
}

function bindSeg(id, onPick) {
  const seg = document.getElementById(id);
  if (!seg) return;
  seg.addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-val]");
    if (!btn) return;
    seg.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b === btn)));
    onPick(btn.dataset.val);
  });
}

/* ---------- Keys ---------- */

function statusCell(k) {
  if (k.status === "active") {
    return `<span class="live-dot" aria-hidden="true"></span><span class="ttl" data-expires="${escapeHtml(
      k.expires_at
    )}"></span>`;
  }
  const map = {
    revoked: ["st st-burned", t("keys.statusRevoked")],
    expired: ["st st-dead", t("keys.statusExpired")],
    budget_exceeded: ["st st-quota", t("keys.statusBudget")],
    request_limit_exceeded: ["st st-quota", t("keys.statusReqLimit")],
  };
  const [cls, label] = map[k.status] || ["st st-dead", String(k.status)];
  return `<span class="${cls}">${escapeHtml(label)}</span>`;
}

function isDeletableKey(k) {
  return Boolean(k && (k.is_revoked || k.status === "expired"));
}

function burnButton(k) {
  if (isDeletableKey(k)) {
    return `<button class="btn-del-key" type="button" data-delete-key-id="${k.id}" aria-label="${escapeHtml(
      t("keys.deleteAria", { name: k.name })
    )}">${CLEAR_ICON}<span>${escapeHtml(t("keys.delete"))}</span></button>`;
  }
  if (state.burningId === k.id) {
    return `<button class="burn confirm" type="button" disabled>${escapeHtml(t("keys.burning"))}</button>`;
  }
  if (state.pendingBurnId === k.id) {
    return `<button class="burn confirm" type="button" data-burn-id="${k.id}">${escapeHtml(t("keys.burnConfirm"))}</button>`;
  }
  return `<button class="burn" type="button" data-burn-id="${k.id}" aria-label="${escapeHtml(
    t("keys.burnAria", { name: k.name })
  )}">${escapeHtml(t("keys.burn"))}</button>`;
}

// Test is only "used up" when this exact key is already in the simulator's X-API-Key field.
function testButton(k) {
  if (k.status !== "active") return "";
  const raw = rawKeyFor(k);
  if (!raw) {
    return `<button class="mini is-off" type="button" aria-disabled="true" title="${escapeHtml(t("keys.testMissingTitle"))}">${escapeHtml(t("keys.test"))}</button>`;
  }
  if (state.simKey === raw) {
    return `<button class="mini is-loaded" type="button" aria-disabled="true" title="${escapeHtml(t("keys.testLoadedTitle"))}">${escapeHtml(t("keys.testLoaded"))}</button>`;
  }
  return `<button class="mini" type="button" data-test-id="${k.id}" title="${escapeHtml(t("keys.testTitle"))}">${escapeHtml(t("keys.test"))}</button>`;
}

function byokButton(k) {
  if (k.status !== "active") return "";
  return `<button class="mini" type="button" data-config-id="${k.id}" title="${escapeHtml(t("keys.byokTitle"))}">${escapeHtml(t("keys.byok"))}</button>`;
}

function editButton(k) {
  if (k.is_revoked) return "";
  return `<button class="mini" type="button" data-edit-id="${k.id}" title="${escapeHtml(t("keys.editTitle"))}">${escapeHtml(t("keys.edit"))}</button>`;
}

function rowHtml(k) {
  const budget = Math.max(Number(k.budget_limit_usd) || 0, 0.000001);
  const spent = Number(k.spent_usd) || 0;
  const pct = Math.min(100, (spent / budget) * 100);
  let on = Math.round((pct / 100) * METER_CELLS);
  if (spent > 0 && on === 0) on = 1;
  const cells = Array.from({ length: METER_CELLS }, (_, i) => `<i class="${i < on ? "on" : ""}"></i>`).join("");
  const provider = k.provider ? ` · ${escapeHtml(String(k.provider))}` : "";
  const models = Array.isArray(k.allowed_models) ? k.allowed_models : ["*"];
  const isRestricted = models.length > 0 && !models.includes("*");
  const modelTag = isRestricted
    ? ` <span class="model-tag" title="${escapeHtml(models.join(", "))}">${escapeHtml(t("keys.modelCount", { count: models.length }))}</span>`
    : "";
  const rpmTag = k.rpm_limit
    ? `<span class="rpm-tag mono">${escapeHtml(t("keys.rpmBadge", { rpm: Number(k.rpm_limit) }))}</span>`
    : "";
  const projectBadge = k.project_tag
    ? `<span class="project-badge mono" title="${escapeHtml(t("proj.badgeTitle", { tag: k.project_tag }))}">#${escapeHtml(k.project_tag)}</span>`
    : "";
  const ownerTag = k.owner_email
    ? ` <span class="provider-tag" title="${escapeHtml(t("proj.ownerTitle", { email: k.owner_email }))}">· ${escapeHtml(k.owner_email)}</span>`
    : "";
  const reqCount = Number(k.request_count) || 0;
  const reqLabel = k.max_requests
    ? t("keys.requestsLimit", { count: reqCount, limit: Number(k.max_requests) })
    : t("keys.requests", { count: reqCount });
  const expiryTitle = formatExpiryTooltip(k.expires_at);

  return `
    <td class="kcell">
      <div class="k-name" title="${escapeHtml(k.name)}"><span class="k-id mono">#${String(k.id).padStart(
        3,
        "0"
      )}</span><span class="k-name-text">${escapeHtml(k.name)}</span>${projectBadge}${rpmTag}</div>
      <div class="sub"><button type="button" class="kpreview mono${rawKeyFor(k) ? "" : " is-masked"}" data-key-id="${
        k.id
      }" aria-label="${escapeHtml(t("keys.popRevealAria"))}">${escapeHtml(k.key_preview)}</button><span class="provider-tag">${provider}</span>${modelTag}${ownerTag}</div>
    </td>
    <td class="nowrap">
      <div class="meter ${pct >= 80 ? "hot" : ""}" title="${pct.toFixed(1)}%">${cells}</div>
      <div class="sub mono">${formatUsd4(spent)} / ${formatUsd4(budget)}</div>
      <div class="sub num">${Math.round(pct)}% · ${escapeHtml(reqLabel)}</div>
    </td>
    <td class="nowrap"${expiryTitle ? ` title="${escapeHtml(expiryTitle)}"` : ""}>${statusCell(k)}</td>
    <td class="r nowrap"><div class="row-actions">${editButton(k)}${byokButton(k)}${testButton(k)}${burnButton(k)}</div></td>
  `;
}

/* ---------- Key hover reveal + click-to-copy ---------- */

let keyPop = null;
let keyPopAnchor = null;
let keyPopTimer = null;

function ensureKeyPop() {
  if (keyPop) return keyPop;
  keyPop = document.createElement("div");
  keyPop.id = "keyPop";
  keyPop.className = "key-pop";
  keyPop.setAttribute("role", "tooltip");
  keyPop.hidden = true;
  keyPop.innerHTML = `<code class="key-pop-val mono"></code><span class="key-pop-hint"></span>`;
  document.body.appendChild(keyPop);
  return keyPop;
}

function keyRowForPreview(el) {
  return state.keys.find((k) => k.id === Number(el.dataset.keyId));
}

function setKeyPopContent(el, copied = false) {
  const pop = ensureKeyPop();
  const row = keyRowForPreview(el);
  const raw = row && rawKeyFor(row);
  pop.classList.toggle("is-masked", !raw);
  pop.classList.toggle("is-copied", copied);
  pop.querySelector(".key-pop-val").textContent = raw || (row ? row.key_preview : "");
  pop.querySelector(".key-pop-hint").textContent = copied
    ? t("keys.popCopied")
    : raw
      ? t("keys.popClickCopy")
      : t("keys.popMissing");
}

function positionKeyPop(el) {
  const pop = ensureKeyPop();
  const r = el.getBoundingClientRect();
  const w = pop.offsetWidth;
  const h = pop.offsetHeight;
  const left = Math.max(8, Math.min(r.left, window.innerWidth - w - 8));
  const below = r.bottom + 6;
  const top = below + h > window.innerHeight - 8 ? r.top - h - 6 : below;
  pop.style.left = `${left}px`;
  pop.style.top = `${top}px`;
}

function showKeyPop(el) {
  const pop = ensureKeyPop();
  keyPopAnchor = el;
  clearTimeout(keyPopTimer);
  setKeyPopContent(el);
  pop.hidden = false;
  positionKeyPop(el);
  el.setAttribute("aria-describedby", "keyPop");
}

function hideKeyPop() {
  if (!keyPop) return;
  clearTimeout(keyPopTimer);
  keyPop.hidden = true;
  keyPopAnchor?.removeAttribute("aria-describedby");
  keyPopAnchor = null;
}

async function copyKeyFromPreview(el) {
  const row = keyRowForPreview(el);
  const raw = row && rawKeyFor(row);
  showKeyPop(el);
  if (!raw) return;
  try {
    await navigator.clipboard.writeText(raw);
  } catch {
    keyPop.querySelector(".key-pop-hint").textContent = t("keys.popCopyFailed");
    return;
  }
  setKeyPopContent(el, true);
  positionKeyPop(el);
  keyPopTimer = setTimeout(() => {
    if (keyPopAnchor === el) setKeyPopContent(el);
  }, 1200);
}

function sortedKeys() {
  const list = state.filter === "active" ? state.keys.filter((k) => k.status === "active") : state.keys.slice();
  return list.sort((a, b) => {
    const aa = a.status === "active" ? 0 : 1;
    const bb = b.status === "active" ? 0 : 1;
    return aa - bb || b.id - a.id;
  });
}

function renderCostsShell() {
  const host = document.getElementById("costs-root");
  if (!host) return;
  host.innerHTML = `
    <div class="costs-wrap">
      <section class="kpi-strip costs-kpis" aria-label="Maliyet özeti">
        <article class="kpi-card">
          <span class="kpi-label" data-i18n="costs.totalSpend">Total Spend</span>
          <strong id="costTotalSpent" class="kpi-val mono">$0.0000</strong>
        </article>
        <article class="kpi-card">
          <span class="kpi-label" data-i18n="costs.totalBudget">Total Budget</span>
          <strong id="costTotalBudget" class="kpi-val mono">$0.0000</strong>
        </article>
        <article class="kpi-card">
          <span class="kpi-label" data-i18n="costs.remainingBudget">Remaining Budget</span>
          <strong id="costRemainingBudget" class="kpi-val mono">$0.0000</strong>
        </article>
        <article class="kpi-card">
          <span class="kpi-label" data-i18n="costs.totalRequests">Total Requests</span>
          <strong id="costTotalRequests" class="kpi-val mono">0</strong>
        </article>
      </section>

      <section class="panel panel-costs" aria-label="Proje maliyet özeti">
        <header class="panel-head">
          <div class="panel-title-group">
            <h2 data-i18n="proj.title">Project Cost Summary</h2>
            <span id="planPill" class="plan-pill">Community</span>
          </div>
          <button id="exportCsvBtn" type="button" class="btn-csv" data-i18n-title="proj.csvTitle" title="Download logs and cost data as CSV">
            <svg viewBox="0 0 16 16" width="13" height="13" fill="none" aria-hidden="true">
              <path d="M8 2.5v7.5m0 0-3-3m3 3 3-3M2.75 11.5v1.25c0 .41.34.75.75.75h9c.41 0 .75-.34.75-.75V11.5" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/>
            </svg>
            <span id="exportCsvLabel" data-i18n="proj.csvBtn">Export CSV</span>
          </button>
        </header>
        <div class="panel-body">
          <table class="tbl costs-tbl">
            <thead>
              <tr>
                <th data-i18n="costs.colProject">Project Tag</th>
                <th data-i18n="costs.colRequests">Requests</th>
                <th data-i18n="costs.colKeys">Active / Burned Keys</th>
                <th data-i18n="costs.colUsage">Budget Usage</th>
                <th class="r" data-i18n="costs.colCost">Cost</th>
                <th class="r cost-act-col" aria-label="CSV"></th>
              </tr>
            </thead>
            <tbody id="costsTableBody">
              <tr class="empty"><td colspan="6" data-i18n="proj.empty">No project data yet.</td></tr>
            </tbody>
            <tfoot id="costsTableFoot" hidden></tfoot>
          </table>
        </div>
      </section>
    </div>
  `;
}

function renderProjects() {
  const pill = document.getElementById("planPill");
  if (pill) {
    const planKey = `plan.${state.plan}`;
    const localized = t(planKey);
    const label =
      localized !== planKey
        ? localized
        : state.plan
          ? state.plan.charAt(0).toUpperCase() + state.plan.slice(1)
          : t("plan.community");
    pill.textContent = label;
    pill.classList.toggle("is-paid", state.plan !== "community");
  }

  const list = Array.isArray(state.projectAnalytics) ? state.projectAnalytics : [];
  const totalSpent = list.reduce((s, p) => s + (Number(p.total_spent_usd) || 0), 0);
  const totalBudget = list.reduce((s, p) => s + (Number(p.total_budget_usd) || 0), 0);
  const totalReqs = list.reduce((s, p) => s + (Number(p.request_count) || 0), 0);
  const totalActive = list.reduce((s, p) => s + (Number(p.active_keys) || 0), 0);
  const totalRevoked = list.reduce((s, p) => s + (Number(p.revoked_keys) || 0), 0);
  const remainingActive = state.keys
    .filter((k) => k.status === "active")
    .reduce(
      (s, k) => s + Math.max(0, (Number(k.budget_limit_usd) || 0) - (Number(k.spent_usd) || 0)),
      0
    );

  const spentEl = document.getElementById("costTotalSpent");
  const budgetEl = document.getElementById("costTotalBudget");
  const remEl = document.getElementById("costRemainingBudget");
  const reqEl = document.getElementById("costTotalRequests");
  if (spentEl) spentEl.textContent = formatUsd4(totalSpent);
  if (budgetEl) budgetEl.textContent = formatUsd4(totalBudget);
  if (remEl) remEl.textContent = formatUsd4(remainingActive);
  if (reqEl) reqEl.textContent = String(totalReqs);

  const tbody = document.getElementById("costsTableBody");
  const tfoot = document.getElementById("costsTableFoot");
  if (!tbody) return;

  const sig = `${getLang()}:${JSON.stringify(list)}`;
  if (sig === state.projectsSig) return;
  state.projectsSig = sig;

  if (!list.length) {
    tbody.innerHTML = `<tr class="empty"><td colspan="6">${escapeHtml(t("proj.empty"))}</td></tr>`;
    if (tfoot) {
      tfoot.innerHTML = "";
      tfoot.hidden = true;
    }
    return;
  }

  tbody.innerHTML = list
    .map((p) => {
      const spent = Number(p.total_spent_usd) || 0;
      const budget = Math.max(Number(p.total_budget_usd) || 0, 0);
      const pct = budget > 0 ? Math.min(100, (spent / budget) * 100) : 0;
      const isHot = pct >= 80;
      return `
      <tr title="${escapeHtml(
        t("proj.chipTitle", {
          budget: formatUsd4(budget),
          count: p.key_count,
        })
      )}">
        <td><span class="proj-tag mono">#${escapeHtml(p.project_tag)}</span></td>
        <td class="mono">${Number(p.request_count) || 0}</td>
        <td class="muted">${escapeHtml(
          t("costs.keysCell", {
            active: Number(p.active_keys) || 0,
            revoked: Number(p.revoked_keys) || 0,
          })
        )}</td>
        <td>
          <div class="cost-usage">
            <div class="cost-bar${isHot ? " is-hot" : ""}"><span class="cost-bar-fill" style="width:${pct.toFixed(1)}%"></span></div>
            <span class="cost-usage-meta mono">${Math.round(pct)}% · ${formatUsd4(budget)}</span>
          </div>
        </td>
        <td class="r mono cost-strong">${formatUsd4(spent)}</td>
        <td class="r cost-act-col">
          <button
            type="button"
            class="btn-csv-sm"
            data-export-project="${escapeHtml(p.project_tag)}"
            title="${escapeHtml(t("costs.exportProjectTitle", { tag: p.project_tag }))}"
            aria-label="${escapeHtml(t("costs.exportProjectTitle", { tag: p.project_tag }))}"
          >
            <svg viewBox="0 0 16 16" width="12" height="12" fill="none" aria-hidden="true">
              <path d="M8 2.5v7.5m0 0-3-3m3 3 3-3M2.75 11.5v1.25c0 .41.34.75.75.75h9c.41 0 .75-.34.75-.75V11.5" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round"/>
            </svg>
          </button>
        </td>
      </tr>`;
    })
    .join("");

  if (tfoot) {
    if (list.length > 1) {
      const totalPct = totalBudget > 0 ? Math.min(100, (totalSpent / totalBudget) * 100) : 0;
      tfoot.innerHTML = `
        <tr>
          <td>${escapeHtml(t("costs.totalRow"))}</td>
          <td class="mono">${totalReqs}</td>
          <td class="muted">${escapeHtml(
            t("costs.keysCell", { active: totalActive, revoked: totalRevoked })
          )}</td>
          <td class="mono muted">${Math.round(totalPct)}% · ${formatUsd4(totalBudget)}</td>
          <td class="r mono cost-strong">${formatUsd4(totalSpent)}</td>
          <td></td>
        </tr>`;
      tfoot.hidden = false;
    } else {
      tfoot.innerHTML = "";
      tfoot.hidden = true;
    }
  }
}

function syncRevokeAllBtn() {
  const btn = document.getElementById("revokeAllBtn");
  if (!btn) return;
  const activeCount = state.keys.filter((k) => k.status === "active").length;
  btn.hidden = activeCount === 0;
  btn.disabled = state.revokingAll;
  btn.classList.toggle("confirm", state.pendingRevokeAll);
  if (state.revokingAll) {
    btn.textContent = t("keys.revokingAll");
  } else if (state.pendingRevokeAll) {
    btn.textContent = t("keys.confirmRevokeAll", { count: activeCount });
  } else {
    btn.textContent = t("keys.revokeAll");
  }
}

function syncClearInactiveBtn() {
  const btn = document.getElementById("clearInactiveBtn");
  if (!btn) return;
  const count = state.keys.filter(isDeletableKey).length;
  btn.hidden = state.filter !== "all" || count === 0;
  btn.disabled = state.deletingKeys;
  btn.textContent = t("keys.clearInactiveCount", { count });
}

function renderKeys() {
  const activeCount = state.keys.filter((k) => k.status === "active").length;
  document.getElementById("countActive").textContent = activeCount;
  document.getElementById("countAll").textContent = state.keys.length;
  syncRevokeAllBtn();
  syncClearInactiveBtn();

  const tbody = document.getElementById("keysTableBody");
  const list = sortedKeys();

  if (!list.length) {
    rowSigs.clear();
    tbody.innerHTML = `<tr class="empty"><td colspan="4">${
      state.keys.length
        ? `<div class="empty-box">
             <p class="empty-msg">${escapeHtml(t("keys.emptyNoActiveDesc"))}</p>
             <button type="button" class="btn-primary empty-cta" data-open-drawer>
               <svg viewBox="0 0 16 16" width="14" height="14" fill="none" aria-hidden="true">
                 <path d="M8 3.25v9.5M3.25 8h9.5" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/>
               </svg>
               <span>${escapeHtml(t("nav.newKey"))}</span>
             </button>
             <button type="button" class="link-btn" data-goto-all>${escapeHtml(t("keys.gotoAll"))}</button>
           </div>`
        : `<div class="empty-box">
             <p class="empty-msg">${escapeHtml(t("keys.emptyNoneDesc"))}</p>
             <button type="button" class="btn-primary empty-cta" data-open-drawer>
               <svg viewBox="0 0 16 16" width="14" height="14" fill="none" aria-hidden="true">
                 <path d="M8 3.25v9.5M3.25 8h9.5" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/>
               </svg>
               <span>${escapeHtml(t("nav.newKey"))}</span>
             </button>
             <div class="empty-templates">
               <button type="button" class="tpl-btn" data-template="quick">${escapeHtml(t("keys.tplQuick"))} · <span class="mono">${escapeHtml(t("keys.tplQuickMeta"))}</span></button>
               <button type="button" class="tpl-btn" data-template="cursor">${escapeHtml(t("keys.tplCursor"))} · <span class="mono">${escapeHtml(t("keys.tplCursorMeta"))}</span></button>
             </div>
           </div>`
    }</td></tr>`;
    return;
  }

  tbody.querySelectorAll("tr.empty").forEach((tr) => tr.remove());

  // Update rows in place so hover, focus and the confirm state survive the 2s refresh.
  const wanted = new Set(list.map((k) => String(k.id)));
  tbody.querySelectorAll("tr[data-id]").forEach((tr) => {
    if (!wanted.has(tr.dataset.id)) {
      rowSigs.delete(tr.dataset.id);
      tr.remove();
    }
  });

  const rows = list.map((k) => {
    const id = String(k.id);
    let tr = tbody.querySelector(`tr[data-id="${id}"]`);
    if (!tr) {
      tr = document.createElement("tr");
      tr.dataset.id = id;
    }
    const html = rowHtml(k);
    if (rowSigs.get(id) !== html) {
      tr.innerHTML = html;
      rowSigs.set(id, html);
    }
    tr.classList.toggle("is-dead", k.status !== "active");
    return tr;
  });

  const current = Array.from(tbody.children);
  const sameOrder = current.length === rows.length && rows.every((tr, i) => current[i] === tr);
  if (!sameOrder) rows.forEach((tr) => tbody.appendChild(tr));

  tickCountdowns(true);
}

function tickCountdowns(force = false) {
  const now = Date.now();
  document.querySelectorAll("#keysTableBody .ttl[data-expires]").forEach((el) => {
    if (!force && el.dataset.nextTick && now < Number(el.dataset.nextTick)) {
      return;
    }
    const expiresMs = new Date(el.dataset.expires).getTime();
    const left = expiresMs - now;
    const text = formatCountdown(left);
    if (el.textContent !== text) el.textContent = text;
    el.classList.toggle("low", left <= 60_000);

    if (left < 3_600_000) {
      delete el.dataset.nextTick;
    } else if (left < 86_400_000) {
      const remMs = left % 60_000 || 60_000;
      el.dataset.nextTick = String(now + Math.min(remMs, left - 3_599_000));
    } else {
      const remMs = left % 3_600_000 || 3_600_000;
      el.dataset.nextTick = String(now + Math.min(remMs, left - 86_399_000));
    }
  });
}

/* ---------- Logs ---------- */

function renderLogs(logs = state.logs) {
  const visible = logs.filter((log) => {
    if ((Number(log.id) || 0) <= state.logClearedBeforeId) return false;
    const code = Number(log.status_code) || 0;
    if (state.logFilter === "2xx") return code >= 200 && code < 300;
    if (state.logFilter === "4xx") return code >= 400;
    return true;
  });

  const sig = `${state.logFilter}:${state.logClearedBeforeId}:${JSON.stringify(visible)}`;
  if (sig === state.logsSig) return;
  state.logsSig = sig;

  const tbody = document.getElementById("logsTableBody");
  if (!visible.length) {
    tbody.innerHTML = `<tr class="empty"><td colspan="5">${escapeHtml(
      state.logFilter === "all" ? t("logs.empty") : t("logs.emptyFiltered")
    )}</td></tr>`;
    return;
  }

  tbody.innerHTML = visible
    .map((log) => {
      const ok = log.status_code >= 200 && log.status_code < 300;
      const model = log.model ? modelLabel(log.model) : "-";
      const tokens = `${Number(log.input_tokens) || 0}/${Number(log.output_tokens) || 0} tok`;
      const detail = ok
        ? `${model} · ${tokens}`
        : localizeErrorMessage(log.error_message) || t("logs.errFallback");
      const full = [
        log.burner_key_name || "-",
        log.model || "-",
        tokens,
        localizeErrorMessage(log.error_message) || "OK",
      ].join(" · ");
      return `
        <tr title="${escapeHtml(full)}">
          <td class="mono muted">${formatTime(log.created_at)}</td>
          <td><span class="code mono ${ok ? "" : "err"}">${escapeHtml(log.status_code)}</span></td>
          <td class="trunc-s">${escapeHtml(log.burner_key_name || "-")}</td>
          <td class="trunc ${ok ? "muted" : ""}">${escapeHtml(detail)}</td>
          <td class="r mono cost">$${Number(log.cost_usd || 0).toFixed(5)}</td>
        </tr>
      `;
    })
    .join("");
}

/* ---------- Init ---------- */

function renderEditModal() {
  const host = document.getElementById("modal-root");
  if (!host) return;
  host.innerHTML = `
    <div id="editKeyModal" class="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="editModalTitle" hidden>
      <div class="modal-dialog">
        <header class="modal-head">
          <div>
            <h2 id="editModalTitle" data-i18n="edit.title">Edit / Top-Up</h2>
            <p class="drawer-sub" data-i18n="edit.sub">Top up budget, extend expiry, or update key limits.</p>
          </div>
          <button id="closeEditModalBtn" class="icon-btn" type="button" data-i18n-aria="drawer.close" data-i18n-title="drawer.close" aria-label="Close" title="Close (Esc)">
            <svg viewBox="0 0 16 16" width="15" height="15" fill="none" aria-hidden="true">
              <path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>
            </svg>
          </button>
        </header>
        <form id="editKeyForm" class="modal-body" autocomplete="off">
          <div class="modal-stats">
            <div class="modal-stat"><span data-i18n="edit.spentStat">Spent</span><strong id="editStatSpent" class="mono">$0.0000</strong></div>
            <div class="modal-stat"><span data-i18n="edit.budgetStat">Current Budget</span><strong id="editStatBudget" class="mono">$0.0000</strong></div>
            <div class="modal-stat"><span data-i18n="edit.requestsStat">Requests</span><strong id="editStatRequests" class="mono">0</strong></div>
          </div>

          <div class="field-grid-2">
            <div class="field">
              <label class="label" for="editKeyLabel" data-i18n="edit.label">Label / App</label>
              <input id="editKeyLabel" class="input" type="text" maxlength="120" required />
            </div>
            <div class="field">
              <label class="label" for="editKeyProjectTag" data-i18n="edit.projectTag">Project Tag</label>
              <input id="editKeyProjectTag" class="input mono" type="text" maxlength="80" placeholder="my-project" />
            </div>
          </div>

          <div class="field">
            <div class="label"><span data-i18n="edit.addBudget">Add Budget (Top-Up USD)</span><span class="muted" data-i18n="edit.addBudgetHint">Added on top of current budget.</span></div>
            <input id="editAddBudget" class="input mono" type="number" step="0.001" min="0.001" inputmode="decimal" placeholder="0.50" />
            <div class="modal-quick-row">
              <button type="button" class="modal-quick-btn mono" data-quick-budget="0.1">+$0.10</button>
              <button type="button" class="modal-quick-btn mono" data-quick-budget="0.5">+$0.50</button>
              <button type="button" class="modal-quick-btn mono" data-quick-budget="2">+$2.00</button>
            </div>
          </div>

          <div class="field">
            <label class="label" for="editMaxBudget" data-i18n="edit.maxBudget">Or Set Total Budget (USD)</label>
            <input id="editMaxBudget" class="input mono" type="number" step="0.001" min="0.001" inputmode="decimal" placeholder="1.00" />
          </div>

          <div class="field">
            <div class="label"><span data-i18n="edit.extendHours">Extend Expiry (Hours)</span><span class="muted" data-i18n="edit.extendHint">If expired, extends from now.</span></div>
            <input id="editExtendHours" class="input mono" type="number" step="0.5" min="0.5" max="720" inputmode="decimal" placeholder="1" />
            <div class="modal-quick-row">
              <button type="button" class="modal-quick-btn mono" data-quick-hours="1">+1h</button>
              <button type="button" class="modal-quick-btn mono" data-quick-hours="6">+6h</button>
              <button type="button" class="modal-quick-btn mono" data-quick-hours="24">+24h</button>
            </div>
          </div>

          <div class="field-grid-2">
            <div class="field">
              <div class="label"><span data-i18n="edit.maxRequests">Max Request Limit</span><span class="muted" data-i18n="edit.clearHint">Empty = unlimited</span></div>
              <input id="editMaxRequests" class="input mono" type="number" step="1" min="1" max="1000000" inputmode="numeric" placeholder="∞" />
            </div>
            <div class="field">
              <div class="label"><span data-i18n="edit.rpmLimit">RPM Limit (req/min)</span><span class="muted" data-i18n="edit.clearHint">Empty = unlimited</span></div>
              <input id="editRpmLimit" class="input mono" type="number" step="1" min="1" max="100000" inputmode="numeric" placeholder="∞" />
            </div>
          </div>

          <p id="editFormError" class="form-error" hidden></p>

          <div class="modal-foot">
            <button id="cancelEditModalBtn" type="button" class="btn-secondary" data-i18n="edit.cancel">Cancel</button>
            <button id="saveEditKeyBtn" type="submit" class="btn-primary" data-i18n="edit.save">Save Changes</button>
          </div>
        </form>
      </div>
    </div>

    <div id="confirmDeleteModal" class="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="delModalTitle" hidden>
      <div class="modal-dialog">
        <header class="modal-head">
          <div>
            <h2 id="delModalTitle">Delete Key</h2>
          </div>
          <button id="closeDelModalBtn" class="icon-btn" type="button" data-i18n-aria="drawer.close" data-i18n-title="drawer.close" aria-label="Close" title="Close (Esc)">
            <svg viewBox="0 0 16 16" width="15" height="15" fill="none" aria-hidden="true">
              <path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>
            </svg>
          </button>
        </header>
        <div class="modal-body">
          <p id="delModalBody" class="del-modal-text"></p>
          <p id="delModalWarn" class="del-warn-box" hidden></p>
          <p id="delModalError" class="form-error" hidden></p>
          <div class="modal-foot">
            <button id="cancelDelModalBtn" type="button" class="btn-secondary" data-i18n="edit.cancel">Cancel</button>
            <button id="confirmDelBtn" type="button" class="btn-danger">Delete Permanently</button>
          </div>
        </div>
      </div>
    </div>
  `;
}

export async function initDashboard() {
  const root = document.getElementById("dashboard-root");
  if (!root) return;
  state.rawKeys = loadRawKeys();
  renderShell(root);
  renderCostsShell();
  renderDrawer();
  renderEditModal();
  syncCustomControls();

  let latestCreatedKey = "";
  let latestCreatedProvider = null;

  const drawer = document.getElementById("keyDrawer");
  const backdrop = document.getElementById("drawerBackdrop");
  const openDrawerBtn = document.getElementById("openKeyDrawerBtn");
  const closeDrawerBtn = document.getElementById("closeDrawerBtn");

  function isDrawerOpen() {
    return drawer?.classList.contains("is-open") ?? false;
  }

  function openDrawer() {
    if (!drawer || !backdrop) return;
    setVaultActionError("");
    drawer.classList.add("is-open");
    backdrop.classList.add("is-open");
    drawer.setAttribute("aria-hidden", "false");
    backdrop.setAttribute("aria-hidden", "false");
    document.body.classList.add("drawer-open");
    setTimeout(() => document.getElementById("keyName")?.focus(), 80);
  }

  function closeDrawer() {
    if (!drawer || !backdrop) return;
    setVaultActionError("");
    drawer.classList.remove("is-open");
    backdrop.classList.remove("is-open");
    drawer.setAttribute("aria-hidden", "true");
    backdrop.setAttribute("aria-hidden", "true");
    document.body.classList.remove("drawer-open");
  }

  openDrawerBtn?.addEventListener("click", openDrawer);
  closeDrawerBtn?.addEventListener("click", closeDrawer);
  backdrop?.addEventListener("click", closeDrawer);
  window.addEventListener("burner:open-drawer", openDrawer);
  window.addEventListener("burner:request-saved-keys", emitSavedKeys);

  bindSeg("ttlSeg", (v) => {
    if (v === "custom") {
      state.ttlCustom = true;
      syncCustomControls();
      const input = document.getElementById("ttlCustomVal");
      input.focus();
      input.select();
    } else {
      state.ttlCustom = false;
      state.ttl = Number(v);
      syncCustomControls();
    }
  });
  bindSeg("ttlUnitSeg", (v) => {
    state.ttlUnit = v;
    syncCustomControls();
  });
  bindSeg("quotaSeg", (v) => {
    if (v === "custom") {
      state.budgetCustom = true;
      syncCustomControls();
      const input = document.getElementById("quotaCustomVal");
      input.focus();
      input.select();
    } else {
      state.budgetCustom = false;
      state.budget = Number(v);
      syncCustomControls();
    }
  });
  bindSeg("reqLimitSeg", (v) => {
    if (v === "custom") {
      state.reqLimitCustom = true;
      syncCustomControls();
      const input = document.getElementById("reqLimitCustomVal");
      input?.focus();
      input?.select();
    } else {
      state.reqLimitCustom = false;
      state.reqLimit = v === "unlimited" ? "unlimited" : Number(v);
      syncCustomControls();
    }
  });
  bindSeg("modelScopeSeg", (v) => {
    state.modelScope = v;
    syncCustomControls();
  });
  bindSeg("configTabs", (v) => {
    state.configTab = v;
    renderConfigSnippet();
  });
  bindSeg("keyFilter", (v) => {
    state.filter = v;
    renderKeys();
  });
  bindSeg("logFilter", (v) => {
    state.logFilter = v;
    renderLogs();
  });

  const logPauseBtn = document.getElementById("logPauseBtn");
  const livePill = document.getElementById("livePill");
  const livePillText = document.getElementById("livePillText");
  function syncLogPauseUi() {
    if (logPauseBtn) {
      logPauseBtn.setAttribute("aria-pressed", String(state.logsPaused));
      logPauseBtn.innerHTML = state.logsPaused ? PLAY_ICON : PAUSE_ICON;
      logPauseBtn.title = state.logsPaused ? t("logs.resumeTitle") : t("logs.pauseTitle");
      logPauseBtn.setAttribute("aria-label", logPauseBtn.title);
    }
    livePill?.classList.toggle("is-paused", state.logsPaused);
    if (livePillText) {
      livePillText.textContent = state.logsPaused ? t("logs.paused") : t("logs.live");
    }
  }
  syncLogPauseUi();
  logPauseBtn?.addEventListener("click", () => {
    state.logsPaused = !state.logsPaused;
    syncLogPauseUi();
    if (!state.logsPaused) {
      renderLogs();
    }
  });

  const logClearBtn = document.getElementById("logClearBtn");
  function syncLogClearBtn() {
    if (!logClearBtn) return;
    logClearBtn.disabled = state.clearingLogs;
    if (state.clearingLogs) {
      logClearBtn.classList.add("confirm");
      logClearBtn.textContent = t("logs.clearing");
    } else if (state.pendingClearLogs) {
      logClearBtn.classList.add("confirm");
      logClearBtn.textContent = t("logs.clearConfirm");
    } else {
      logClearBtn.classList.remove("confirm");
      logClearBtn.innerHTML = CLEAR_ICON;
      logClearBtn.title = t("logs.clearTitle");
      logClearBtn.setAttribute("aria-label", t("logs.clearTitle"));
    }
  }
  syncLogClearBtn();

  logClearBtn?.addEventListener("click", async () => {
    if (state.clearingLogs) return;
    clearTimeout(state.clearLogsTimer);
    if (!state.pendingClearLogs) {
      state.pendingClearLogs = true;
      syncLogClearBtn();
      state.clearLogsTimer = setTimeout(() => {
        state.pendingClearLogs = false;
        syncLogClearBtn();
      }, BURN_CONFIRM_MS);
      return;
    }

    state.pendingClearLogs = false;
    state.clearingLogs = true;
    syncLogClearBtn();
    try {
      await clearLogs();
      state.logs = [];
      state.logClearedBeforeId = 0;
      state.logsSig = "";
      renderLogs([]);
      await refresh();
    } catch (err) {
      console.error("Clear logs failed:", err);
    } finally {
      state.clearingLogs = false;
      syncLogClearBtn();
    }
  });

  document.getElementById("revokeAllBtn")?.addEventListener("click", async () => {
    const activeKeys = state.keys.filter((k) => k.status === "active");
    if (!activeKeys.length || state.revokingAll) return;

    clearTimeout(state.revokeAllTimer);
    if (!state.pendingRevokeAll) {
      state.pendingRevokeAll = true;
      syncRevokeAllBtn();
      state.revokeAllTimer = setTimeout(() => {
        state.pendingRevokeAll = false;
        syncRevokeAllBtn();
      }, BURN_CONFIRM_MS);
      return;
    }

    state.pendingRevokeAll = false;
    state.revokingAll = true;
    syncRevokeAllBtn();
    try {
      await Promise.all(activeKeys.map((k) => revokeKey(k.id)));
    } catch (err) {
      console.error("Revoke all failed:", err);
    } finally {
      state.revokingAll = false;
      await refresh();
    }
  });

  ["ttlCustomVal", "quotaCustomVal", "reqLimitCustomVal", "keyRpmLimit", "customModelsInput"].forEach((id) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.addEventListener("input", syncCustomControls);
    el.addEventListener("change", syncCustomControls);
  });

  document.getElementById("modelCheckList")?.addEventListener("change", syncCustomControls);

  function renderModelCheckboxes() {
    const container = document.getElementById("modelCheckList");
    if (!container) return;
    const list = state.availableModels.length
      ? state.availableModels
      : ["gpt-4o-mini", "gpt-4o", "claude-haiku-5-5"];
    container.innerHTML = list
      .map(
        (m, idx) => `
        <label class="model-check">
          <input type="checkbox" name="allowedModel" value="${escapeHtml(m)}" ${idx === 0 ? "checked" : ""} />
          <span class="mono">${escapeHtml(m)}</span>
        </label>`
      )
      .join("");
  }

  async function loadAvailableModels() {
    try {
      const models = await fetchModels();
      if (Array.isArray(models) && models.length) {
        state.availableModels = models;
      }
    } catch {
      state.availableModels = [];
    }
    renderModelCheckboxes();
    syncCustomControls();
  }

  function buildConfigSnippet(tab, apiKey, baseUrl, sampleModel) {
    const key = apiKey || "<BURNER_API_KEY>";
    const v1 = `${baseUrl}/v1`;
    const hi = t("banner.hello");
    if (tab === "python") {
      return `from openai import OpenAI

client = OpenAI(
    base_url="${v1}",
    api_key="${key}",
)
resp = client.chat.completions.create(
    model="${sampleModel}",
    messages=[{"role": "user", "content": "${hi}"}],
    stream=True,
)`;
    }
    if (tab === "js") {
      return `import OpenAI from "openai";

const client = new OpenAI({
  baseURL: "${v1}",
  apiKey: "${key}",
});
const res = await client.chat.completions.create({
  model: "${sampleModel}",
  messages: [{ role: "user", content: "${hi}" }],
});`;
    }
    if (tab === "curl") {
      return `curl -N ${v1}/chat/completions \\
  -H "Authorization: Bearer ${key}" \\
  -H "Content-Type: application/json" \\
  -d '{"model":"${sampleModel}","stream":true,"messages":[{"role":"user","content":"${hi}"}]}'`;
    }
    return `Base URL : ${v1}
API Key  : ${key}
Model    : ${sampleModel}

# Cursor: Settings -> Models -> Override OpenAI Base URL
# Cline : API Provider -> OpenAI Compatible`;
  }

  function renderConfigSnippet() {
    const el = document.getElementById("configSnippet");
    if (!el) return;
    el.textContent = buildConfigSnippet(
      state.configTab,
      latestCreatedKey,
      getCleanPublicUrl(),
      state.configSampleModel || "gpt-4o-mini"
    );
  }

  function showKeyBanner({ title, apiKey, allowedModels, provider = null }) {
    latestCreatedKey = apiKey || "";
    latestCreatedProvider = provider || null;
    const models = Array.isArray(allowedModels) ? allowedModels : ["*"];
    state.configSampleModel =
      models.length && !models.includes("*") ? models[0] : "gpt-4o-mini";
    const headTitle = document.getElementById("revealHeadTitle");
    if (headTitle) headTitle.textContent = title;
    const keyValEl = document.getElementById("newKeyValue");
    if (keyValEl) keyValEl.textContent = latestCreatedKey || "<BURNER_API_KEY>";
    const copyKeyBtn = document.getElementById("copyNewKeyBtn");
    if (copyKeyBtn) copyKeyBtn.disabled = !latestCreatedKey;
    const simBtn = document.getElementById("sendToSimBtn");
    if (simBtn) simBtn.disabled = !latestCreatedKey;
    syncPublicUrlUI();
    renderConfigSnippet();
    document.getElementById("newKeyBanner").hidden = false;
  }

  /* ----- Vault: Mock | Gerçek ----- */

  const isMockVault = (v) => v.provider === "mock" || v.protocol === "mock";

  function liveReady() {
    if (state.liveVault !== "new") return true;
    return document.getElementById("liveKey").value.trim().length > 0;
  }

  function syncVaultUi() {
    const live = state.vaultMode === "live";
    document.getElementById("vaultMockPane").hidden = live;
    document.getElementById("vaultLivePane").hidden = !live;

    const isNew = state.liveVault === "new";
    const newRow = document.getElementById("liveNewRow");
    newRow.classList.toggle("is-off", !isNew);
    document.getElementById("liveProvider").disabled = !isNew;
    document.getElementById("liveKey").disabled = !isNew;
    document.getElementById("liveKeyEye").disabled = !isNew;

    const provider = state.providers.find((p) => p.id === document.getElementById("liveProvider").value);
    document.getElementById("liveKey").placeholder = provider?.key_hint ? `${provider.key_hint}` : "Master API Key";

    const badge = document.getElementById("vaultBadge");
    if (!live) {
      badge.textContent = t("drawer.vaultBadgeMock");
      badge.className = "badge";
    } else if (liveReady()) {
      badge.textContent = t("drawer.vaultBadgeLive");
      badge.className = "badge badge-live";
    } else {
      badge.textContent = t("drawer.vaultBadgeWait");
      badge.className = "badge badge-wait";
    }
  }

  function vaultActionControls(v) {
    const testRes = state.vaultTests.get(v.id);
    const isTesting = state.testingVaultIds.has(v.id);
    const isDeleting = state.deletingVaultId === v.id;
    const isConfirm = state.pendingDeleteVaultId === v.id;
    const detailText = testRes ? localizeErrorMessage(testRes.detail) : "";
    const badge = testRes
      ? `<span class="vault-test-badge mono ${testRes.ok ? "is-ok" : "is-fail"}" title="${escapeHtml(detailText)}">${escapeHtml(
          t(testRes.ok ? "vault.testOk" : "vault.testFail", { ms: testRes.latency_ms ?? 0 })
        )}</span>`
      : "";
    const testLabel = isTesting ? t("vault.testing") : t("vault.test");
    const delBtn = isMockVault(v)
      ? ""
      : `<button type="button" class="vault-btn vault-btn-del ${isConfirm ? "confirm" : ""}" data-delete-vault-id="${v.id}" ${isDeleting ? "disabled" : ""}>${escapeHtml(
          isDeleting
            ? t("vault.deleting")
            : isConfirm
              ? t("vault.deleteConfirm")
              : t("vault.delete")
        )}</button>`;
    return `<div class="vault-row-actions">
      ${badge}
      <button type="button" class="vault-btn" data-test-vault-id="${v.id}" ${isTesting ? "disabled" : ""}>${escapeHtml(testLabel)}</button>
      ${delBtn}
    </div>`;
  }

  function setVaultActionError(message = "") {
    clearTimeout(state.vaultErrorTimer);
    state.vaultErrorTimer = null;
    state.vaultActionError = message;
    syncVaultError();
    if (message) {
      state.vaultErrorTimer = setTimeout(() => {
        state.vaultActionError = "";
        state.vaultErrorTimer = null;
        syncVaultError();
      }, 5000);
    }
  }

  function syncVaultError() {
    const el = document.getElementById("vaultActionError");
    if (!el) return;
    if (state.vaultActionError) {
      el.textContent = state.vaultActionError;
      el.hidden = false;
    } else {
      el.textContent = "";
      el.hidden = true;
    }
  }

  function renderVaults() {
    const mockVaults = state.vaults.filter(isMockVault);
    const liveVaults = state.vaults.filter((v) => !isMockVault(v));
    const mockContainer = document.getElementById("vaultList");
    const checkedMock = document.querySelector('input[name="vault"]:checked')?.value;

    mockContainer.innerHTML = mockVaults.length
      ? mockVaults
          .map(
            (v, idx) => `
          <div class="vault-opt-row">
            <label class="opt" title="${escapeHtml(v.base_url || "")}">
              <input type="radio" name="vault" value="${v.id}" ${
                String(v.id) === checkedMock || (!checkedMock && idx === 0) ? "checked" : ""
              } />
              <span class="box" aria-hidden="true"></span>
              <span class="txt">${escapeHtml(v.name)}</span>
              <span class="end">${escapeHtml(v.provider)}</span>
            </label>
            ${vaultActionControls(v)}
          </div>`
          )
          .join("")
      : `<div class="opt"><span class="txt muted">${escapeHtml(t("drawer.vaultNoMock"))}</span></div>`;

    if (state.liveVault !== "new" && !liveVaults.some((v) => String(v.id) === String(state.liveVault))) {
      state.liveVault = "new";
    }
    const savedRows = liveVaults
      .map(
        (v) => `
        <div class="vault-opt-row">
          <label class="opt" title="${escapeHtml(v.base_url || "")}">
            <input type="radio" name="liveVault" value="${v.id}" ${String(v.id) === String(state.liveVault) ? "checked" : ""} />
            <span class="box" aria-hidden="true"></span>
            <span class="txt">${escapeHtml(v.name)} <span class="muted mono">${escapeHtml(v.key_preview)}</span></span>
            <span class="end">${escapeHtml(v.provider)}</span>
          </label>
          ${vaultActionControls(v)}
        </div>`
      )
      .join("");
    document.getElementById("liveSaved").innerHTML = `
      <label class="opt">
        <input type="radio" name="liveVault" value="new" ${state.liveVault === "new" ? "checked" : ""} />
        <span class="box" aria-hidden="true"></span>
        <span class="txt">${escapeHtml(t("drawer.vaultNewKey"))}</span>
        <span class="end">${liveVaults.length ? escapeHtml(t("drawer.vaultSavedCount", { count: liveVaults.length })) : ""}</span>
      </label>${savedRows}`;
    syncVaultError();
    syncVaultUi();
  }

  async function handleVaultActionClick(e) {
    const testBtn = e.target.closest("button[data-test-vault-id]");
    if (testBtn) {
      e.preventDefault();
      e.stopPropagation();
      const id = Number(testBtn.dataset.testVaultId);
      if (state.testingVaultIds.has(id)) return;
      setVaultActionError("");
      state.testingVaultIds.add(id);
      renderVaults();
      try {
        const res = await testMasterKey(id);
        state.vaultTests.set(id, res);
      } catch (err) {
        state.vaultTests.set(id, {
          ok: false,
          latency_ms: 0,
          detail: localizeErrorMessage(err?.message) || t("errMsg.connTimeout"),
        });
      } finally {
        state.testingVaultIds.delete(id);
        renderVaults();
      }
      return;
    }

    const delBtn = e.target.closest("button[data-delete-vault-id]");
    if (delBtn) {
      e.preventDefault();
      e.stopPropagation();
      const id = Number(delBtn.dataset.deleteVaultId);
      if (state.deletingVaultId === id) return;
      setVaultActionError("");
      clearTimeout(state.deleteVaultTimer);
      if (state.pendingDeleteVaultId !== id) {
        state.pendingDeleteVaultId = id;
        state.deleteVaultTimer = setTimeout(() => {
          state.pendingDeleteVaultId = null;
          renderVaults();
        }, BURN_CONFIRM_MS);
        renderVaults();
        return;
      }
      state.pendingDeleteVaultId = null;
      state.deletingVaultId = id;
      renderVaults();
      try {
        await deleteMasterKey(id);
        state.vaultTests.delete(id);
        await loadVaults();
      } catch (err) {
        setVaultActionError(localizeErrorMessage(err?.message) || t("vault.deleteErr"));
      } finally {
        state.deletingVaultId = null;
        renderVaults();
      }
    }
  }

  document.getElementById("vaultList")?.addEventListener("click", handleVaultActionClick);
  document.getElementById("liveSaved")?.addEventListener("click", handleVaultActionClick);

  async function loadVaults() {
    try {
      state.vaults = await fetchMasterKeys();
    } catch {
      state.vaults = [];
      document.getElementById("vaultList").innerHTML =
        `<div class="opt"><span class="txt muted">${escapeHtml(t("drawer.vaultLoadErr"))}</span></div>`;
      return;
    }
    renderVaults();
  }

  async function loadProviders() {
    try {
      state.providers = (await fetchProviders()).filter((p) => !LIVE_EXCLUDED.has(p.id));
    } catch {
      state.providers = [];
    }
    const select = document.getElementById("liveProvider");
    select.innerHTML = state.providers
      .map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`)
      .join("");
    if (state.providers.some((p) => p.id === "anthropic")) select.value = "anthropic";
    syncVaultUi();
  }

  bindSeg("vaultTabs", (v) => {
    setVaultActionError("");
    state.vaultMode = v;
    syncVaultUi();
  });

  document.getElementById("liveSaved").addEventListener("change", (e) => {
    if (e.target.name !== "liveVault") return;
    setVaultActionError("");
    state.liveVault = e.target.value;
    syncVaultUi();
  });

  document.getElementById("liveProvider").addEventListener("change", syncVaultUi);
  document.getElementById("liveKey").addEventListener("input", () => {
    if (state.vaultActionError) setVaultActionError("");
    syncVaultUi();
  });

  document.getElementById("liveKeyEye").addEventListener("click", (e) => {
    const input = document.getElementById("liveKey");
    const show = input.type === "password";
    input.type = show ? "text" : "password";
    const btn = e.currentTarget;
    btn.innerHTML = show ? EYE_OFF_ICON : EYE_ICON;
    btn.setAttribute("aria-pressed", String(show));
    btn.setAttribute("aria-label", show ? t("auth.hideKey") : t("auth.showKey"));
  });

  async function resolveMasterKeyId() {
    if (state.vaultMode === "mock") {
      const vault = document.querySelector('input[name="vault"]:checked');
      return vault ? Number(vault.value) : null;
    }
    if (state.liveVault !== "new") return Number(state.liveVault);

    const input = document.getElementById("liveKey");
    const raw = input.value.trim();
    if (!raw) throw new Error(t("drawer.vaultNeedLiveKey"));
    const providerId = document.getElementById("liveProvider").value;
    const provider = state.providers.find((p) => p.id === providerId);
    const master = await createMasterKey({
      name: `${provider ? provider.name : providerId} · Live`,
      provider: providerId,
      api_key: raw,
    });
    input.value = "";
    input.type = "password";
    state.liveVault = String(master.id);
    await loadVaults();
    return master.id;
  }

  function getCleanPublicUrl() {
    return String(state.publicUrl || "http://127.0.0.1:8000").replace(/\/+$/, "");
  }

  function syncPublicUrlUI() {
    const base = getCleanPublicUrl();

    const baseEl = document.getElementById("revealBaseUrlVal");
    if (baseEl) baseEl.textContent = `${base}/v1`;
    renderConfigSnippet();

    const epPill = document.getElementById("quickEndpointBtn");
    if (epPill && epPill.dataset.copiedLock !== "1") {
      epPill.title = t("nav.copyEndpointTitle", { url: base });
    }
  }

  async function copyText(value) {
    if (!value) return false;
    try {
      await navigator.clipboard.writeText(value);
      return true;
    } catch {
      const ta = document.createElement("textarea");
      ta.value = value;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      ta.remove();
      return ok;
    }
  }

  async function refresh() {
    if (!state.authenticated) return;
    try {
      const [keys, logs, projects] = await Promise.all([
        fetchKeys(),
        fetchLogs(50),
        fetchProjectAnalytics().catch(() => []),
      ]);
      if (!state.authenticated) return;
      state.keys = keys;
      state.logs = logs;
      state.projectAnalytics = Array.isArray(projects) ? projects : [];
      pruneRawKeys(keys);
      emitSavedKeys();
      syncPublicUrlUI();
      renderProjects();
      renderKeys();
      if (!state.logsPaused) {
        renderLogs(logs);
      }
    } catch (err) {
      if (err?.status === 401) return;
      console.error("Dashboard refresh error:", err);
    }
  }

  document.getElementById("createKeyForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = document.getElementById("formError");
    errEl.hidden = true;
    setVaultActionError("");

    const ttlInfo = getResolvedTtl();
    const budgetInfo = getResolvedBudget();
    const reqInfo = getResolvedReqLimit();
    const rpmInfo = getResolvedRpmLimit();
    const modelsInfo = getResolvedAllowedModels();
    if (!ttlInfo.valid || !budgetInfo.valid || !reqInfo.valid || !rpmInfo.valid || !modelsInfo.valid) {
      if (!ttlInfo.valid) errEl.textContent = t("drawer.errTtl");
      else if (!budgetInfo.valid) errEl.textContent = t("drawer.errBudget");
      else if (!reqInfo.valid) errEl.textContent = t("drawer.errReqLimit");
      else if (!rpmInfo.valid) errEl.textContent = t("drawer.errRpm");
      else errEl.textContent = t("drawer.errModels");
      errEl.hidden = false;
      syncCustomControls();
      return;
    }

    state.submitting = true;
    syncCustomControls();
    try {
      const masterKeyId = await resolveMasterKeyId();
      const projectTag = document.getElementById("keyProjectTag")?.value.trim() || null;
      const ownerEmail = document.getElementById("keyOwnerEmail")?.value.trim() || null;
      const created = await createKey({
        name: document.getElementById("keyName").value.trim() || "Burner Key",
        project_tag: projectTag,
        owner_email: ownerEmail,
        budget_limit_usd: budgetInfo.budget,
        ttl_minutes: ttlInfo.minutes,
        max_requests: reqInfo.maxRequests,
        rpm_limit: rpmInfo.rpmLimit,
        allowed_models: modelsInfo.models,
        master_key_id: masterKeyId,
      });

      state.rawKeys.set(created.id, created.api_key);
      saveRawKeys();
      showKeyBanner({
        title: t("banner.oneTime"),
        apiKey: created.api_key,
        allowedModels: created.allowed_models,
        provider: created.provider,
      });
      selectKeyInSimulator(created.api_key, created.provider);
      await refresh();
    } catch (err) {
      errEl.textContent = localizeErrorMessage(err?.message) || t("drawer.errCreate");
      errEl.hidden = false;
    } finally {
      state.submitting = false;
      syncCustomControls();
    }
  });

  document.getElementById("copyConfigSnippetBtn")?.addEventListener("click", async (e) => {
    const snippet = document.getElementById("configSnippet")?.textContent || "";
    if (!snippet) return;
    const btn = e.currentTarget;
    const ok = await copyText(snippet);
    clearTimeout(btn._copyTimer);
    btn.textContent = ok ? t("banner.copied") : t("banner.copyErr");
    btn.classList.toggle("is-copied", ok);
    btn._copyTimer = setTimeout(() => {
      btn.textContent = t("banner.copy");
      btn.classList.remove("is-copied");
    }, 1500);
  });

  document.getElementById("newKeyBanner").addEventListener("click", async (e) => {
    const row = e.target.closest(".reveal-row");
    if (!row) return;
    if (!e.target.closest(".reveal-copy") && !e.target.closest(".reveal-code")) return;

    const btn = row.querySelector(".reveal-copy");
    const kind = btn?.dataset.copyKind;
    const base = getCleanPublicUrl();
    const targetValue = kind === "key" ? latestCreatedKey : `${base}/v1`;

    if (!targetValue) return;
    const ok = await copyText(targetValue);
    if (btn) {
      clearTimeout(btn._copyTimer);
      btn.textContent = ok ? t("banner.copied") : t("banner.copyErr");
      btn.classList.toggle("is-copied", ok);
      btn._copyTimer = setTimeout(() => {
        btn.textContent = t("banner.copy");
        btn.classList.remove("is-copied");
      }, 1500);
    }
  });

  const quickEpBtn = document.getElementById("quickEndpointBtn");
  const quickEpText = document.getElementById("quickEndpointText");
  if (quickEpBtn && quickEpText) {
    quickEpBtn.addEventListener("click", async () => {
      const endpoint = `${getCleanPublicUrl()}/v1`;
      const ok = await copyText(endpoint);
      clearTimeout(quickEpBtn._copyTimer);
      quickEpBtn.dataset.copiedLock = "1";
      quickEpBtn.classList.toggle("is-copied", ok);
      quickEpText.textContent = ok ? t("nav.copied") : t("nav.copyError");
      quickEpBtn._copyTimer = setTimeout(() => {
        delete quickEpBtn.dataset.copiedLock;
        quickEpBtn.classList.remove("is-copied");
        quickEpText.textContent = t("nav.endpoint");
        syncPublicUrlUI();
      }, 1500);
    });
  }

  document.getElementById("sendToSimBtn").addEventListener("click", () => {
    if (!latestCreatedKey) return;
    selectKeyInSimulator(latestCreatedKey, latestCreatedProvider);
    closeDrawer();
    switchToSimulatorIfDashboard();
  });

  document.getElementById("closeBannerBtn").addEventListener("click", () => {
    document.getElementById("newKeyBanner").hidden = true;
  });

  const editModal = document.getElementById("editKeyModal");
  const editForm = document.getElementById("editKeyForm");
  const editErrEl = document.getElementById("editFormError");
  const saveEditBtn = document.getElementById("saveEditKeyBtn");

  function isEditModalOpen() {
    return editModal ? !editModal.hidden : false;
  }

  function closeEditModal() {
    state.editingKeyId = null;
    if (editModal) editModal.hidden = true;
    if (editErrEl) editErrEl.hidden = true;
  }

  function openEditModal(k) {
    if (!editModal || !k || k.is_revoked) return;
    state.editingKeyId = k.id;
    document.getElementById("editStatSpent").textContent = formatUsd4(k.spent_usd);
    document.getElementById("editStatBudget").textContent = formatUsd4(k.budget_limit_usd);
    document.getElementById("editStatRequests").textContent = k.max_requests
      ? `${Number(k.request_count || 0)} / ${Number(k.max_requests)}`
      : String(Number(k.request_count || 0));
    document.getElementById("editKeyLabel").value = k.name || "";
    document.getElementById("editKeyProjectTag").value = k.project_tag || "";
    document.getElementById("editAddBudget").value = "";
    document.getElementById("editMaxBudget").value = "";
    document.getElementById("editExtendHours").value = "";
    document.getElementById("editMaxRequests").value = k.max_requests ? String(k.max_requests) : "";
    document.getElementById("editRpmLimit").value = k.rpm_limit ? String(k.rpm_limit) : "";
    if (editErrEl) editErrEl.hidden = true;
    editModal.hidden = false;
    setTimeout(() => document.getElementById("editAddBudget")?.focus(), 40);
  }

  document.getElementById("closeEditModalBtn")?.addEventListener("click", closeEditModal);
  document.getElementById("cancelEditModalBtn")?.addEventListener("click", closeEditModal);
  editModal?.addEventListener("click", (e) => {
    if (e.target === editModal) closeEditModal();
    const qb = e.target.closest("button[data-quick-budget]");
    if (qb) {
      document.getElementById("editAddBudget").value = qb.dataset.quickBudget;
      document.getElementById("editMaxBudget").value = "";
      return;
    }
    const qh = e.target.closest("button[data-quick-hours]");
    if (qh) {
      document.getElementById("editExtendHours").value = qh.dataset.quickHours;
    }
  });

  document.getElementById("editAddBudget")?.addEventListener("input", () => {
    if (document.getElementById("editAddBudget").value.trim()) {
      document.getElementById("editMaxBudget").value = "";
    }
  });
  document.getElementById("editMaxBudget")?.addEventListener("input", () => {
    if (document.getElementById("editMaxBudget").value.trim()) {
      document.getElementById("editAddBudget").value = "";
    }
  });

  editForm?.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.editingKeyId) return;
    const targetKey = state.keys.find((k) => k.id === state.editingKeyId);
    if (editErrEl) editErrEl.hidden = true;

    const label = document.getElementById("editKeyLabel").value.trim();
    const projectTagRaw = document.getElementById("editKeyProjectTag").value.trim();
    const addBudgetRaw = document.getElementById("editAddBudget").value.trim();
    const maxBudgetRaw = document.getElementById("editMaxBudget").value.trim();
    const extendHoursRaw = document.getElementById("editExtendHours").value.trim();
    const maxReqRaw = document.getElementById("editMaxRequests").value.trim();
    const rpmRaw = document.getElementById("editRpmLimit").value.trim();

    if (addBudgetRaw && maxBudgetRaw) {
      editErrEl.textContent = t("edit.errBothBudget");
      editErrEl.hidden = false;
      return;
    }

    const payload = {
      label: label || (targetKey ? targetKey.name : "Burner Key"),
      project_tag: projectTagRaw || null,
      max_requests: null,
      rpm_limit: null,
    };

    if (addBudgetRaw) {
      const val = Number(addBudgetRaw);
      if (!Number.isFinite(val) || val <= 0) {
        editErrEl.textContent = t("edit.errNumeric");
        editErrEl.hidden = false;
        return;
      }
      payload.add_budget = val;
    } else if (maxBudgetRaw) {
      const val = Number(maxBudgetRaw);
      if (!Number.isFinite(val) || val <= 0) {
        editErrEl.textContent = t("edit.errNumeric");
        editErrEl.hidden = false;
        return;
      }
      if (targetKey && val + 1e-12 < Number(targetKey.spent_usd || 0)) {
        editErrEl.textContent = t("edit.errBudgetLow", {
          spent: `$${Number(targetKey.spent_usd || 0).toFixed(4)}`,
        });
        editErrEl.hidden = false;
        return;
      }
      payload.max_budget = val;
    }

    if (extendHoursRaw) {
      const hrs = Number(extendHoursRaw);
      if (!Number.isFinite(hrs) || hrs <= 0 || hrs > 720) {
        editErrEl.textContent = t("edit.errNumeric");
        editErrEl.hidden = false;
        return;
      }
      payload.extend_hours = hrs;
    }

    if (maxReqRaw) {
      const mr = Number(maxReqRaw);
      if (!Number.isFinite(mr) || !Number.isInteger(mr) || mr < 1 || mr > 1_000_000) {
        editErrEl.textContent = t("drawer.errReqLimit");
        editErrEl.hidden = false;
        return;
      }
      payload.max_requests = mr;
    }

    if (rpmRaw) {
      const rpm = Number(rpmRaw);
      if (!Number.isFinite(rpm) || !Number.isInteger(rpm) || rpm < 1 || rpm > 100_000) {
        editErrEl.textContent = t("drawer.errRpm");
        editErrEl.hidden = false;
        return;
      }
      payload.rpm_limit = rpm;
    }

    if (saveEditBtn) {
      saveEditBtn.disabled = true;
      saveEditBtn.textContent = t("edit.saving");
    }
    try {
      await updateKey(state.editingKeyId, payload);
      closeEditModal();
      await refresh();
    } catch (err) {
      editErrEl.textContent = localizeErrorMessage(err?.message) || t("edit.errSave");
      editErrEl.hidden = false;
    } finally {
      if (saveEditBtn) {
        saveEditBtn.disabled = false;
        saveEditBtn.textContent = t("edit.save");
      }
    }
  });

  const delModal = document.getElementById("confirmDeleteModal");
  const delTitleEl = document.getElementById("delModalTitle");
  const delBodyEl = document.getElementById("delModalBody");
  const delWarnEl = document.getElementById("delModalWarn");
  const delErrEl = document.getElementById("delModalError");
  const confirmDelBtn = document.getElementById("confirmDelBtn");

  function isDelModalOpen() {
    return delModal ? !delModal.hidden : false;
  }

  function closeDelModal() {
    state.deleteModalState = null;
    if (delModal) delModal.hidden = true;
    if (delErrEl) delErrEl.hidden = true;
  }

  function openSingleDeleteModal(k) {
    if (!delModal || !k || !isDeletableKey(k)) return;
    state.deleteModalState = { mode: "single", key: k };
    delTitleEl.textContent = t("delModal.titleSingle");
    delBodyEl.textContent = t("delModal.bodySingle", {
      id: String(k.id).padStart(3, "0"),
      name: k.name,
    });
    const hasHistory = Number(k.spent_usd || 0) > 0 || Number(k.request_count || 0) > 0;
    delWarnEl.textContent = t("delModal.spendWarn");
    delWarnEl.hidden = !hasHistory;
    delErrEl.hidden = true;
    confirmDelBtn.textContent = t("delModal.confirm");
    confirmDelBtn.disabled = false;
    delModal.hidden = false;
  }

  function openBulkDeleteModal() {
    const inactive = state.keys.filter(isDeletableKey);
    if (!delModal || !inactive.length) return;
    const hasHistory = inactive.some(
      (k) => Number(k.spent_usd || 0) > 0 || Number(k.request_count || 0) > 0
    );
    state.deleteModalState = { mode: "bulk", count: inactive.length, hasHistory };
    delTitleEl.textContent = t("delModal.titleBulk");
    delBodyEl.textContent = t("delModal.bodyBulk", { count: inactive.length });
    delWarnEl.textContent = t("delModal.spendWarnBulk");
    delWarnEl.hidden = !hasHistory;
    delErrEl.hidden = true;
    confirmDelBtn.textContent = t("delModal.confirm");
    confirmDelBtn.disabled = false;
    delModal.hidden = false;
  }

  document.getElementById("closeDelModalBtn")?.addEventListener("click", closeDelModal);
  document.getElementById("cancelDelModalBtn")?.addEventListener("click", closeDelModal);
  delModal?.addEventListener("click", (e) => {
    if (e.target === delModal) closeDelModal();
  });

  document.getElementById("clearInactiveBtn")?.addEventListener("click", openBulkDeleteModal);

  confirmDelBtn?.addEventListener("click", async () => {
    const ctx = state.deleteModalState;
    if (!ctx || state.deletingKeys) return;
    state.deletingKeys = true;
    delErrEl.hidden = true;
    confirmDelBtn.disabled = true;
    confirmDelBtn.textContent = t("delModal.deleting");
    syncClearInactiveBtn();
    try {
      if (ctx.mode === "single") {
        await deleteKey(ctx.key.id);
      } else {
        await deleteInactiveKeys();
      }
      closeDelModal();
      await refresh();
    } catch (err) {
      delErrEl.textContent = localizeErrorMessage(err?.message) || t("delModal.errDelete");
      delErrEl.hidden = false;
    } finally {
      state.deletingKeys = false;
      confirmDelBtn.disabled = false;
      confirmDelBtn.textContent = t("delModal.confirm");
      syncClearInactiveBtn();
    }
  });

  document.getElementById("keysTableBody").addEventListener("click", async (e) => {
    const tplBtn = e.target.closest("button[data-template]");
    if (tplBtn && !tplBtn.disabled) {
      const tpl = KEY_TEMPLATES[tplBtn.dataset.template];
      if (!tpl) return;
      tplBtn.disabled = true;
      try {
        const mockVault = state.vaults.find(isMockVault);
        const tplName = t(tpl.nameKey);
        const created = await createKey({
          name: tplName,
          budget_limit_usd: tpl.budget,
          ttl_minutes: tpl.ttl,
          max_requests: tpl.maxRequests ?? null,
          allowed_models: ALL_MODELS,
          master_key_id: mockVault ? Number(mockVault.id) : null,
        });
        state.rawKeys.set(created.id, created.api_key);
        saveRawKeys();
        showKeyBanner({
          title: t("banner.tplTitle", { name: tplName }),
          apiKey: created.api_key,
          allowedModels: created.allowed_models,
          provider: created.provider,
        });
        openDrawer();
        selectKeyInSimulator(created.api_key, created.provider);
        await refresh();
      } catch (err) {
        console.error("Template key create failed:", err);
      } finally {
        tplBtn.disabled = false;
      }
      return;
    }

    if (e.target.closest("button[data-open-drawer]")) {
      openDrawer();
      return;
    }

    if (e.target.closest("button[data-goto-all]")) {
      const allBtn = document.querySelector('#keyFilter button[data-val="all"]');
      allBtn.click();
      allBtn.focus();
      return;
    }

    const delKeyBtn = e.target.closest("button[data-delete-key-id]");
    if (delKeyBtn) {
      const row = state.keys.find((k) => k.id === Number(delKeyBtn.dataset.deleteKeyId));
      if (row) openSingleDeleteModal(row);
      return;
    }

    const editBtn = e.target.closest("button[data-edit-id]");
    if (editBtn) {
      const row = state.keys.find((k) => k.id === Number(editBtn.dataset.editId));
      if (row) openEditModal(row);
      return;
    }

    const configBtn = e.target.closest("button[data-config-id]");
    if (configBtn) {
      const row = state.keys.find((k) => k.id === Number(configBtn.dataset.configId));
      if (row) {
        const raw = rawKeyFor(row);
        showKeyBanner({
          title: raw
            ? t("banner.byokTitle", { id: String(row.id).padStart(3, "0") })
            : t("banner.byokMaskedTitle", { preview: row.key_preview }),
          apiKey: raw || "",
          allowedModels: row.allowed_models,
          provider: row.provider,
        });
        openDrawer();
        setTimeout(() => document.getElementById("newKeyBanner")?.scrollIntoView({ behavior: "smooth", block: "nearest" }), 90);
      }
      return;
    }

    const testBtn = e.target.closest("button[data-test-id]");
    if (testBtn) {
      const row = state.keys.find((k) => k.id === Number(testBtn.dataset.testId));
      const raw = row && rawKeyFor(row);
      if (raw) {
        selectKeyInSimulator(raw, row.provider);
        switchToSimulatorIfDashboard();
      }
      return;
    }

    const preview = e.target.closest("button.kpreview");
    if (preview) {
      copyKeyFromPreview(preview);
      return;
    }

    const btn = e.target.closest("button[data-burn-id]");
    if (!btn || btn.disabled) return;
    const id = Number(btn.dataset.burnId);
    clearTimeout(state.burnTimer);

    if (state.pendingBurnId !== id) {
      state.pendingBurnId = id;
      state.burnTimer = setTimeout(() => {
        state.pendingBurnId = null;
        renderKeys();
      }, BURN_CONFIRM_MS);
      renderKeys();
      return;
    }

    state.pendingBurnId = null;
    state.burningId = id;
    renderKeys();
    try {
      await revokeKey(id);
    } catch (err) {
      console.error("Revoke failed:", err);
    } finally {
      state.burningId = null;
      await refresh();
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (isDelModalOpen()) {
      closeDelModal();
      return;
    }
    if (isEditModalOpen()) {
      closeEditModal();
      return;
    }
    if (state.pendingClearLogs) {
      clearTimeout(state.clearLogsTimer);
      state.pendingClearLogs = false;
      syncLogClearBtn();
      return;
    }
    if (state.pendingRevokeAll) {
      clearTimeout(state.revokeAllTimer);
      state.pendingRevokeAll = false;
      syncRevokeAllBtn();
      return;
    }
    if (state.pendingBurnId !== null) {
      clearTimeout(state.burnTimer);
      state.pendingBurnId = null;
      renderKeys();
      return;
    }
    if (isDrawerOpen()) {
      closeDrawer();
    }
  });

  window.addEventListener("burner:activity", refresh);

  window.addEventListener("burner:sim-key", (e) => {
    const next = String(e.detail?.apiKey || "").trim();
    if (next === state.simKey) return;
    state.simKey = next;
    renderKeys();
  });

  const keysBody = document.getElementById("keysTableBody");
  keysBody.addEventListener("mouseover", (e) => {
    const el = e.target.closest("button.kpreview");
    if (el && el !== keyPopAnchor) showKeyPop(el);
  });
  keysBody.addEventListener("mouseout", (e) => {
    const el = e.target.closest("button.kpreview");
    if (el && !el.contains(e.relatedTarget) && document.activeElement !== el) hideKeyPop();
  });
  keysBody.addEventListener("focusin", (e) => {
    const el = e.target.closest("button.kpreview");
    if (el) showKeyPop(el);
  });
  keysBody.addEventListener("focusout", (e) => {
    if (e.target.closest("button.kpreview")) hideKeyPop();
  });
  keysBody.closest(".panel-body").addEventListener("scroll", hideKeyPop, { passive: true });
  window.addEventListener("resize", hideKeyPop);

  const authGate = document.getElementById("authGate");
  const authForm = document.getElementById("authLoginForm");
  const secretInput = document.getElementById("adminSecretInput");
  const secretEyeBtn = document.getElementById("adminSecretEye");
  const authErrorEl = document.getElementById("authError");
  const authSubmitBtn = document.getElementById("authSubmitBtn");
  const logoutBtn = document.getElementById("logoutBtn");

  let refreshTimer = null;
  let countdownTimer = null;

  function stopPolling() {
    if (refreshTimer !== null) {
      clearInterval(refreshTimer);
      refreshTimer = null;
    }
    if (countdownTimer !== null) {
      clearInterval(countdownTimer);
      countdownTimer = null;
    }
  }

  function startPolling() {
    stopPolling();
    refreshTimer = setInterval(refresh, 2000);
    countdownTimer = setInterval(() => tickCountdowns(false), 1000);
  }

  const exportCsvBtn = document.getElementById("exportCsvBtn");
  const exportCsvLabel = document.getElementById("exportCsvLabel");
  exportCsvBtn?.addEventListener("click", async () => {
    if (exportCsvBtn.disabled) return;
    exportCsvBtn.disabled = true;
    if (exportCsvLabel) exportCsvLabel.textContent = t("proj.csvBusy");
    try {
      await downloadLogsCsv();
      if (exportCsvLabel) exportCsvLabel.textContent = t("proj.csvDone");
      setTimeout(() => {
        if (exportCsvLabel) exportCsvLabel.textContent = t("proj.csvBtn");
      }, 1500);
    } catch (err) {
      console.error("CSV export failed:", err);
      if (exportCsvLabel) exportCsvLabel.textContent = t("proj.csvError");
      setTimeout(() => {
        if (exportCsvLabel) exportCsvLabel.textContent = t("proj.csvBtn");
      }, 1500);
    } finally {
      exportCsvBtn.disabled = false;
    }
  });

  document.getElementById("costsTableBody")?.addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-export-project]");
    if (!btn || btn.disabled) return;
    const tag = btn.dataset.exportProject || "";
    btn.disabled = true;
    try {
      await downloadLogsCsv(tag);
    } catch (err) {
      console.error("Project CSV export failed:", err);
    } finally {
      btn.disabled = false;
    }
  });

  function enterLoggedOutState(notice = "") {
    const wasAuthed = state.authenticated;
    state.authenticated = false;
    stopPolling();
    closeDelModal();
    closeEditModal();
    closeDrawer();
    state.keys = [];
    state.logs = [];
    state.vaults = [];
    state.vaultTests.clear();
    setVaultActionError("");
    state.projectAnalytics = [];
    state.projectsSig = "";
    state.logsSig = "";
    emitSavedKeys();
    renderProjects();
    renderKeys();
    renderLogs([]);
    document.body.dataset.auth = "locked";
    if (authGate) authGate.hidden = false;
    if (logoutBtn) logoutBtn.hidden = true;
    if (authErrorEl) {
      if (notice) {
        authErrorEl.textContent = notice;
        authErrorEl.hidden = false;
      } else {
        authErrorEl.hidden = true;
      }
    }
    if (secretInput && (wasAuthed || document.activeElement !== secretInput)) {
      setTimeout(() => secretInput.focus(), 40);
    }
  }

  async function enterAuthenticatedState(me) {
    state.authenticated = true;
    if (me?.public_url) {
      state.publicUrl = me.public_url;
    }
    state.plan = String(me?.plan || "community").toLowerCase();
    renderProjects();
    document.body.dataset.auth = "authenticated";
    if (authGate) authGate.hidden = true;
    if (logoutBtn) logoutBtn.hidden = false;
    if (authErrorEl) authErrorEl.hidden = true;
    syncPublicUrlUI();
    await Promise.all([loadProviders(), loadVaults(), loadAvailableModels()]);
    await refresh();
    startPolling();
    window.dispatchEvent(new CustomEvent("burner:authenticated"));
    window.dispatchEvent(new Event("resize"));
  }

  secretEyeBtn?.addEventListener("click", () => {
    if (!secretInput) return;
    const show = secretInput.type === "password";
    secretInput.type = show ? "text" : "password";
    secretEyeBtn.innerHTML = show ? EYE_OFF_ICON : EYE_ICON;
    secretEyeBtn.setAttribute("aria-pressed", String(show));
    secretEyeBtn.setAttribute("aria-label", show ? t("auth.hideKey") : t("auth.showKey"));
  });

  authForm?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const secret = (secretInput?.value || "").trim();
    if (!secret) return;
    if (authErrorEl) authErrorEl.hidden = true;
    if (authSubmitBtn) {
      authSubmitBtn.disabled = true;
      authSubmitBtn.classList.add("is-busy");
    }
    try {
      await adminLogin(secret);
      if (secretInput) {
        secretInput.value = "";
        secretInput.type = "password";
      }
      if (secretEyeBtn) {
        secretEyeBtn.innerHTML = EYE_ICON;
        secretEyeBtn.setAttribute("aria-pressed", "false");
        secretEyeBtn.setAttribute("aria-label", t("auth.showKey"));
      }
      const me = await fetchAdminMe();
      await enterAuthenticatedState(me);
    } catch (err) {
      if (authErrorEl) {
        if (err?.status === 401) {
          authErrorEl.textContent = t("auth.invalidSecret");
        } else if (err?.status === 429) {
          authErrorEl.textContent = t("auth.rateLimited", { sec: err.retryAfter || 60 });
        } else {
          authErrorEl.textContent = err?.message || t("auth.loginFailed");
        }
        authErrorEl.hidden = false;
      }
      secretInput?.select();
    } finally {
      if (authSubmitBtn) {
        authSubmitBtn.disabled = false;
        authSubmitBtn.classList.remove("is-busy");
      }
    }
  });

  logoutBtn?.addEventListener("click", async () => {
    await adminLogout().catch(() => {});
    clearRawKeys();
    enterLoggedOutState(t("auth.loggedOut"));
  });

  window.addEventListener("burner:unauthorized", () => {
    if (state.authenticated) {
      enterLoggedOutState(t("auth.sessionExpired"));
    } else if (document.body.dataset.auth !== "locked") {
      enterLoggedOutState();
    }
  });

  window.addEventListener("burner:lang-change", () => {
    applyStaticI18n(root);
    applyStaticI18n(document.getElementById("costs-root"));
    applyStaticI18n(document.getElementById("drawer-root"));
    applyStaticI18n(document.getElementById("modal-root"));
    rowSigs.clear();
    state.logsSig = "";
    state.projectsSig = "";
    syncLogPauseUi();
    syncLogClearBtn();
    syncPublicUrlUI();
    renderProjects();
    renderKeys();
    renderLogs();
    renderVaults();
    syncCustomControls();
    syncRevokeAllBtn();
    syncClearInactiveBtn();
    renderConfigSnippet();
  });

  applyStaticI18n(root);
  applyStaticI18n(document.getElementById("costs-root"));
  applyStaticI18n(document.getElementById("drawer-root"));
  applyStaticI18n(document.getElementById("modal-root"));
  syncPublicUrlUI();
  try {
    const me = await fetchAdminMe();
    await enterAuthenticatedState(me);
  } catch {
    enterLoggedOutState();
  }
}
