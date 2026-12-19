/**
 * 3rd-Party BYOK App Simulator + top bar view switcher.
 * Owner: Utku
 */

import {
  createKey,
  fetchModels,
  fetchProviders,
  revokeKey,
  sendMessage,
  sendMessageStream,
} from "./api.js";
import { applyStaticI18n, getLang, localizeErrorCode, localizeErrorMessage, t } from "./i18n.js";

const VIEW_STORAGE_KEY = "burner:view";
const DEFAULT_PROMPTS = new Set([
  "Merhaba, kodumu kısaca özetler misin?",
  "Hello, can you briefly summarize my code?",
]);

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

// "claude-3-5-haiku-20241022" -> "claude-3-5-haiku", "llama-3.3-70b-versatile" -> "llama-3.3-70b"
// (only for display; the API still needs the full id)
function modelLabel(model) {
  return String(model)
    .replace(/-\d{8}$/, "")
    .replace(/-(versatile|latest|instruct|preview)$/, "");
}

function setupViewToggle() {
  const buttons = document.querySelectorAll("button[data-view-mode]");

  function applyMode(mode) {
    document.body.dataset.view = mode;
    buttons.forEach((btn) =>
      btn.setAttribute("aria-pressed", String(btn.dataset.viewMode === mode))
    );
    try {
      localStorage.setItem(VIEW_STORAGE_KEY, mode);
    } catch {
      // storage unavailable: view just isn't remembered
    }
  }

  buttons.forEach((btn) =>
    btn.addEventListener("click", () => applyMode(btn.dataset.viewMode))
  );

  let saved = null;
  try {
    saved = localStorage.getItem(VIEW_STORAGE_KEY);
  } catch {
    saved = null;
  }
  applyMode(["dashboard", "simulator", "costs", "split"].includes(saved) ? saved : "dashboard");
}

