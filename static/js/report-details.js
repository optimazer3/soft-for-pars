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
    title="${title}" aria-label="${title}">${value}</button>`;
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
      ${!daily && task.metric && task.category !== "organizational"
        ? html`<span class="metric-trend ${dynamics?.trend || "neutral"}">${dynamics
          ? `${dynamics.before} → ${dynamics.after}` : "Нет данных для сравнения"}</span>` : ""}
      ${Object.hasOwn(task, "followup") ? html`<small>${task.followup == null
        ? "Задачу на эту неделю не удалось проверить"
        : task.followup ? "На эту неделю поставлена задача развития" : "На эту неделю задачи развития нет"}</small>` : ""}
    </div>
    <time datetime="${task.assigned_day || ""}" title="Дата назначения">${fmtDay(task.assigned_day) || "—"}</time>
  </li>`;
}

function renderTasks(report, kind) {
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

export async function openReportDetails(client, kind, day) {
  const dialog = document.createElement("dialog");
  dialog.className = `report-dialog ${kind === "signals" ? "signal-dialog" : ""}`;
  dialog.setAttribute("aria-labelledby", "report-dialog-title");
  mount(dialog, html`<section class="report-dialog-card">
    <header>
      <div><h3 id="report-dialog-title">${TITLES[kind]}</h3><div class="report-client">${client.name}</div></div>
      <button type="button" class="icon-btn" aria-label="Закрыть" autofocus>${icon("x")}</button>
    </header>
    <div class="modal-body report-dialog-body" aria-busy="true"><div class="report-note" role="status">Загружаем данные…</div></div>
  </section>`);
  document.getElementById("modal-root").append(dialog);
  const body = dialog.querySelector(".report-dialog-body");
  dialog.querySelector("button").onclick = () => dialog.close();
  dialog.onclick = (event) => { if (event.target === dialog) dialog.close(); };
  dialog.addEventListener("close", () => dialog.remove(), { once: true });
  dialog.showModal();
  try {
    const report = kind === "signals" ? await api.signalDetails(client.id, day) : await api.taskDetails(client.id, kind, day);
    if (dialog.open) mount(body, kind === "signals" ? renderSignals(report) : renderTasks(report, kind));
  } catch (err) {
    if (dialog.open) mount(body, html`<div class="report-note" role="alert">Не удалось загрузить подробности. ${err.message}</div>`);
  } finally {
    body.setAttribute("aria-busy", "false");
  }
}
