import { api } from "./api.js";
import { fmtDay, html, icon, mount } from "./ui.js";

const CATEGORIES = [["development", "Задачи развития"], ["organizational", "Организационные"], ["control", "Контрольные"]];
const METHODS = [["audio", "Через аудио"], ["manual", "Вручную"], ["empty", "Без результата"], ["unknown", "Не удалось проверить"]];
const TITLES = {
  tasks: "Задачи этой недели",
  tasks_prev: "Задачи прошлой недели",
  daily_tasks_detail: "Задачи, созданные за день",
  signals: "Сигналы по филиалам",
};

export function detailLink(kind, value, counts, className = "") {
  const tooltip = counts ? CATEGORIES.map(([key, label]) => `${label} — ${counts[key]}`).join("\n") : "";
  const title = TITLES[kind] + (tooltip ? `\n${tooltip}` : "");
  return html`<button type="button" class="detail-link ${className}" data-act="${kind}" aria-haspopup="dialog"
    aria-expanded="false" title="${title}" aria-label="${title}">${value}</button>`;
}

function taskRow(task, kind) {
  const daily = kind === "daily_tasks_detail";
  const metric = task.metric || "—";
  const dynamics = task.dynamics;
  const method = METHODS.find(([key]) => key === task.result)?.[1];
  return html`<li class="report-row">
    <div class="report-person">
      <b>${task.person || "Сотрудник не указан"}</b>
      ${daily ? "" : method ? html`<small>${method}</small>` : task.status == null
        ? html`<small>Статус на эту дату неизвестен</small>` : ""}
    </div>
    <div class="task-metric">
      ${task.category === "organizational" && !daily ? "" : metric}
      ${!daily && task.metric && task.category !== "organizational" && Object.hasOwn(task, "dynamics")
        ? html`<span class="metric-trend ${dynamics?.trend || "neutral"}">${dynamics
          ? `${dynamics.before} → ${dynamics.after}` : "Нет данных для сравнения"}</span>` : ""}
      ${Object.hasOwn(task, "followup") ? html`<small>${task.followup == null
        ? "Задачу на эту неделю не удалось проверить"
        : task.followup ? "На эту неделю поставлена задача развития" : "На эту неделю задачи развития нет"}</small>` : ""}
    </div>
    <time datetime="${task.assigned_day || ""}" title="Дата назначения">${fmtDay(task.assigned_day) || "—"}</time>
  </li>`;
}

function renderTasks(report, kind, pending) {
  const start = report.week_start;
  const day = start ? new Date(`${start}T00:00:00Z`) : null;
  if (day) day.setUTCDate(day.getUTCDate() + 6);
  const dates = day ? `${fmtDay(start)}–${fmtDay(day.toISOString().slice(0, 10))}` : fmtDay(report.day);
  return html`<div class="report-period">${dates}</div>
    ${report.items == null ? html`<div class="report-note">Список задач недоступен.</div>` : html`
      ${report.displayed_total != null && report.displayed_total !== report.items.length
        ? html`<div class="report-note">В сводке ${report.displayed_total}, в доступном списке ${report.items.length}.</div>` : ""}
      ${report.reconstructed ? html`<div class="report-note">Список восстановлен по данным Оптимайзера.</div>` : ""}
      ${report.results ? html`<div class="report-results">
        <b>Результаты завершённых задач</b>
        <div>${METHODS.map(([key, label]) => html`<span>${label} — ${report.results[key]}</span>`)}</div>
        ${pending ? html`<small class="report-loading">Уточняем записи и динамику…</small>` : ""}
      </div>` : ""}
      ${CATEGORIES.map(([key, label]) => {
        const tasks = report.items.filter((task) => task.category === key);
        return html`<section class="report-group">
          <h4>${label} <span>${tasks.length}</span></h4>
          ${tasks.length ? html`<ul>${tasks.map((task) => taskRow(task, kind))}</ul>`
            : html`<div class="report-note">Нет задач</div>`}
        </section>`;
      })}`}`;
}

