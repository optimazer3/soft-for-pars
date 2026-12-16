// Dashboard: every client with the key metrics of the Optimizer home page.
import { api } from "../api.js";
import { formatValue, metricKind, metricLabel, metricStatus } from "../metrics.js";
import {
  avatar, debounce, fmtPeriod, hostOf, html, icon, mount, plural, refreshRelTimes,
  relSpan, segmented, STATUS_TEXT, syncErrorToast, toast, withBusy,
} from "../ui.js";
import { planCell } from "../plan.js";
import { countCell, hoursCell, kpiDate, ratioCell, signalsCell, summaryGrid, tasksStatus } from "../summary.js";
import { editMetrics } from "../metric-editor.js";
import { reportDay, selectReportDay } from "../report-date.js";
import { closeReportDetails, detailLink, openReportDetails, repositionReportDetails } from "../report-details.js";
import { dashboardTotals } from "../dashboard-totals.js";

/** One KPI tile. `prev` = previous value for the count-up animation. */
export function tile(key, m, i = 0, prev) {
  const kind = metricKind(key);
  if (!m) {
    return html`<div class="tile empty neutral" style="--i:${i}">
      <div class="tile-label">${metricLabel(key)}</div>
      <div class="tile-value">—</div>
      <div class="tile-foot"><span>Нет данных</span></div>
      <div class="meter"><i></i></div></div>`;
  }
  const status = metricStatus(m);
  const exec = m.plan ? Math.max(0, Math.min(100, m.execution || 0)) : 0;
  return html`<div class="tile ${status}" style="--i:${i}">
    <div class="tile-label">${metricLabel(key)}</div>
    <div class="tile-value" data-count="${m.current}" data-kind="${kind}" ${prev != null ? html`data-from="${prev}"` : ""}>${formatValue(m.current, kind)}</div>
    <div class="tile-foot">
      <span>План ${m.plan ? formatValue(m.plan, kind) : "—"}</span>
      ${m.plan ? html`<span class="tile-exec" title="Выполнение плана"><span class="dot ${status}"></span>${formatValue(m.execution, "percent")}</span>` : ""}
    </div>
    <div class="meter"><i style="--w:${exec}%"></i></div>
  </div>`;
}

/** Status pill is shown only when there is something to say (not for the normal "ok" state). */
function statusPill(c) {
  if (!c.enabled) return html`<span class="pill off">Выключен</span>`;
  if (c.last_status === "ok") return "";
  return html`<span class="pill ${c.last_status}">${c.last_status === "running" ? icon("refresh", "spin") : ""}${STATUS_TEXT[c.last_status] || c.last_status}</span>`;
}

const sep = html`<span class="sep">·</span>`;

const columns = [
  { key: "name", label: "Клиент", weight: 183 },
  { key: "_exec", label: "План\nпродаж", weight: 73 },
  { key: "_forecast", label: "Прогноз", weight: 91 },
  { key: "sales_amount", label: "Сумма заказов", weight: 119 },
  { key: "average_check", label: "Итого ср. чек", weight: 90 },
  { key: "selection_to_own_order", label: "Подбор → заказ", subtitle: "(наш)", title: metricLabel("selection_to_own_order"), weight: 99 },
  { key: "vtl_orders_count", label: "Заказы\nВТЛ", weight: 69 },
  { key: "_activity", label: "Активность", weight: 77 },
  { key: "_tasks_prev", label: "Задачи ·\nпрош.", title: "Задачи прошлой недели", weight: 83 },
  { key: "_tasks", label: "Задачи · тек.", subtitle: "(наличие записей)", title: "Задачи этой недели (наличие записей)", weight: 98 },
  { key: "_created", label: "Задач\nза день", title: "Задач поставлено за день", weight: 61 },
  { key: "_signals", label: "Сигналы", title: "Сигналы · разобрано / всего", weight: 79 },
  { key: "_analysis", label: "Задачи из\nанализа", title: "Задачи из анализа филиалов", weight: 71 },
  { key: "_badges", label: "Бейджи", weight: 55 },
  { key: "_date", label: "Данные\nактуальны на", weight: 85 },
];
const columnWeights = [...columns.map(c => c.weight), 32]; // Last column holds the refresh button.
const totalWeight = columnWeights.reduce((sum, weight) => sum + weight, 0);

