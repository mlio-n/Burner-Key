/**
 * Page chrome: dark-first theme toggle (single-icon sun/moon) and
 * magnetic-snap draggable panel dividers.
 * Owner: Utku
 */

import { applyStaticI18n, getLang, t, toggleLang } from "./i18n.js";

const THEME_KEY = "burner:theme";
const SPLIT_KEY = "burner:split";
const DASH_SPLIT_KEY = "burner:dashSplit";

const DEFAULT_PCT = 50;
const MIN_PCT = 30;
const MAX_PCT = 70;
const SNAP_RADIUS_PX = 16;
const WIDE_QUERY = window.matchMedia("(min-width: 1280px)");

const SUN_ICON = `<svg viewBox="0 0 16 16" width="15" height="15" fill="none" aria-hidden="true">
  <circle cx="8" cy="8" r="3" stroke="currentColor" stroke-width="1.35"/>
  <path d="M8 1.75v1.4M8 12.85v1.4M1.75 8h1.4M12.85 8h1.4M3.58 3.58l.99.99M11.43 11.43l.99.99M12.42 3.58l-.99.99M4.57 11.43l-.99.99" stroke="currentColor" stroke-width="1.35" stroke-linecap="round"/>
</svg>`;

const MOON_ICON = `<svg viewBox="0 0 16 16" width="15" height="15" fill="none" aria-hidden="true">
  <path d="M13.2 9.65A5.5 5.5 0 0 1 6.35 2.8a5.5 5.5 0 1 0 6.85 6.85Z" stroke="currentColor" stroke-width="1.35" stroke-linejoin="round"/>
</svg>`;

function readStore(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeStore(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // storage unavailable: setting just isn't remembered
  }
}

/* ---------- Theme (Dark-first) ---------- */

function setupTheme() {
  const btn = document.getElementById("themeToggleBtn");
  if (!btn) return;

  function currentTheme() {
    return document.documentElement.dataset.theme === "light" ? "light" : "dark";
  }

  function apply(theme) {
    if (theme === "light") {
      document.documentElement.dataset.theme = "light";
      btn.innerHTML = MOON_ICON;
      btn.setAttribute("aria-label", t("nav.themeToDark"));
      btn.title = t("nav.themeToDark");
    } else {
      delete document.documentElement.dataset.theme;
      btn.innerHTML = SUN_ICON;
      btn.setAttribute("aria-label", t("nav.themeToLight"));
      btn.title = t("nav.themeToLight");
    }
  }

  apply(readStore(THEME_KEY) === "light" ? "light" : "dark");

  btn.addEventListener("click", () => {
    const next = currentTheme() === "dark" ? "light" : "dark";
    apply(next);
    writeStore(THEME_KEY, next);
  });

  window.addEventListener("burner:lang-change", () => apply(currentTheme()));
}

function setupLang() {
  const btn = document.getElementById("langToggleBtn");
  const sync = () => {
    const lang = getLang();
    document.documentElement.lang = lang;
    document.title = t("meta.title");
    if (btn) {
      btn.textContent = lang.toUpperCase();
      btn.title = t("nav.langToggleTitle");
      btn.setAttribute("aria-label", t("nav.langToggleTitle"));
    }
    applyStaticI18n(document);
  };
  sync();
  btn?.addEventListener("click", toggleLang);
  window.addEventListener("burner:lang-change", sync);
}

/* ---------- Magnetic-snap panel resizers ---------- */

function loadPct(key) {
  const raw = Number(readStore(key));
  if (Number.isFinite(raw) && raw >= MIN_PCT && raw <= MAX_PCT) return raw;
  return DEFAULT_PCT;
}

