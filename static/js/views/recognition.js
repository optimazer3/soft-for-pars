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
  no_report: "Нет сохранённых данных",
  error: "Не удалось получить историю. Повтор через 15 минут",
};

const displayDate = (date) => date.slice(0, 10).split("-").reverse().join(".");
const weekEnd = (start) => new Date(Date.parse(start) + 6 * 86400000).toISOString();

export function formatDates({ dates, span }, weekStart, weekEnd, short = false) {
  if (!dates.length) return "";
  const full = weekStart.slice(0, 7) !== weekEnd.slice(0, 7);
  const days = dates.map(date => {
    if (!full) return Number(date.slice(-2));
    const formatted = displayDate(date);
    return short ? formatted.slice(0, 5) : formatted;
  });
  return `${days.join(", ")} (за ${plural(span, "день", "дня", "дней")})`;
}

function paint(root, { projects, enabled, weeks, week_start: start, week_end: end, manual }, sending) {
  const groups = [];
  const refreshing = sending || manual?.running;
  const options = weeks.map((week, i) => `<option value="${esc(week)}" ${week === start ? "selected" : ""}>
    ${displayDate(week)} — ${displayDate(weekEnd(week))}${i === 0 ? " · текущая" : ""}
  </option>`).join("");
  const cards = projects.map(({name, slot, result, status, preliminary, result_through: through}) => {
    const lines = [];
    const loading = status === "pending" || status === "loading";
    const showStatus = status !== "ready";
    const rows = result ? Object.entries(roles).map(([key, label]) => {
      const value = formatDates(result[key], start, end);
      const line = value && `${name}/${label}/${value}`;
      if (line) lines.push(line);
      const visibleDates = formatDates(result[key], start, end, true);
      return `<div class="rec-role"><span>${label}</span><strong>${esc(visibleDates) || "Нет записей"}
        ${line ? `<small class="rec-date-count">${plural(result[key].dates.length, "дата", "даты", "дат")} к распознаванию</small>` : ""}</strong>
        ${line ? `<button type="button" class="btn btn-ghost btn-sm rec-copy" data-copy-text="${esc(line)}"
          title="Скопировать строку" aria-label="Скопировать строку: ${esc(name)}, ${label}">
          ${icon("copy")}<span>Скопировать</span></button>` : ""}</div>`;
    }).join("") : "";
    const message = showStatus ? `<small role="status" class="${loading ? "report-loading" : "rec-status"}">${esc(statusText[status])}</small>` : "";
    if (lines.length) groups.push(lines.join("\n"));
    return `<article><header><h2>${esc(name)}</h2>
      ${through
        ? `<time datetime="${esc(through)}">${preliminary ? "Предварительно · по " : "По "}${displayDate(through)}</time>`
        : status === "waiting" ? `<time datetime="${esc(slot)}">${displayDate(slot)} · 11:00</time>` : ""}</header>
      <div class="rec-results">${rows}${message}</div></article>`;
  }).join("");
  root.innerHTML = `<section class="recognition">
    <div class="rec-head"><div><h1>Распознавание</h1>
    ${enabled === false ? '<p>Автосбор отключён в настройках.</p>' : ""}</div>
    <div class="rec-controls">
      <div class="rec-week"><label for="rec-week">Неделя</label>
        <select id="rec-week" class="select" data-week>${options}</select></div>
      <button type="button" class="btn btn-primary" data-refresh ${refreshing ? "disabled" : ""}>
        ${icon("refresh")}Обновить данные</button>
      <button type="button" class="btn" data-copy-text="${esc(groups.join("\n\n"))}"
        ${groups.length ? "" : "disabled"}>Скопировать список</button>
    </div></div>
    ${refreshing ? '<small class="report-loading rec-run-status" role="status">Обновляем данные распознавания…</small>' : ""}
    ${!refreshing && manual?.week === start ? `<p class="rec-run-status" role="status">${manual.error
      ? esc(manual.error)
      : `Обновлено проектов: ${manual.updated}${manual.failed ? ` · Не удалось обновить: ${manual.failed}` : ""}`}</p>` : ""}
    <div class="rec-list">${cards}</div>
  </section>`;
}

export async function render(root) {
  let data = await api.recognition();
  let week;
  let stopped = false;
  let sending = false;
  let timer;
  let sequence = 0;
  const draw = () => paint(root, data, sending);

  function schedule(delay = data.manual?.running ? 2000 : 30000) {
    clearTimeout(timer);
    if (!stopped) timer = setTimeout(() => load(), delay);
  }

  async function load(showError = false) {
    const request = ++sequence;
    try {
      const next = await api.recognition(week);
      if (stopped || request !== sequence) return;
      if (showError || JSON.stringify(next) !== JSON.stringify(data)) {
        data = next;
        draw();
      }
    } catch (error) {
      if (stopped || request !== sequence) return;
      if (error.status === 422 && week && !showError) {
        week = undefined;
        void load();
        return;
      }
      if (showError) {
        week = data.week_start;
        draw();
        toast("error", "Не удалось открыть неделю", error.message);
      }
    }
    if (!stopped && request === sequence) schedule();
  }

  draw();
  root.onchange = (event) => {
    if (!event.target.matches("select[data-week]")) return;
    week = event.target.value;
    clearTimeout(timer);
    root.querySelectorAll(".rec-controls button").forEach(button => { button.disabled = true; });
    void load(true);
  };
  root.onclick = async (event) => {
    if (event.target.closest("[data-refresh]")) {
      if (sending || data.manual?.running) return;
      sending = true;
      ++sequence;
      clearTimeout(timer);
      draw();
      try {
        const manual = await api.refreshRecognition(data.week_start);
        if (!stopped) data = {...data, manual};
      } catch (error) {
        if (!stopped) toast("error", "Не удалось запустить обновление", error.message);
      } finally {
        sending = false;
        if (!stopped) {
          draw();
          schedule(0);
        }
      }
      return;
    }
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
  schedule();
  return () => {
    stopped = true;
    clearTimeout(timer);
    root.onclick = root.onchange = null;
  };
}
