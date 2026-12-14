// Thin wrapper over the backend JSON API.
async function request(method, url, body, { stream = false, signal } = {}) {
  const opts = { method, signal, headers: {} };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  let resp;
  try {
    resp = await fetch(url, opts);
  } catch {
    throw new Error("Нет связи с сервером. Проверьте подключение и попробуйте ещё раз.");
  }
  if (resp.status === 204) return null;
  if (stream && resp.ok) return resp.body;
  const data = await resp.json().catch(() => null);
  if (resp.status === 401 && !url.startsWith("/api/auth/")) {
    window.dispatchEvent(new Event("auth:required"));
  }
  if (!resp.ok) {
    let msg = data?.detail ?? `Ошибка ${resp.status}`;
    if (Array.isArray(msg)) msg = msg.map((d) => d.msg?.replace(/^Value error, /, "")).join("; ");
    const err = new Error(msg);
    err.status = resp.status;
    throw err;
  }
  return data;
}

const qs = (o) => new URLSearchParams(Object.entries(o).filter(([, v]) => v !== undefined && v !== null && v !== "")).toString();

const listReads = new Map();
const LIST_FRESH_MS = 30_000;

export function clearListReads() {
  listReads.clear();
}

function readList(url, recent) {
  const saved = listReads.get(url);
  if (recent && saved && (saved.pending || Date.now() < saved.until)) return saved.promise;
  const entry = { pending: true, until: 0 };
  entry.promise = request("GET", url).then((data) => {
    entry.pending = false;
    entry.until = Date.now() + LIST_FRESH_MS;
    return data;
  }).catch((err) => {
    if (listReads.get(url) === entry) listReads.delete(url);
    throw err;
  });
  listReads.delete(url);
  listReads.set(url, entry);
  if (listReads.size > 8) listReads.delete(listReads.keys().next().value);
  return entry.promise;
}

async function changeList(method, url, body) {
  const result = await request(method, url, body);
  clearListReads();
  return result;
}

async function* taskUpdates(id, kind, day, signal) {
  const body = await request("GET", `/api/clients/${id}/task-details/${kind}?${qs({ day, stream: true })}`,
    undefined, { stream: true, signal });
  const reader = body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      const lines = (buffer + value).split("\n");
      buffer = lines.pop();
      for (const line of lines) if (line.trim()) yield JSON.parse(line);
    }
    if (buffer.trim()) yield JSON.parse(buffer);
  } finally {
    reader.releaseLock();
  }
}

export const admin = {
  overview: () => request("GET", "/api/admin/overview"),
  users: () => request("GET", "/api/admin/users"),
  createUser: (body) => request("POST", "/api/admin/users", body),
  updateUser: (id, body) => request("PUT", `/api/admin/users/${id}`, body),
  setPassword: (id, body) => request("POST", `/api/admin/users/${id}/password`, body),
  logoutUser: (id) => request("POST", `/api/admin/users/${id}/logout`),
  deleteUser: (id) => request("DELETE", `/api/admin/users/${id}`),
  generatePassword: () => request("GET", "/api/admin/generate-password"),
  events: (params = {}) => request("GET", `/api/admin/events?${qs(params)}`),
  sessions: (params = {}) => request("GET", `/api/admin/sessions?${qs(params)}`),
  endSession: (sid) => request("POST", `/api/admin/sessions/${encodeURIComponent(sid)}/end`),
};

export const api = {
  recognition: (week) => request("GET", `/api/recognition?${qs({ week })}`),
  refreshRecognition: (week) => request("POST", `/api/recognition/refresh?${qs({ week })}`),
  recognitionExpenses: (week, signal) =>
    request("GET", `/api/recognition/expenses?${qs({ week })}`, undefined, { signal }),
  me: () => request("GET", "/api/auth/me"),
  login: (body) => request("POST", "/api/auth/login", body),
  logout: () => request("POST", "/api/auth/logout"),
  dashboard: (day, recent = false) => readList(`/api/dashboard${day ? `?${qs({ day })}` : ""}`, recent),
  clients: (recent = false) => readList("/api/clients", recent),
  client: (id) => request("GET", `/api/clients/${id}`),
  createClient: (body) => changeList("POST", "/api/clients", body),
  updateClient: (id, body) => changeList("PUT", `/api/clients/${id}`, body),
  deleteClient: (id) => changeList("DELETE", `/api/clients/${id}`),
  testConnection: (body) => request("POST", "/api/clients/test", body),
  syncClient: (id) => changeList("POST", `/api/clients/${id}/sync`),
  syncAll: () => changeList("POST", "/api/sync"),
  syncStatus: () => request("GET", "/api/sync/status"),
  snapshot: (id, day) => request("GET", `/api/clients/${id}/snapshot${day ? `?${qs({ day })}` : ""}`),
  taskUpdates,
  signalDetails: (id, day, signal) => request("GET", `/api/clients/${id}/signal-details/${day}`, undefined, { signal }),
  loadReport: (id, day) => changeList("POST", `/api/clients/${id}/report/${day}`),
  updateMetrics: (id, day, body) => changeList("PATCH", `/api/clients/${id}/metrics/${day}`, body),
  settings: () => request("GET", "/api/settings"),
  saveSettings: (body) => request("PUT", "/api/settings", body),
};