function bindResizer({ container, getLeftEl, handle, storageKey, isActive, applyCols }) {
  if (!container || !handle) return null;

  let pct = loadPct(storageKey);
  let frame = 0;
  let snapTimer = null;

  function flashSnap() {
    clearTimeout(snapTimer);
    handle.classList.remove("is-snapped");
    void handle.offsetWidth;
    handle.classList.add("is-snapped");
    snapTimer = setTimeout(() => handle.classList.remove("is-snapped"), 550);
  }

  function position() {
    const leftEl = getLeftEl();
    if (!isActive() || !leftEl) return;
    const cRect = container.getBoundingClientRect();
    const style = getComputedStyle(container);
    const gap = parseFloat(style.columnGap || "14") / 2;
    handle.style.left = `${leftEl.getBoundingClientRect().right - cRect.left + gap}px`;
    handle.setAttribute("aria-valuenow", String(Math.round(pct)));
  }

  function apply() {
    const active = isActive();
    applyCols(active, pct);
    handle.hidden = !active;
    position();
  }

  function schedule() {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(apply);
  }

  function computePctFromClientX(clientX) {
    const rect = container.getBoundingClientRect();
    const style = getComputedStyle(container);
    const padL = parseFloat(style.paddingLeft) || 0;
    const padR = parseFloat(style.paddingRight) || 0;
    const innerLeft = rect.left + padL;
    const innerWidth = Math.max(1, rect.width - padL - padR);
    const centerX = innerLeft + innerWidth / 2;

    if (Math.abs(clientX - centerX) <= SNAP_RADIUS_PX) {
      return { nextPct: DEFAULT_PCT, snapped: true };
    }
    const rawPct = ((clientX - innerLeft) / innerWidth) * 100;
    return {
      nextPct: Math.min(Math.max(rawPct, MIN_PCT), MAX_PCT),
      snapped: false,
    };
  }

  handle.addEventListener("pointerdown", (e) => {
    if (!isActive() || e.button !== 0) return;
    e.preventDefault();
    handle.setPointerCapture(e.pointerId);
    handle.classList.add("is-dragging");
    document.body.classList.add("is-resizing");

    const onMove = (ev) => {
      const prev = pct;
      const { nextPct, snapped } = computePctFromClientX(ev.clientX);
      pct = nextPct;
      if (snapped && prev !== DEFAULT_PCT) {
        flashSnap();
      }
      schedule();
    };

    const onUp = () => {
      handle.removeEventListener("pointermove", onMove);
      handle.removeEventListener("pointerup", onUp);
      handle.removeEventListener("pointercancel", onUp);
      handle.classList.remove("is-dragging");
      document.body.classList.remove("is-resizing");
      writeStore(storageKey, String(pct));
    };

    handle.addEventListener("pointermove", onMove);
    handle.addEventListener("pointerup", onUp);
    handle.addEventListener("pointercancel", onUp);
  });

  handle.addEventListener("keydown", (e) => {
    const step = e.shiftKey ? 5 : 1;
    if (e.key === "ArrowLeft") pct = Math.max(MIN_PCT, pct - step);
    else if (e.key === "ArrowRight") pct = Math.min(MAX_PCT, pct + step);
    else if (e.key === "Home") {
      pct = DEFAULT_PCT;
      flashSnap();
    } else {
      return;
    }
    e.preventDefault();
    schedule();
    writeStore(storageKey, String(pct));
  });

  handle.addEventListener("dblclick", () => {
    pct = DEFAULT_PCT;
    flashSnap();
    schedule();
    writeStore(storageKey, String(pct));
  });

  new MutationObserver(schedule).observe(document.body, {
    attributes: true,
    attributeFilter: ["data-view"],
  });
  WIDE_QUERY.addEventListener("change", schedule);
  window.addEventListener("resize", schedule);
  new ResizeObserver(() => position()).observe(container);

  apply();
  return schedule;
}

function setupResizers() {
  const ws = document.getElementById("workspace");
  const dashCol = document.getElementById("dashboard-col");
  const splitHandle = document.getElementById("splitResizer");

  bindResizer({
    container: ws,
    getLeftEl: () => dashCol,
    handle: splitHandle,
    storageKey: SPLIT_KEY,
    isActive: () => document.body.dataset.view === "split" && WIDE_QUERY.matches,
    applyCols: (active, pct) => {
      ws.style.gridTemplateColumns = active
        ? `minmax(0, ${pct}fr) minmax(0, ${100 - pct}fr)`
        : "";
    },
  });

  // #dashResizer is mounted asynchronously by dashboard.js inside .dash-main
  function initDashResizer() {
    const dashMain = document.querySelector("#dashboard-root .dash-main");
    const keysPanel = dashMain?.querySelector(".panel-keys");
    const dashHandle = document.getElementById("dashResizer");
    if (!dashMain || !keysPanel || !dashHandle) {
      requestAnimationFrame(initDashResizer);
      return;
    }

    bindResizer({
      container: dashMain,
      getLeftEl: () => keysPanel,
      handle: dashHandle,
      storageKey: DASH_SPLIT_KEY,
      isActive: () => document.body.dataset.view === "dashboard" && WIDE_QUERY.matches,
      applyCols: (active, pct) => {
        dashMain.style.gridTemplateColumns = active
          ? `minmax(0, ${pct}fr) minmax(0, ${100 - pct}fr)`
          : "";
      },
    });
  }

  initDashResizer();
}

export function initLayout() {
  setupLang();
  setupTheme();
  setupResizers();
}
