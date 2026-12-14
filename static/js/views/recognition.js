import { api } from "../api.js";
import { esc, icon, plural, toast } from "../ui.js";

const roles = { doctors: "врачи", consultants: "консультанты" };
const statusText = {
  missing: "Клиент не добавлен",
  disabled: "Клиент отключён",
  waiting: "Ожидает сбора по расписанию",
  pending: "Загружаем историю выдач…",
  loading: "Оптимайзер ещё не вернул данные…",
  paused: "Автосбор отключён",
  error: "Не удалось получить историю. Повтор через 15 минут",
};

const displayDate = (date) => date.slice(0, 10).split("-").reverse().join(".");

export function formatDates({ dates, span }, weekStart, weekEnd) {
  if (!dates.length) return "";
  const full = weekStart.slice(0, 7) !== weekEnd.slice(0, 7);
  const days = dates.map(date => full ? displayDate(date) : Number(date.slice(-2)));
  return `${days.join(", ")} (за ${plural(span, "день", "дня", "дней")})`;
}

function paint(root, { projects, enabled, week_start: start, week_end: end }) {
  const groups = [];
  const cards = projects.map(({name, slot, result, status, preliminary}) => {
    const lines = [];
    const loading = status === "pending" || status === "loading";
    const showStatus = status !== "ready";
    const rows = result ? Object.entries(roles).map(([key, label]) => {
      const value = formatDates(result[key], start, end);
      const line = value && `${name}/${label}/${value}`;
      if (line) lines.push(line);
      return `<div class="rec-role"><span>${label}</span><strong>${esc(value) || "Нет записей"}</strong>
        ${line ? `<button type="button" class="btn btn-ghost btn-sm rec-copy" data-copy-text="${esc(line)}"
          title="Скопировать строку" aria-label="Скопировать строку: ${esc(name)}, ${label}">
          ${icon("copy")}<span>Скопировать</span></button>` : ""}</div>`;
    }).join("") : "";
    const message = showStatus ? `<small role="status" class="${loading ? "report-loading" : "rec-status"}">${esc(statusText[status])}</small>` : "";
    if (lines.length) groups.push(lines.join("\n"));
    return `<article><header><h2>${esc(name)}</h2>
      <time datetime="${esc(slot)}">${displayDate(slot)} · 11:00</time>
      ${preliminary ? '<small class="rec-preliminary">Предварительно, по субботу</small>' : ""}</header>
      <div class="rec-results">${rows}${message}</div></article>`;
  }).join("");
  root.innerHTML = `<section class="recognition">
    <div class="rec-head"><div><h1>Распознавание</h1>
    <p>Неделя <strong>${displayDate(start)} — ${displayDate(end)}</strong></p>
    ${enabled === false ? '<p>Автосбор отключён в настройках.</p>' : ""}</div>
    <button type="button" class="btn btn-primary" data-copy-text="${esc(groups.join("\n\n"))}"
      ${groups.length ? "" : "disabled"}>Скопировать список</button></div>
    <div class="rec-list">${cards}</div>
  </section>`;
  root.querySelector(".recognition").onclick = async (event) => {
    const button = event.target.closest("button[data-copy-text]");
    if (!button || button.disabled) return;
    const text = button.dataset.copyText;
    try {
      await navigator.clipboard.writeText(text);
      toast("success", button.classList.contains("rec-copy") ? "Строка скопирована" : "Список скопирован");
    } catch {
      const anchor = button.closest(".rec-role, .rec-head");
      const field = root.querySelector(".rec-copy-fallback") || document.createElement("textarea");
      field.className = "rec-copy-fallback";
      field.readOnly = true;
      field.setAttribute("aria-label", "Текст для копирования");
      field.value = text;
      anchor.after(field);
      field.select();
      toast("info", "Скопируйте выделенный текст");
    }
  };
}

export async function render(root) {
  let data = await api.recognition();
  paint(root, data);
  let stopped = false;
  let timer;
  async function poll() {
    try {
      const next = await api.recognition();
      if (!stopped && JSON.stringify(next) !== JSON.stringify(data)) {
        data = next;
        paint(root, data);
      }
    } catch { /* Keep the last successful view during a disconnect. */ }
    if (!stopped) timer = setTimeout(poll, 30000);
  }
  timer = setTimeout(poll, 30000);
  return () => { stopped = true; clearTimeout(timer); };
}