export async function initSimulator() {
  setupViewToggle();

  const root = document.getElementById("simulator-root");
  if (!root) return;

  root.innerHTML = `
    <section class="panel sim">
      <header class="panel-head">
        <div class="panel-title-group">
          <h2 data-i18n="sim.title">Simülatör</h2>
          <span class="panel-subtitle" data-i18n="sim.sub">3. Parti Uygulama</span>
        </div>
      </header>

      <div class="sim-body">
        <div class="sim-controls">
          <div class="field">
            <label class="label" for="simApiKey"><span data-i18n="sim.apiKeyLabel">${escapeHtml(t("sim.apiKeyLabel"))}</span></label>
            <div class="sim-saved-row">
              <div id="simKeyCombo" class="key-combo">
                <input
                  id="simApiKey"
                  class="input mono key-combo-input"
                  type="text"
                  role="combobox"
                  aria-autocomplete="list"
                  aria-expanded="false"
                  aria-controls="simKeyMenu"
                  autocomplete="off"
                  spellcheck="false"
                  placeholder="brk_live_…"
                />
                <button
                  id="simKeyChevron"
                  type="button"
                  class="key-combo-toggle"
                  aria-label="${escapeHtml(t("sim.savedKeysLabel"))}"
                  data-i18n-aria="sim.savedKeysLabel"
                  aria-expanded="false"
                >
                  <svg viewBox="0 0 16 16" width="14" height="14" fill="none" aria-hidden="true">
                    <path d="M4 6l4 4 4-4" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
                  </svg>
                </button>
                <div id="simKeyMenu" class="key-combo-menu" role="listbox" hidden></div>
              </div>
              <button
                id="simNewKeyBtn"
                type="button"
                class="btn-new-key sim-new-btn"
                data-i18n-title="sim.newKeyTitle"
                title="${escapeHtml(t("sim.newKeyTitle"))}"
              >
                <svg viewBox="0 0 16 16" width="12" height="12" fill="none" aria-hidden="true">
                  <path d="M8 3.25v9.5M3.25 8h9.5" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/>
                </svg>
                <span data-i18n="sim.newKeyShort">${escapeHtml(t("sim.newKeyShort"))}</span>
              </button>
            </div>
          </div>
          <div class="sim-grid">
            <div class="field">
              <label class="label" for="simProvider"><span data-i18n="sim.provider">${escapeHtml(t("sim.provider"))}</span></label>
              <select id="simProvider" class="select">
                <option value="mock">Mock / Test</option>
              </select>
            </div>
            <div class="field">
              <label class="label" for="simModel"><span data-i18n="sim.model">${escapeHtml(t("sim.model"))}</span></label>
              <select id="simModel" class="select mono">
                <option value="gpt-4o-mini">gpt-4o-mini</option>
              </select>
              <input
                id="simCustomModel"
                class="input mono sim-custom-model"
                type="text"
                spellcheck="false"
                data-i18n-placeholder="sim.customModelPlaceholder"
                placeholder="${escapeHtml(t("sim.customModelPlaceholder"))}"
                hidden
              />
            </div>
          </div>

          <form id="simPromptForm" class="sim-prompt">
            <input
              id="simPromptInput"
              class="input"
              type="text"
              aria-label="${escapeHtml(t("sim.promptAria"))}"
              data-i18n-aria="sim.promptAria"
              data-i18n-placeholder="sim.promptPlaceholder"
              value="${escapeHtml(t("sim.defaultPrompt"))}"
              placeholder="${escapeHtml(t("sim.promptPlaceholder"))}"
            />
            <button id="simSendBtn" type="submit" class="btn-primary btn-send">
              <span data-i18n="sim.send">${escapeHtml(t("sim.send"))}</span>
            </button>
          </form>

          <div class="scen-group">
            <div class="scen-title" data-i18n="sim.secTestsTitle">${escapeHtml(t("sim.secTestsTitle"))}</div>
            <div class="scen">
              <button
                id="burnedKeyBtn"
                type="button"
                class="scen-btn"
                data-i18n-title="sim.burnedTitle"
                title="${escapeHtml(t("sim.burnedTitle"))}"
              >
                <span class="scen-badge err mono">401</span>
                <span class="scen-copy">
                  <span id="burnedKeyLabel" class="scen-label" data-i18n="sim.burnedBtn">${escapeHtml(t("sim.burnedBtn"))}</span>
                  <span class="scen-sub" data-i18n="sim.burnedSub">${escapeHtml(t("sim.burnedSub"))}</span>
                </span>
              </button>
              <button
                id="loopBugBtn"
                type="button"
                class="scen-btn"
                data-i18n-title="sim.loopTitle"
                title="${escapeHtml(t("sim.loopTitle"))}"
              >
                <span class="scen-badge err mono">402</span>
                <span class="scen-copy">
                  <span id="loopBtnLabel" class="scen-label" data-i18n="sim.loopBtn">${escapeHtml(t("sim.loopBtn"))}</span>
                  <span class="scen-sub" data-i18n="sim.loopSub">${escapeHtml(t("sim.loopSub"))}</span>
                </span>
              </button>
            </div>
          </div>
        </div>

        <div class="term">
          <header class="term-head">
            <span><span data-i18n="sim.console">${escapeHtml(t("sim.console"))}</span> <span class="term-sub" data-i18n="sim.consoleSub">${escapeHtml(t("sim.consoleSub"))}</span></span>
            <button id="clearConsoleBtn" type="button" class="btn-text" data-i18n="sim.clear">${escapeHtml(t("sim.clear"))}</button>
          </header>
          <div id="simConsole" class="console mono" aria-live="polite"></div>
        </div>
      </div>
    </section>
  `;
  applyStaticI18n(root);

  const CUSTOM_MODEL_VALUE = "__custom__";
  const keyCombo = document.getElementById("simKeyCombo");
  const keyChevron = document.getElementById("simKeyChevron");
  const keyMenu = document.getElementById("simKeyMenu");
  const simNewKeyBtn = document.getElementById("simNewKeyBtn");
  const keyInput = document.getElementById("simApiKey");
  const providerSelect = document.getElementById("simProvider");
  const modelSelect = document.getElementById("simModel");
  const customModelInput = document.getElementById("simCustomModel");
  const promptInput = document.getElementById("simPromptInput");
  const consoleEl = document.getElementById("simConsole");
  const loopBtn = document.getElementById("loopBugBtn");
  const loopLabel = document.getElementById("loopBtnLabel");
  const sendBtn = document.getElementById("simSendBtn");
  const sendLabel = sendBtn?.querySelector("span[data-i18n]");
  let isSending = false;
  let savedKeys = [];
  let menuOpen = false;
  let activeIdx = -1;
  let suppressNextFocusOpen = false;

  function getRemainingInfo(expiresAt) {
    if (!expiresAt) return { text: t("sim.noExpiry"), tone: "ok" };
    const ms = new Date(expiresAt).getTime() - Date.now();
    if (Number.isNaN(ms)) return { text: t("sim.noExpiry"), tone: "ok" };
    const mins = Math.floor(ms / 60_000);
    const tone = mins < 2 ? "crit" : mins < 10 ? "warn" : "ok";
    if (mins < 1) return { text: t("sim.timeLeft", { time: `<1${t("keys.unitMin")}` }), tone };
    if (mins < 60) return { text: t("sim.timeLeft", { time: `${mins}${t("keys.unitMin")}` }), tone };
    const hours = Math.floor(mins / 60);
    if (hours < 24) return { text: t("sim.timeLeft", { time: `${hours}${t("keys.unitHour")}` }), tone };
    const days = Math.floor(hours / 24);
    return { text: t("sim.timeLeft", { time: `${days}${t("keys.unitDay")}` }), tone };
  }

  function syncActiveOption() {
    if (!keyMenu) return;
    keyMenu.querySelectorAll(".key-combo-opt").forEach((el, idx) => {
      const isAct = idx === activeIdx;
      el.classList.toggle("is-active", isAct);
      if (isAct) {
        el.scrollIntoView({ block: "nearest" });
      }
    });
  }

  function renderSavedKeysMenu() {
    if (!keyMenu) return;
    if (!savedKeys.length) {
      activeIdx = -1;
      keyMenu.innerHTML = `<div class="key-combo-empty">${escapeHtml(t("sim.savedKeysEmpty"))}</div>`;
      return;
    }
    const currentKey = keyInput.value.trim();
    keyMenu.innerHTML = savedKeys
      .map((k, idx) => {
        const idTag = `#${String(k.id).padStart(3, "0")}`;
        const prov = k.provider || "mock";
        const { text, tone } = getRemainingInfo(k.expires_at);
        const isSelected = k.apiKey === currentKey;
        const isAct = idx === activeIdx;
        return `<button
          type="button"
          class="key-combo-opt${isSelected ? " is-selected" : ""}${isAct ? " is-active" : ""}"
          role="option"
          aria-selected="${String(isSelected)}"
          data-key-idx="${idx}"
        >
          <span class="key-combo-left">
            <span class="key-combo-id mono">${escapeHtml(idTag)}</span>
            <span class="key-combo-name">${escapeHtml(k.name)}</span>
            <span class="key-combo-prov">${escapeHtml(prov)}</span>
          </span>
          <span class="key-combo-ttl mono is-${tone}">
            <span class="key-combo-dot" aria-hidden="true"></span>
            <span>${escapeHtml(text)}</span>
          </span>
        </button>`;
      })
      .join("");
  }

  function openMenu() {
    if (!keyMenu || !keyCombo || !keyChevron) return;
    menuOpen = true;
    const currentKey = keyInput.value.trim();
    const selIdx = savedKeys.findIndex((k) => k.apiKey === currentKey);
    activeIdx = selIdx >= 0 ? selIdx : savedKeys.length ? 0 : -1;
    renderSavedKeysMenu();
    keyMenu.hidden = false;
    keyCombo.classList.add("is-open");
    keyInput.setAttribute("aria-expanded", "true");
    keyChevron.setAttribute("aria-expanded", "true");
    syncActiveOption();
  }

  function closeMenu() {
    if (!keyMenu || !keyCombo || !keyChevron) return;
    menuOpen = false;
    activeIdx = -1;
    keyMenu.hidden = true;
    keyCombo.classList.remove("is-open");
    keyInput.setAttribute("aria-expanded", "false");
    keyChevron.setAttribute("aria-expanded", "false");
  }

  function toggleMenu() {
    if (menuOpen) closeMenu();
    else openMenu();
  }

  function selectSavedKey(match) {
    if (!match) return;
    keyInput.value = match.apiKey;
    announceSimKey();
    keyInput.classList.remove("flash");
    void keyInput.offsetWidth;
    keyInput.classList.add("flash");
    if (match.provider) {
      if (providers.some((p) => p.id === match.provider)) {
        providerSelect.value = match.provider;
        renderModelOptions(match.provider, false);
      } else {
        pendingProvider = match.provider;
      }
    }
    closeMenu();
    if (document.activeElement !== keyInput) suppressNextFocusOpen = true;
    keyInput.focus();
  }

  function handleComboKeydown(e) {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      if (!menuOpen) {
        openMenu();
      } else if (savedKeys.length) {
        activeIdx = (activeIdx + 1) % savedKeys.length;
        syncActiveOption();
      }
      return;
    }
    if (e.key === "ArrowUp") {
      e.preventDefault();
      if (!menuOpen) {
        openMenu();
      } else if (savedKeys.length) {
        activeIdx = (activeIdx - 1 + savedKeys.length) % savedKeys.length;
        syncActiveOption();
      }
      return;
    }
    if (e.key === "Enter" && menuOpen && activeIdx >= 0 && savedKeys[activeIdx]) {
      e.preventDefault();
      selectSavedKey(savedKeys[activeIdx]);
      return;
    }
    if (e.key === "Escape" && menuOpen) {
      e.preventDefault();
      e.stopPropagation();
      closeMenu();
    }
  }

  simNewKeyBtn?.addEventListener("click", () => {
    closeMenu();
    window.dispatchEvent(new CustomEvent("burner:open-drawer"));
  });

  keyChevron?.addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();
    toggleMenu();
    if (document.activeElement !== keyInput) suppressNextFocusOpen = true;
    keyInput.focus();
  });

  keyInput.addEventListener("focus", () => {
    if (suppressNextFocusOpen) {
      suppressNextFocusOpen = false;
      return;
    }
    if (!menuOpen) openMenu();
  });

  keyInput.addEventListener("click", () => {
    if (!menuOpen) openMenu();
  });

  keyInput.addEventListener("keydown", handleComboKeydown);
  keyChevron?.addEventListener("keydown", handleComboKeydown);

  keyMenu?.addEventListener("mousedown", (e) => {
    const opt = e.target.closest("button[data-key-idx]");
    if (!opt) return;
    e.preventDefault();
    const idx = Number(opt.dataset.keyIdx);
    selectSavedKey(savedKeys[idx]);
  });

  keyMenu?.addEventListener("mousemove", (e) => {
    const opt = e.target.closest("button[data-key-idx]");
    if (!opt) return;
    const idx = Number(opt.dataset.keyIdx);
    if (idx !== activeIdx) {
      activeIdx = idx;
      syncActiveOption();
    }
  });

  document.addEventListener("pointerdown", (e) => {
    if (menuOpen && keyCombo && !keyCombo.contains(e.target)) {
      closeMenu();
    }
  });

  window.addEventListener("burner:saved-keys", (e) => {
    savedKeys = Array.isArray(e.detail?.keys) ? e.detail.keys : [];
    renderSavedKeysMenu();
  });

  setInterval(() => {
    if (savedKeys.length && menuOpen) renderSavedKeysMenu();
  }, 30_000);

  renderSavedKeysMenu();
  window.dispatchEvent(new CustomEvent("burner:request-saved-keys"));

  function setSendingState(sending) {
    isSending = sending;
    if (sendBtn) {
      sendBtn.disabled = sending;
      sendBtn.classList.toggle("is-busy", sending);
    }
    if (sendLabel) {
      sendLabel.textContent = sending ? t("sim.sending") : t("sim.send");
    }
  }

  let providers = [];
  let fallbackModels = ["gpt-4o-mini"];
  let pendingProvider = null;

  function syncCustomModelInput(focusInput = false) {
    const isCustom = modelSelect.value === CUSTOM_MODEL_VALUE;
    customModelInput.hidden = !isCustom;
    if (isCustom && focusInput) {
      customModelInput.focus();
    }
  }

  function getSelectedModel() {
    if (modelSelect.value === CUSTOM_MODEL_VALUE) {
      return customModelInput.value.trim();
    }
    return modelSelect.value.trim();
  }

  function renderModelOptions(providerId, preserveSelection = false) {
    const prev = preserveSelection ? modelSelect.value : "";
    const provider = providers.find((p) => p.id === providerId);
    const list =
      provider && Array.isArray(provider.models) && provider.models.length
        ? provider.models
        : fallbackModels;
    const opts = list
      .map((m) => `<option value="${escapeHtml(m)}">${escapeHtml(m)}</option>`)
      .join("");
    modelSelect.innerHTML = `${opts}<option value="${CUSTOM_MODEL_VALUE}">${escapeHtml(t("sim.customModelOpt"))}</option>`;
    if (prev && (prev === CUSTOM_MODEL_VALUE || list.includes(prev))) {
      modelSelect.value = prev;
    }
    syncCustomModelInput(false);
  }

  function renderProviderOptions(preferredProvider = null) {
    if (!providers.length) return;
    const current = preferredProvider || pendingProvider || providerSelect.value;
    providerSelect.innerHTML = providers
      .map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`)
      .join("");
    if (current && providers.some((p) => p.id === current)) {
      providerSelect.value = current;
    }
    pendingProvider = null;
    renderModelOptions(providerSelect.value, false);
  }

  async function loadSimModels() {
    try {
      const [provList, modelList] = await Promise.all([
        fetchProviders().catch(() => []),
        fetchModels().catch(() => []),
      ]);
      if (Array.isArray(modelList) && modelList.length) {
        fallbackModels = modelList;
      }
      if (Array.isArray(provList) && provList.length) {
        providers = provList;
        renderProviderOptions();
      } else {
        renderModelOptions(providerSelect.value, false);
      }
    } catch {
      // Keep fallback options
    }
  }

  providerSelect.addEventListener("change", () => {
    renderModelOptions(providerSelect.value, false);
  });
  modelSelect.addEventListener("change", () => {
    syncCustomModelInput(true);
  });

  window.addEventListener("burner:authenticated", () => {
    loadSimModels();
    window.dispatchEvent(new CustomEvent("burner:request-saved-keys"));
  });
  if (document.body.dataset.auth === "authenticated") {
    await loadSimModels();
  }

  let events = [];
  let loopTimer = null;
  let loopCount = 0;

  // Tell the dashboard what's in X-API-Key so its Test buttons know which key is loaded.
  const announceSimKey = () => {
    const val = keyInput.value.trim();
    if (menuOpen) renderSavedKeysMenu();
    window.dispatchEvent(
      new CustomEvent("burner:sim-key", { detail: { apiKey: val } })
    );
  };
  keyInput.addEventListener("input", announceSimKey);

  window.addEventListener("burner:select-key", (e) => {
    if (e.detail?.apiKey) {
      keyInput.value = e.detail.apiKey;
      announceSimKey();
      keyInput.classList.remove("flash");
      void keyInput.offsetWidth;
      keyInput.classList.add("flash");
    }
    const targetProvider = e.detail?.provider ? String(e.detail.provider) : null;
    if (targetProvider) {
      if (providers.some((p) => p.id === targetProvider)) {
        providerSelect.value = targetProvider;
        renderModelOptions(targetProvider, false);
      } else {
        pendingProvider = targetProvider;
      }
    }
  });

  function renderConsole() {
    if (!events.length) {
      consoleEl.innerHTML = `<div class="console-empty">${escapeHtml(t("sim.ready"))}</div>`;
      return;
    }

    consoleEl.innerHTML = events
      .map((ev) => {
        const cls = ev.info ? "info" : ev.ok ? "" : "err";
        const code = ev.info ? "SYS" : ev.status || "ERR";
        const tag =
          ev.info || ev.ok ? ev.tag : `${ev.tag} · ${localizeErrorCode(ev.errType)}`;
        return `
        <div class="ev ${cls}">
          <div class="ev-meta">
            <span class="code ${cls}">${escapeHtml(code)}</span>
            <span class="tag">${escapeHtml(tag)}</span>
            <span class="muted">${escapeHtml(modelLabel(ev.model))}</span>
            <span class="end">${ev.tokens ? `${ev.tokens} tok · ` : ""}${escapeHtml(ev.time)}</span>
          </div>
          <p>${escapeHtml(ev.text)}</p>
        </div>
      `;
      })
      .join("");
  }

  function pushEvent(entry) {
    events = [
      {
        time: new Date().toLocaleTimeString(getLang() === "en" ? "en-US" : "tr-TR", {
          hour12: false,
        }),
        ...entry,
      },
      ...events.slice(0, 29),
    ];
    renderConsole();
  }

  async function runProxyCall(targetModel, targetPrompt, tag, overrideKey = null) {
    const key = (overrideKey ?? keyInput.value).trim();
    if (!key) {
      pushEvent({
        ok: false,
        status: 0,
        errType: "NO_KEY",
        tag,
        model: targetModel,
        text: t("sim.noKey"),
      });
      return { ok: false, status: 0 };
    }

    try {
      const res = await sendMessage(key, targetModel, targetPrompt);
      if (res.ok) {
        const text =
          res.data?.choices?.[0]?.message?.content ||
          res.data?.content?.[0]?.text ||
          t("sim.okFallback");
        const usage = res.data?.usage || {};
        const tokens =
          usage.total_tokens ||
          (usage.prompt_tokens || 0) + (usage.completion_tokens || 0) ||
          (usage.input_tokens || 0) + (usage.output_tokens || 0);
        pushEvent({
          ok: true,
          status: res.status,
          tag,
          model: targetModel,
          tokens,
          text,
        });
      } else {
        const err = res.data?.error || {};
        pushEvent({
          ok: false,
          status: res.status,
          errType: err.code || err.type || "api_error",
          tag,
          model: targetModel,
          text: localizeErrorMessage(err.message) || t("sim.blockedFallback"),
        });
      }
      window.dispatchEvent(new CustomEvent("burner:activity"));
      return res;
    } catch (err) {
      pushEvent({
        ok: false,
        status: 0,
        errType: "NETWORK",
        tag,
        model: targetModel,
        text: err.message || t("sim.netFallback"),
      });
      return { ok: false, status: 0 };
    }
  }

  function stopLoop() {
    if (loopTimer) {
      clearInterval(loopTimer);
      loopTimer = null;
    }
    loopLabel.textContent = t("sim.loopBtn");
    loopBtn.classList.remove("is-running");
  }

  renderConsole();

  document.getElementById("simPromptForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const prompt = promptInput.value.trim();
    const targetModel = getSelectedModel();
    if (!prompt || loopTimer || isSending) return;
    if (!targetModel) {
      pushEvent({
        ok: false,
        status: 0,
        errType: "NO_MODEL",
        tag: t("sim.tagChat"),
        model: "-",
        text: t("sim.noModel"),
      });
      customModelInput.focus();
      return;
    }
    const key = keyInput.value.trim();
    if (!key) {
      pushEvent({
        ok: false,
        status: 0,
        errType: "NO_KEY",
        tag: t("sim.tagChat"),
        model: targetModel,
        text: t("sim.noKey"),
      });
      return;
    }

    setSendingState(true);
    const entry = {
      time: new Date().toLocaleTimeString(getLang() === "en" ? "en-US" : "tr-TR", {
        hour12: false,
      }),
      ok: true,
      status: 200,
      tag: t("sim.tagChat"),
      model: targetModel,
      tokens: 0,
      text: "",
    };
    events = [entry, ...events.slice(0, 29)];
    renderConsole();

    try {
      const res = await sendMessageStream(key, targetModel, prompt, {
        onDelta: (delta) => {
          entry.text += delta;
          renderConsole();
        },
      });
      entry.status = res.status;
      if (res.ok) {
        entry.ok = true;
        entry.tokens = res.tokens || 0;
        if (!entry.text) {
          entry.text = res.text || t("sim.okFallback");
        }
      } else {
        const err = res.data?.error || {};
        entry.ok = false;
        entry.errType = err.code || err.type || "api_error";
        entry.text = localizeErrorMessage(err.message) || t("sim.blockedFallback");
      }
      renderConsole();
      window.dispatchEvent(new CustomEvent("burner:activity"));
    } catch (err) {
      entry.ok = false;
      entry.status = 0;
      entry.errType = "NETWORK";
      entry.text = err?.message || t("sim.netFallback");
      renderConsole();
    } finally {
      setSendingState(false);
    }
  });

  const burnedBtn = document.getElementById("burnedKeyBtn");
  const burnedLabel = document.getElementById("burnedKeyLabel");
  burnedBtn.addEventListener("click", async () => {
    if (loopTimer || burnedBtn.disabled) return;
    const targetModel = getSelectedModel() || "gpt-4o-mini";
    burnedBtn.disabled = true;
    burnedLabel.textContent = t("sim.burning");
    try {
      const demo = await createKey({
        name: `401 Demo · ${t("sim.tagBurned")}`,
        budget_limit_usd: 0.005,
        ttl_minutes: 15,
        allowed_models: ["*"],
        master_key_id: null,
      });
      await revokeKey(demo.id);
      pushEvent({
        info: true,
        tag: t("sim.tagKill"),
        model: targetModel,
        text: t("sim.burnedInfo", {
          id: String(demo.id).padStart(3, "0"),
          preview: demo.key_preview,
        }),
      });
      window.dispatchEvent(new CustomEvent("burner:activity"));
      await runProxyCall(
        targetModel,
        t("sim.burnedPrompt"),
        t("sim.tagBurned"),
        demo.api_key
      );
    } catch (err) {
      pushEvent({
        ok: false,
        status: 0,
        errType: "DEMO",
        tag: t("sim.tagBurned"),
        model: targetModel,
        text: err.message || t("sim.burnedErr"),
      });
    } finally {
      burnedBtn.disabled = false;
      burnedLabel.textContent = t("sim.burnedBtn");
    }
  });

  loopBtn.addEventListener("click", () => {
    if (loopTimer) {
      stopLoop();
      return;
    }

    const targetModel = getSelectedModel();
    if (!targetModel) {
      pushEvent({
        ok: false,
        status: 0,
        errType: "NO_MODEL",
        tag: t("sim.tagLoop"),
        model: "-",
        text: t("sim.noModel"),
      });
      customModelInput.focus();
      return;
    }

    loopCount = 0;
    let inFlight = false;
    loopBtn.classList.add("is-running");

    loopTimer = setInterval(async () => {
      if (inFlight) return;
      inFlight = true;
      loopCount += 1;
      loopLabel.textContent = t("sim.loopStop", {
        count: String(loopCount).padStart(3, "0"),
      });
      const res = await runProxyCall(
        targetModel,
        t("sim.loopPrompt", { count: loopCount }),
        t("sim.tagLoop")
      );
      inFlight = false;
      if (!res.ok) {
        stopLoop();
      }
    }, 350);
  });

  window.addEventListener("burner:lang-change", () => {
    applyStaticI18n(root);
    const customOpt = modelSelect.querySelector(`option[value="${CUSTOM_MODEL_VALUE}"]`);
    if (customOpt) {
      customOpt.textContent = t("sim.customModelOpt");
    }
    if (DEFAULT_PROMPTS.has(promptInput.value.trim())) {
      promptInput.value = t("sim.defaultPrompt");
    }
    if (!loopTimer) {
      loopLabel.textContent = t("sim.loopBtn");
    }
    if (!burnedBtn.disabled) {
      burnedLabel.textContent = t("sim.burnedBtn");
    }
    if (sendLabel) {
      sendLabel.textContent = isSending ? t("sim.sending") : t("sim.send");
    }
    renderSavedKeysMenu();
    renderConsole();
  });

  window.addEventListener("burner:unauthorized", stopLoop);

  document.getElementById("clearConsoleBtn").addEventListener("click", () => {
    events = [];
    renderConsole();
  });
}