function panel(c, canSync = true) {
  const s = c.snapshot;
  const running = c.last_status === "running";
  return html`<section class="panel" data-id="${c.id}">
    <div class="panel-head">
      ${avatar(c.name)}
      <div class="panel-title">
        <h3><a href="#/client/${c.id}">${c.name}</a>${statusPill(c)}</h3>
        <div class="panel-meta">
          <a href="${c.base_url}" target="_blank" rel="noopener">${hostOf(c.base_url)}</a>
          ${s ? html`${sep}<span>${plural(s.branches_count, "салон", "салона", "салонов")}</span>` : ""}
          ${kpiDate(s) ? html`${sep}<span>данные актуальны на ${kpiDate(s)}</span>` : ""}
          ${s?.fetched_at ? html`${sep}<span>обновлено ${relSpan(s.fetched_at)}</span>` : ""}
        </div>
      </div>
      <div class="panel-actions">
        ${canSync ? html`<button class="icon-btn" data-act="sync" title="Обновить сейчас" aria-label="Обновить сейчас" ${running ? "disabled" : ""}>${icon("refresh", running ? "spin" : "")}</button>` : ""}
        <button class="icon-btn" data-act="metrics" title="Изменить показатели" aria-label="Изменить показатели">${icon("edit")}</button>
        <a class="btn btn-sm" href="#/client/${c.id}">Подробнее ${icon("arrowRight")}</a>
      </div>
    </div>
    ${c.last_status === "error" && c.last_error ? html`<div class="error-banner">${icon("alert")}<div><b>Не удалось обновить данные.</b> ${c.last_error}</div></div>` : ""}
    ${s
      ? summaryGrid(s)
      : html`<div class="empty inline">
          <p>${canSync ? "Данных пока нет" : "За эту дату данных нет"}</p>
          ${running || !canSync ? "" : html`<button class="btn btn-primary btn-sm" data-act="sync">${icon("refresh")} Обновить сейчас</button>`}</div>`}
  </section>`;
}

function cellKpi(key, m) {
  if (!m) return html`<span class="cell-kpi"><span class="v" style="color:var(--text-3)">—</span></span>`;
  const kind = metricKind(key);
  const fact = formatValue(m.current, kind);
  const plan = `план ${formatValue(m.plan, kind)}`;
  return html`<span class="cell-kpi">
    <span class="v" title="${fact}"><span class="dot ${metricStatus(m)}"></span><span>${fact}</span></span>
    <span class="p" title="${plan}">${plan}</span></span>`;
}

function totalsPanel(clients) {
  const totals = dashboardTotals(clients);
  const metric = (label, value, title = label) => html`<div class="dashboard-total" title="${title}">
    <span class="dashboard-total-label">${label}</span>${value}
  </div>`;
  const averageTitle = "Среднее по проектам со значением, отличным от 0%";
  const meanKpi = (key, { current, plan }) => metric(metricLabel(key),
    html`<span class="cell-kpi">
      <span class="v">${formatValue(current, metricKind(key))}</span>
      <span class="p">план ${formatValue(plan, metricKind(key))}</span>
    </span>`,
    `${metricLabel(key)} · среднее по проектам с данными`);
  return html`<section class="dashboard-totals" aria-label="Итого по всем проектам" tabindex="0">
    <div class="dashboard-totals-title">
      <strong>ИТОГО</strong>
      <span>${plural(clients.length, "клиент", "клиента", "клиентов")}</span>
    </div>
    ${metric("План продаж", planCell(totals.execution == null ? null : { execution_percent: totals.execution }, "exec"), averageTitle)}
    ${metric("Прогноз", planCell(totals.forecast == null ? null : { forecast_percent: totals.forecast }, "forecast", { delta: totals.forecastDelta }), averageTitle)}
    ${metric("Сумма заказов", cellKpi("sales_amount", totals.sales))}
    ${meanKpi("average_check", totals.averageCheck)}
    ${meanKpi("selection_to_own_order", totals.selectionToOwnOrder)}
    ${metric("Заказы ВТЛ", cellKpi("vtl_orders_count", totals.orders))}
    ${metric("Активность", hoursCell(totals.activity))}
    ${metric("Задачи · прош.", ratioCell(totals.previousTasks), "Задачи прошлой недели")}
    ${metric("Задачи · тек.", ratioCell(totals.currentTasks, "", true), "Задачи этой недели (наличие записей)")}
    ${metric("Задач за день", countCell(totals.tasksCreated))}
    ${metric("Сигналы", signalsCell(totals.signals), "Сигналы · разобрано / всего")}
    ${metric("Из анализа", countCell(totals.analysisTasks), "Задачи из анализа филиалов")}
    ${metric("Бейджи", ratioCell(totals.badges))}
  </section>`;
}

