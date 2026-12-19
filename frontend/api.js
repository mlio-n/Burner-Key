/**
 * Thin API client shared by dashboard.js and simulator.js.
 * Works both when served from FastAPI (:8000) and standalone static server (:5173, Live Server).
 */

const isLocalHost =
  window.location.hostname === "127.0.0.1" ||
  window.location.hostname === "localhost";

export const API_BASE =
  !isLocalHost || window.location.port === "8000"
    ? ""
    : "http://127.0.0.1:8000";

async function requestJson(path, options = {}) {
  const { headers: optHeaders, credentials: optCredentials, ...restOptions } = options;
  const credentials = path.startsWith("/admin")
    ? "include"
    : (optCredentials ?? "same-origin");

  const res = await fetch(`${API_BASE}${path}`, {
    ...restOptions,
    credentials,
    headers: {
      "Content-Type": "application/json",
      ...(optHeaders || {}),
    },
  });

  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const code = data?.error?.code || null;
    const msg = data?.error?.message || data?.detail || `HTTP ${res.status}`;
    if (res.status === 401 && path.startsWith("/admin") && path !== "/admin/auth/login") {
      window.dispatchEvent(
        new CustomEvent("burner:unauthorized", { detail: { path, message: msg } })
      );
    }
    const err = new Error(msg);
    err.status = res.status;
    err.code = code;
    err.payload = data;
    err.retryAfter = res.headers.get("retry-after");
    throw err;
  }
  return data;
}

export function fetchHealth() {
  return requestJson("/health");
}

export function fetchAdminMe() {
  return requestJson("/admin/auth/me");
}

export function adminLogin(secret) {
  return requestJson("/admin/auth/login", {
    method: "POST",
    body: JSON.stringify({ secret }),
  });
}

export function adminLogout() {
  return requestJson("/admin/auth/logout", {
    method: "POST",
  });
}

export function fetchModels() {
  return requestJson("/admin/models");
}

export function fetchMasterKeys() {
  return requestJson("/admin/master-keys");
}

export function fetchProviders() {
  return requestJson("/admin/providers");
}

export function createMasterKey(payload) {
  return requestJson("/admin/master-keys", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function testMasterKey(id) {
  return requestJson(`/admin/master-keys/${id}/test`, {
    method: "POST",
  });
}

export function deleteMasterKey(id) {
  return requestJson(`/admin/master-keys/${id}`, {
    method: "DELETE",
  });
}

export function fetchKeys() {
  return requestJson("/admin/keys");
}

export function createKey(payload) {
  return requestJson("/admin/keys", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function updateKey(id, payload) {
  return requestJson(`/admin/keys/${id}`, {
    method: "PATCH",
    body: JSON.stringify(payload),
  });
}

export function revokeKey(id) {
  return requestJson(`/admin/keys/${id}/revoke`, {
    method: "POST",
  });
}

export function deleteKey(id) {
  return requestJson(`/admin/keys/${id}`, {
    method: "DELETE",
  });
}

export function deleteInactiveKeys() {
  return requestJson("/admin/keys/inactive", {
    method: "DELETE",
  });
}

export function fetchLogs(limit = 30) {
  return requestJson(`/admin/logs?limit=${limit}`);
}

export function clearLogs() {
  return requestJson("/admin/logs", {
    method: "DELETE",
  });
}

export function fetchProjectAnalytics() {
  return requestJson("/admin/analytics/projects");
}

export async function downloadLogsCsv(projectTag = "") {
  const qs = projectTag ? `?project_tag=${encodeURIComponent(projectTag)}` : "";
  const res = await fetch(`${API_BASE}/admin/export/csv${qs}`, {
    method: "GET",
    credentials: "include",
  });
  if (res.status === 401) {
    window.dispatchEvent(
      new CustomEvent("burner:unauthorized", {
        detail: { path: "/admin/export/csv", message: "Authentication required." },
      })
    );
    const err = new Error("Oturumunuz sona erdi.");
    err.status = 401;
    throw err;
  }
  if (!res.ok) {
    throw new Error(`CSV indirilemedi (HTTP ${res.status})`);
  }
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = projectTag ? `burner-key-${projectTag}.csv` : "burner-key-logs.csv";
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

export async function sendMessage(apiKey, model, message, extraBody = {}) {
  const res = await fetch(`${API_BASE}/v1/chat/completions`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${apiKey}`,
    },
    body: JSON.stringify({
      model,
      stream: false,
      messages: [{ role: "user", content: message }],
      ...extraBody,
    }),
  });

  const data = await res.json().catch(() => ({}));
  return { ok: res.ok, status: res.status, data };
}

export async function sendMessageStream(
  apiKey,
  model,
  message,
  { onDelta, extraBody = {} } = {}
) {
  const res = await fetch(`${API_BASE}/v1/chat/completions`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${apiKey}`,
    },
    body: JSON.stringify({
      model,
      stream: true,
      messages: [{ role: "user", content: message }],
      ...extraBody,
    }),
  });

  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    return { ok: false, status: res.status, data };
  }

  const contentType = (res.headers.get("content-type") || "").toLowerCase();
  if (!contentType.includes("text/event-stream") || !res.body) {
    const data = await res.json().catch(() => ({}));
    const text =
      data?.choices?.[0]?.message?.content || data?.content?.[0]?.text || "";
    if (text && typeof onDelta === "function") onDelta(text);
    const usage = data?.usage || {};
    const tokens =
      usage.total_tokens ||
      (usage.prompt_tokens || 0) + (usage.completion_tokens || 0) ||
      (usage.input_tokens || 0) + (usage.output_tokens || 0);
    return { ok: true, status: res.status, text, tokens, data };
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let fullText = "";
  let tokens = 0;

  const processLine = (rawLine) => {
    const line = rawLine.trim();
    if (!line.startsWith("data:")) return;
    const payloadStr = line.slice(5).trim();
    if (!payloadStr || payloadStr === "[DONE]") return;
    let payload;
    try {
      payload = JSON.parse(payloadStr);
    } catch {
      return;
    }
    const delta = payload?.choices?.[0]?.delta?.content;
    if (typeof delta === "string" && delta) {
      fullText += delta;
      if (typeof onDelta === "function") onDelta(delta);
    }
    const usage = payload?.usage;
    if (usage && typeof usage === "object") {
      const total =
        usage.total_tokens ||
        (usage.prompt_tokens || 0) + (usage.completion_tokens || 0) ||
        (usage.input_tokens || 0) + (usage.output_tokens || 0);
      if (total > 0) tokens = total;
    }
  };

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split(/\r?\n/);
    buffer = lines.pop() || "";
    for (const line of lines) {
      processLine(line);
    }
  }
  buffer += decoder.decode();
  if (buffer) {
    for (const line of buffer.split(/\r?\n/)) {
      processLine(line);
    }
  }

  return { ok: true, status: res.status, text: fullText, tokens };
}
