import { api } from "../api.js";
import { esc, plural, toast } from "../ui.js";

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
      if (value) lines.push(`${name}/${label}/${value}`);
      return `<div class="rec-role"><span>${label}</span><strong>${esc(value) || "Нет записей"}</strong></div>`;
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
    <p>Имидж — предварительно в воскресенье. Итоги по всем проектам — в понедельник. Сбор в 11:00 по Самаре.</p>
    ${enabled === false ? '<p>Автосбор отключён в настройках.</p>' : ""}</div>
    <button class="btn btn-primary" ${groups.length ? "" : "disabled"}>Скопировать список</button></div>
    <div class="rec-list">${cards}</div>
    <p>В скобках — календарные дни от первой нужной записи до воскресенья включительно. В предварительном списке Имиджа — до субботы.</p>
  </section>`;
  root.querySelector("button").onclick = async () => {
    try {
      await navigator.clipboard.writeText(groups.join("\n\n"));
      toast("success", "Список скопирован");
    } catch {
      const field = root.querySelector("textarea") || document.createElement("textarea");
      field.readOnly = true;
      field.value = groups.join("\n\n");
      root.querySelector(".rec-head").after(field);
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