export async function render(root) {
  let day = reportDay();
  let data = await api.dashboard(day, true);
  root.classList.add("dashboard-view");
  let mode = "table";
  let query = "";
  let sort = { key: "name", dir: 1 };

  const sortValue = (c) => {
    if (sort.key === "name") return c.name.toLowerCase();
    if (sort.key === "_exec") return c.snapshot?.progress?.execution_percent ?? null;
    if (sort.key === "_forecast") return c.snapshot?.progress?.forecast_percent ?? null;
    const x = c.snapshot?.extras || {};
    const ratio = (t) => (t?.done != null && t.total ? t.done / t.total : null);
    if (sort.key === "_activity") return x.activity ? x.activity.prev_hours ?? x.activity.hours : null;
    if (sort.key === "_tasks_prev") return ratio(x.tasks_prev);
    if (sort.key === "_tasks") return ratio(x.tasks);
    if (sort.key === "_badges") return x.badges ? ratio({ done: x.badges.issued, total: x.badges.total }) : null;
    if (sort.key === "_created") return x.tasks_created ?? null;
    if (sort.key === "_signals") return x.signals?.done ?? null;
    if (sort.key === "_analysis") return x.analysis_tasks ?? null;
    if (sort.key === "_date") return kpiDate(c.snapshot) ? c.snapshot.source_updated_at.slice(0, 10) : null;
    return c.snapshot?.kpi[sort.key]?.current ?? null;
  };

  const visible = () => {
    const q = query.trim().toLowerCase();
    const list = data.clients.filter((c) => !q || c.name.toLowerCase().includes(q) || c.base_url.toLowerCase().includes(q));
    if (mode !== "table") return list;
    return [...list].sort((a, b) => {
      const x = sortValue(a), y = sortValue(b);
      if (x === null || y === null) return (x === null) - (y === null); // clients without data go last
      return (x > y ? 1 : x < y ? -1 : 0) * sort.dir;
    });
  };

  function summaryHtml() {
    const total = data.clients.length;
    const err = data.clients.filter((c) => c.enabled && c.last_status === "error").length;
    const periods = [...new Set(data.clients.map((c) => c.snapshot?.period).filter(Boolean))];
    return html`<span>${plural(total, "клиент", "клиента", "клиентов")}</span>
      ${periods.length === 1 ? html`${sep}<span>${fmtPeriod(periods[0])}</span>` : ""}
      ${err ? html`<span class="pill error">${plural(err, "ошибка", "ошибки", "ошибок")}</span>` : ""}`;
  }

  function bodyHtml() {
    const list = visible();
    if (!data.clients.length) {
      return html`<div class="empty">
        <div class="big-ico">${icon("users")}</div>
        <h3>Пока нет ни одного клиента</h3>
        <p>Добавьте сайт Оптимайзера клиента — и его показатели появятся здесь.</p>
        <a class="btn btn-primary" href="#/clients/new">${icon("plus")} Добавить клиента</a></div>`;
    }
    if (mode === "cards") {
      if (!list.length) return html`<div class="empty"><h3>Ничего не найдено</h3><p>Попробуйте изменить запрос</p></div>`;
      return html`<div class="panels">${list.map((c) => panel(c, !day || day === data.today))}</div>`;
    }
    const th = ({ key, label, subtitle = "", title = label.replace("\n", " ") }) => {
      const active = sort.key === key;
      const descending = sort.dir < 0;
      return html`<th scope="col" class="sortable ${active ? `sorted ${descending ? "desc" : ""}` : ""}" data-sort="${key}"
        ${active ? html`aria-sort="${descending ? "descending" : "ascending"}"` : ""}>
        <button type="button" class="column-label" title="${title}" aria-label="${title}"><span class="column-title">${label}<span class="arrow" aria-hidden="true"></span></span>${subtitle ? html`<small>${subtitle}</small>` : ""}</button>
      </th>`;
    };
    return html`${totalsPanel(data.clients)}
    <div class="table-wrap kpi-table-wrap" role="region" aria-label="Таблица показателей" tabindex="0" style="--visible-project-rows:${Math.max(1, list.length)}">
      <table class="grid kpi-table">
      <colgroup>${columnWeights.map(weight => html`<col style="width:${100 * weight / totalWeight}%">`)}</colgroup>
      <thead><tr>${columns.map(th)}<th scope="col" aria-label="Действия"></th></tr></thead>
      <tbody>${!list.length ? html`<tr><td class="cell-muted" colspan="${columns.length + 1}">Ничего не найдено. Попробуйте изменить запрос.</td></tr>` : ""}
      ${list.map((c) => html`<tr data-id="${c.id}">
        <td><div class="project-cell"><a class="client-cell" href="#/client/${c.id}">${avatar(c.name)}<span>
          <div class="name" title="${c.name}">${c.name}</div>
          <div class="sub"><span class="dot ${c.enabled ? c.last_status : "never"}"></span>
            ${c.snapshot?.fetched_at ? relSpan(c.snapshot.fetched_at, true)
              : c.snapshot?.reconstructed ? html`<span title="Расчёт по истории Оптимайзера">По истории</span>`
              : c.snapshot ? html`<span title="Есть показатели">Есть данные</span>`
              : html`<span title="${day ? "Нет данных за дату" : "Нет данных"}">Нет данных</span>`}
          </div></span></a>
          <div class="project-actions">
            ${/^https?:\/\//i.test(c.base_url) ? html`<a class="icon-btn" href="${c.base_url}" target="_blank" rel="noopener noreferrer" title="Открыть Оптимайзер" aria-label="Открыть Оптимайзер — ${c.name}">${icon("external")}</a>` : ""}
            <button class="icon-btn" data-act="metrics" title="Изменить показатели" aria-label="Изменить показатели">${icon("edit")}</button>
          </div>
        </div></td>
        <td class="num">${planCell(c.snapshot?.progress, "exec")}</td>
        <td class="num">${planCell(c.snapshot?.progress, "forecast")}</td>
        ${["sales_amount", "average_check", "selection_to_own_order", "vtl_orders_count"].map((key) =>
          html`<td class="num">${cellKpi(key, c.snapshot?.kpi?.[key])}</td>`)}
        <td class="num">${hoursCell(c.snapshot?.extras?.activity)}</td>
        <td class="num">${detailLink("tasks_prev", ratioCell(c.snapshot?.extras?.tasks_prev, tasksStatus(c.snapshot?.extras?.tasks_prev)), c.snapshot?.extras?.tasks_prev?.counts)}</td>
        <td class="num">${detailLink("tasks", ratioCell(c.snapshot?.extras?.tasks, "", true), c.snapshot?.extras?.tasks?.counts)}</td>
        <td class="num">${detailLink("daily_tasks_detail", countCell(c.snapshot?.extras?.tasks_created), c.snapshot?.extras?.daily_tasks_detail?.counts)}</td>
        <td class="num">${detailLink("signals", signalsCell(c.snapshot?.extras?.signals))}</td>
        <td class="num">${countCell(c.snapshot?.extras?.analysis_tasks)}</td>
        <td class="num">${ratioCell(c.snapshot?.extras?.badges && { done: c.snapshot.extras.badges.issued, total: c.snapshot.extras.badges.total })}</td>
        <td class="num cell-muted">${kpiDate(c.snapshot) || "—"}</td>
        <td><div class="row-actions">
          ${!day || day === data.today ? html`<button class="icon-btn" data-act="sync" title="Обновить сейчас" aria-label="Обновить сейчас" ${c.last_status === "running" ? "disabled" : ""}>${icon("refresh", c.last_status === "running" ? "spin" : "")}</button>` : ""}
        </div></td>
      </tr>`)}</tbody></table></div>`;
  }

  mount(root, html`
    <div class="page-head">
      <div>
        <h1 class="page-title">Показатели</h1>
        <div class="page-sub" id="summary">${summaryHtml()}</div>
        <div class="page-sub" id="report-status" role="status" hidden></div>
      </div>
      <div class="toolbar">
        <label class="search">${icon("search")}<input id="q" placeholder="Поиск клиента" aria-label="Поиск клиента"></label>
        <div class="date-filter">
          <label for="report-day">Дата</label>
          <input type="date" id="report-day" value="${day}" max="${data.today}">
          <button type="button" class="btn btn-sm" id="latest-data" ${day ? "" : "disabled"}>Последние данные</button>
        </div>
        <div class="segmented" id="mode">
          <button data-value="table" class="${mode === "table" ? "active" : ""}">${icon("table")} Таблица</button>
          <button data-value="cards" class="${mode === "cards" ? "active" : ""}">${icon("grid")} Карточки</button>
        </div>
      </div>
    </div>
    <div id="dash-body">${bodyHtml()}</div>`);
  const bodyEl = root.querySelector("#dash-body");
  const summaryEl = root.querySelector("#summary");
  const input = root.querySelector("#q");
  const dateInput = root.querySelector("#report-day");
  const latest = root.querySelector("#latest-data");
  const reportStatus = root.querySelector("#report-status");
  let summary = String(summaryHtml());
  function drawSummary() {
    const next = String(summaryHtml());
    if (next === summary) return;
    summary = next;
    mount(summaryEl, next);
  }
  const drawBody = () => {
    const previousTable = bodyEl.querySelector(".kpi-table-wrap");
    const scrollLeft = previousTable?.scrollLeft ?? 0;
    const scrollTop = previousTable?.scrollTop ?? 0;
    const totalsScrollLeft = bodyEl.querySelector(".dashboard-totals")?.scrollLeft ?? 0;
    mount(bodyEl, bodyHtml());
    bodyEl.querySelector(".kpi-table-wrap")?.scrollTo(scrollLeft, scrollTop);
    bodyEl.querySelector(".dashboard-totals")?.scrollTo(totalsScrollLeft, 0);
    repositionReportDetails();
  };

  input.addEventListener("input", debounce(() => { query = input.value; drawBody(); }, 120));
  segmented(root.querySelector("#mode"), (v) => {
    closeReportDetails();
    mode = v;
    drawBody();
  });
  dateInput.addEventListener("change", () => {
    if (dateInput.reportValidity()) changeDay(dateInput.value);
  });
  latest.addEventListener("click", () => changeDay(""));

  // ---- actions ----
  bodyEl.addEventListener("click", async (e) => {
    const th = e.target.closest("th[data-sort]");
    if (th) {
      const key = th.dataset.sort;
      const focused = th.contains(document.activeElement);
      sort = { key, dir: sort.key === key ? -sort.dir : key === "name" ? 1 : -1 };
      drawBody();
      if (focused) bodyEl.querySelector(`th[data-sort="${key}"] button`).focus({ preventScroll: true });
      return;
    }
    const btn = e.target.closest('button[data-act]');
    if (!btn || btn.disabled) return;
    const id = +btn.closest("[data-id]").dataset.id;
    const client = data.clients.find((c) => c.id === id);
    if (btn.dataset.act === "metrics") {
      const result = await editMetrics(client, client.snapshot, day || data.today);
      if (result?.changed) await refresh(true);
      return;
    }
    if (btn.dataset.act !== "sync") {
      const kind = btn.dataset.act;
      const detailDay = kind === "signals" ? day || client.snapshot?.extras?.signals?.day || data.today : day;
      openReportDetails(client, kind, detailDay, btn,
        () => bodyEl.querySelector(`[data-id="${id}"] button[data-act="${kind}"]`), e.detail === 0);
      return;
    }
    await withBusy(btn, async () => {
      try {
        const res = await api.syncClient(id);
        res.ok
          ? toast("success", "Данные обновлены", client?.name)
          : toast("error", `${client?.name}: не удалось обновить`, res.error);
      } catch (err) {
        syncErrorToast(err);
      }
    });
    await refresh();
  });

  // ---- live refresh: during a global sync, after actions, when the tab becomes visible ----
  let requestId = 0;
  let reportRequestId = 0;
  let loadingDay = false;
  let refreshing = false;
  async function changeDay(newDay) {
    if (newDay === day && !loadingDay) return;
    closeReportDetails();
    const id = ++requestId;
    reportRequestId++;
    reportStatus.hidden = true;
    reportStatus.classList.remove("is-reserved");
    loadingDay = true;
    bodyEl.inert = true;
    try {
      const fresh = await api.dashboard(newDay);
      if (id !== requestId || !root.isConnected) return;
      day = newDay;
      selectReportDay(day);
      data = fresh;
      drawSummary();
      drawBody();
    } catch (err) {
      if (id === requestId && root.isConnected) toast("error", "Не удалось загрузить данные за дату", err.message);
    } finally {
      if (id === requestId) {
        loadingDay = false;
        bodyEl.inert = false;
        dateInput.value = day;
        latest.disabled = !day;
        loadMissingReports();
      }
    }
  }
  async function loadMissingReports() {
    const requestedDay = day;
    const pending = data.clients.filter((client) => client.needs_report);
    if (!requestedDay || !pending.length) return;
    const id = ++reportRequestId;
    reportStatus.classList.add("is-reserved");
    reportStatus.hidden = false;
    let failed = 0;
    for (const [index, client] of pending.entries()) {
      if (id !== reportRequestId || !bodyEl.isConnected) return;
      reportStatus.textContent = `Загружаем показатели: ${index + 1} из ${pending.length}…`;
      try {
        await api.loadReport(client.id, requestedDay);
      } catch {
        failed++;
      }
      if (id !== reportRequestId || !bodyEl.isConnected) return;
      await refresh(true);
    }
    if (id !== reportRequestId || !bodyEl.isConnected) return;
    reportStatus.hidden = !failed;
    if (failed) reportStatus.textContent = failed === pending.length
      ? "Не удалось загрузить показатели за выбранную дату"
      : "Для части проектов не удалось загрузить показатели";
  }
  loadMissingReports();
  async function refresh(force = false) {
    if (loadingDay || (refreshing && !force)) return;
    const id = ++requestId;
    refreshing = true;
    try {
      const old = data;
      const fresh = await api.dashboard(day);
      if (id !== requestId || !root.isConnected) return;
      data = fresh;
      dateInput.max = data.today;
      drawSummary();
      refreshRelTimes(bodyEl);
      const oldClients = new Map(old.clients.map((c) => [c.id, c]));
      const sameSet = old.clients.length === data.clients.length
        && data.clients.every((c, i) => old.clients[i].id === c.id);
      const changed = data.clients.filter((c) => JSON.stringify(oldClients.get(c.id)) !== JSON.stringify(c));
      if (!changed.length && sameSet) return;
      if (mode !== "cards" || !sameSet || query) { drawBody(); return; }
      for (const c of changed) {
        const el = bodyEl.querySelector(`.panel[data-id="${c.id}"]`);
        if (!el) continue; // filtered out by the search
        const tmp = document.createElement("div");
        tmp.innerHTML = String(panel(c, !day || day === data.today));
        el.replaceWith(tmp.firstElementChild);
      }
      repositionReportDetails();
    } catch (err) {
      if (force && root.isConnected) toast("error", "Не удалось обновить таблицу", err.message);
    } finally {
      refreshing = false;
    }
  }
  const onSync = () => refresh();
  const onSyncDone = () => refresh(true);
  const onVisible = () => { if (!document.hidden) refresh(); };
  window.addEventListener("sync:progress", onSync);
  window.addEventListener("sync:done", onSyncDone);
  document.addEventListener("visibilitychange", onVisible);
  const timer = setInterval(onVisible, 60000); // keeps "обновлено N мин назад" honest
  return () => {
    closeReportDetails();
    requestId++;
    reportRequestId++;
    window.removeEventListener("sync:progress", onSync);
    window.removeEventListener("sync:done", onSyncDone);
    document.removeEventListener("visibilitychange", onVisible);
    clearInterval(timer);
  };
}

