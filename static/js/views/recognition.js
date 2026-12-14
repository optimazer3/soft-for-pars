import { api } from "../api.js";
import { esc, plural, toast } from "../ui.js";

const roles = { doctors: "врачи", consultants: "консультанты" };
const statusText = {
  missing: "Клиент не добавлен",
  disabled: "Клиент отключён",
  waiting: "Ожидает сбора",
  pending: "Ожидает сбора по расписанию",
  error: "Не удалось получить историю. Повтор через 15 минут",
};

export function formatDates({ dates, span }, slot) {
  if (!dates.length) return "";
  const month = slot.slice(0, 7);
  const full = dates.some(date => date.slice(0, 7) !== month);
  const days = dates.map(date => full ? date.split("-").reverse().join(".") : Number(date.slice(-2)));
  return `${days.join(", ")} (за ${plural(span, "день", "дня", "дней")})`;
}

function paint(root, { projects, enabled }) {
  const groups = [];
  const cards = projects.map(({name, slot, result, status}) => {
    const lines = [];
    const rows = result ? Object.entries(roles).map(([key, label]) => {
      const value = formatDates(result[key], slot);
      if (value) lines.push(`${name}/${label}/${value}`);
      return `<div class="rec-role"><span>${label}</span><strong>${esc(value) || "Нет записей"}</strong></div>`;
    }).join("") : `<p class="rec-status">${esc(statusText[status])}</p>`;
    if (lines.length) groups.push(lines.join("\n"));
    return `<article><header><h2>${esc(name)}</h2>
      <time datetime="${esc(slot)}">${slot.slice(0,10).split("-").reverse().join(".")} · 11:00</time></header>
      ${rows}</article>`;
  }).join("");
  root.innerHTML = `<section class="recognition">
    <div class="rec-head"><div><h1>Распознавание</h1>
    <p>Имидж — в воскресенье, остальные — в понедельник. Сбор в 11:00 по Самаре.</p>
    ${enabled === false ? '<p>Автосбор отключён в настройках.</p>' : ""}</div>
    <button class="btn btn-primary" ${groups.length ? "" : "disabled"}>Скопировать список</button></div>
    <div class="rec-list">${cards}</div>
    <p>В скобках — период от первой нужной записи до дня перед сбором включительно. В список копируются только строки с датами.</p>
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