function renderSignals(report) {
  return html`<div class="report-period">${fmtDay(report.day)} · разобрано / всего</div>
    ${!report.roster_available ? html`<div class="report-note">Полный список филиалов недоступен.</div>` : ""}
    ${report.branches.length ? html`<ul class="signal-breakdown">${report.branches.map((branch) => html`
      <li><b>${branch.name}</b>${branch.total == null
        ? html`<span class="report-note" title="Оптимайзер не вернул данные за эту дату">— · нет данных</span>`
        : html`<span>${branch.done} / ${branch.total}</span>`}</li>`)}</ul>`
      : report.roster_available ? html`<div class="report-note">Нет филиалов.</div>` : ""}`;
}

const reports = new Map();
const CACHE_MS = 120_000;
const CACHE_LIMIT = 16;

function cachedReport(client, kind, day) {
  const snapshot = client.snapshot;
  const key = JSON.stringify([client.id, kind, day, snapshot?.day, snapshot?.fetched_at, client.last_sync_at,
    client.needs_report, snapshot?.extras?.[kind], snapshot?.metric_overrides]);
  const saved = reports.get(key);
  if (saved && saved.expires > Date.now()) {
    reports.delete(key);
    reports.set(key, saved);
    return saved;
  }
  const entry = { report: null, loading: true, expires: Infinity, listeners: new Set(), controller: new AbortController() };
  reports.set(key, entry);
  if (reports.size > CACHE_LIMIT) {
    const oldest = reports.keys().next().value;
    reports.get(oldest).controller.abort();
    reports.delete(oldest);
  }
  loadReport(entry, client.id, kind, day);
  return entry;
}

async function loadReport(entry, id, kind, day) {
  const signal = entry.controller.signal;
  const notify = () => entry.listeners.forEach((listener) => listener());
  try {
    if (kind === "signals") {
      entry.report = await api.signalDetails(id, day, signal);
      return;
    }
    let complete = false;
    for await (const update of api.taskUpdates(id, kind, day, signal)) {
      if (update.report) {
        entry.report = update.report;
        entry.refreshPending = update.refresh_pending;
      }
      if (update.task && entry.report?.items?.[update.index]) {
        Object.assign(entry.report.items[update.index], update.task);
        entry.report.results = update.results;
      }
      if (update.complete) complete = true;
      notify();
    }
    if (!complete) throw new Error("Связь прервалась.");
  } catch (err) {
    entry.error = err;
  } finally {
    entry.loading = false;
    entry.expires = entry.error ? 0 : Date.now() + (entry.refreshPending ? 3000 : CACHE_MS);
    notify();
  }
}

let activePopover;

export function closeReportDetails() {
  activePopover?.close();
}

export function clearReportDetails() {
  closeReportDetails();
  for (const entry of reports.values()) entry.controller.abort();
  reports.clear();
}

export function repositionReportDetails() {
  activePopover?.place();
}

export function openReportDetails(client, kind, day, anchor, findAnchor, keyboard = false) {
  if (activePopover?.anchor() === anchor) {
    activePopover.close(true);
    return;
  }
  closeReportDetails();
  const entry = cachedReport(client, kind, day);
  const panel = document.createElement("section");
  panel.className = `report-popover ${kind === "signals" ? "signal-popover" : ""}`;
  panel.id = "report-popover";
  panel.setAttribute("role", "dialog");
  panel.setAttribute("aria-labelledby", "report-popover-title");
  mount(panel, html`<header class="report-popover-head">
    <div><h3 id="report-popover-title">${TITLES[kind]}</h3><div class="report-client">${client.name}</div></div>
    <button type="button" class="icon-btn" aria-label="Закрыть">${icon("x")}</button>
  </header>
  <div class="report-popover-body"></div>`);
  document.getElementById("modal-root").append(panel);
  const body = panel.querySelector(".report-popover-body");
  const closeButton = panel.querySelector("button");
  const getAnchor = () => anchor.isConnected ? anchor : findAnchor();
  let frame = 0;
  let closed = false;

  function place() {
    const target = getAnchor();
    if (!target) { close(); return; }
    const rect = target.getBoundingClientRect();
    const width = document.documentElement.clientWidth;
    const height = document.documentElement.clientHeight;
    const inset = 12;
    const gap = 8;
    if (rect.bottom < 0 || rect.top > height || rect.right < 0 || rect.left > width) { close(); return; }
    const below = height - rect.bottom - inset - gap;
    const above = rect.top - inset - gap;
    const ideal = Math.min(kind === "signals" ? 350 : 460, height * 0.62);
    const opensBelow = below >= ideal || below >= above;
    panel.style.maxHeight = `${Math.max(0, Math.min(ideal, opensBelow ? below : above))}px`;
    panel.style.left = `${Math.max(inset, Math.min(rect.left, width - panel.offsetWidth - inset))}px`;
    panel.style.top = `${opensBelow ? rect.bottom + gap : rect.top - gap - panel.offsetHeight}px`;
    panel.dataset.position = opensBelow ? "below" : "above";
    target.setAttribute("aria-expanded", "true");
    target.setAttribute("aria-controls", panel.id);
  }

  function draw() {
    const scroll = body.scrollTop;
    const counts = client.snapshot?.extras?.[kind]?.counts;
    mount(body, html`
      ${entry.report ? kind === "signals" ? renderSignals(entry.report) : renderTasks(entry.report, kind, entry.loading)
        : entry.loading ? html`
          ${counts ? html`<div class="report-preview">${CATEGORIES.map(([key, label]) =>
            html`<span>${label} <b>${counts[key]}</b></span>`)}</div>` : ""}
          <div class="report-note" role="status">Получаем список…</div>` : ""}
      ${entry.error ? html`<div class="report-note" role="alert">Не удалось загрузить ${entry.report ? "часть данных" : "подробности"}.</div>` : ""}
    `);
    body.scrollTop = scroll;
    place();
  }

  function onUpdate() {
    if (frame) return;
    frame = requestAnimationFrame(() => {
      frame = 0;
      if (!closed) draw();
    });
  }

  function onPointerDown(event) {
    if (!panel.contains(event.target) && !getAnchor()?.contains(event.target)) close();
  }
  function onKeyDown(event) {
    if (event.key !== "Escape" || event.defaultPrevented) return;
    event.preventDefault();
    close(true);
  }
  function onScroll(event) {
    if (!panel.contains(event.target)) place();
  }
  function close(restoreFocus = false) {
    if (closed) return;
    closed = true;
    activePopover = null;
    const target = getAnchor();
    target?.setAttribute("aria-expanded", "false");
    target?.removeAttribute("aria-controls");
    if (restoreFocus) target?.focus({ preventScroll: true });
    cancelAnimationFrame(frame);
    entry.listeners.delete(onUpdate);
    document.removeEventListener("pointerdown", onPointerDown, true);
    document.removeEventListener("keydown", onKeyDown);
    window.removeEventListener("resize", place);
    window.removeEventListener("scroll", onScroll, true);
    panel.removeAttribute("id");
    panel.removeAttribute("aria-labelledby");
    panel.querySelector("h3").removeAttribute("id");
    panel.inert = true;
    panel.setAttribute("aria-hidden", "true");
    panel.classList.add("is-closing");
    setTimeout(() => panel.remove(), 140);
  }
  activePopover = { anchor: getAnchor, close, place };
  closeButton.onclick = () => close(true);
  entry.listeners.add(onUpdate);
  document.addEventListener("pointerdown", onPointerDown, true);
  document.addEventListener("keydown", onKeyDown);
  window.addEventListener("resize", place);
  window.addEventListener("scroll", onScroll, { capture: true, passive: true });
  draw();
  if (keyboard && !closed) closeButton.focus({ preventScroll: true });
}
