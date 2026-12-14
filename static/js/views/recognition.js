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
const expenseStatus = {
  missing: "Клиент не добавлен",
  disabled: "Клиент отключён",
  forbidden: "Нет доступа к расходам",
  error: "Расходы недоступны",
};
const rubles = new Intl.NumberFormat("ru-RU", { style: "currency", currency: "RUB",
  minimumFractionDigits: 2, maximumFractionDigits: 2 });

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

function recognitionCards({ projects, week_start: start, week_end: end }) {
  const groups = [];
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
  return { cards, copyText: groups.join("\n\n") };
}

function expenseCards(data) {
  if (!data) return `<p class="rec-expense-message">Не удалось загрузить расходы</p>`;
  return data.projects.map(({ name, status, kopecks }) => `<article><header><h2>${esc(name)}</h2></header>
    ${status === "ready"
      ? `<div class="rec-expense-amount"><span>Расход за период</span><strong>${rubles.format(kopecks / 100)}</strong></div>`
      : `<p class="rec-status">${esc(expenseStatus[status])}</p>`}</article>`).join("");
}

export async function render(root) {
  let data = await api.recognition();
  let visiblePage = "recognition";
  let page = visiblePage;
  let week;
  let expenses;
  const expenseCache = new Map();
  let loading = false;
  let stopped = false;
  let sending = false;
  let timer;
  let sequence = 0;
  let expenseRequest;
  let heightAnimation;
  let lastCards;
  let lastWeeks;
  const motion = matchMedia("(prefers-reduced-motion: reduce)");

  root.innerHTML = `<section class="recognition">
    <div class="rec-head"><div><h1>Распознавание</h1><p data-caption hidden></p></div>
      <div class="rec-controls">
        <div class="rec-week"><label for="rec-week">Неделя</label>
          <select id="rec-week" class="select" data-week></select></div>
        <button type="button" class="btn btn-primary" data-refresh>${icon("refresh")}<span></span></button>
        <button type="button" class="btn" data-copy-text="">Скопировать список</button>
      </div>
    </div>
    <div class="rec-stage"><div class="rec-list"></div></div>
    <div class="rec-pager">
      <small class="rec-run-status" role="status" hidden></small>
      <small class="rec-period" hidden></small>
      <small class="report-loading" role="status" hidden></small>
      <button type="button" class="btn btn-ghost btn-sm" data-page></button>
    </div>
  </section>`;
  const section = root.querySelector(".recognition");
  const heading = root.querySelector("h1");
  const caption = root.querySelector("[data-caption]");
  const select = root.querySelector("[data-week]");
  const refresh = root.querySelector("[data-refresh]");
  const copy = root.querySelector(".rec-controls [data-copy-text]");
  const status = root.querySelector(".rec-run-status");
  const stage = root.querySelector(".rec-stage");
  const list = root.querySelector(".rec-list");
  const indicator = root.querySelector(".rec-pager .report-loading");
  const period = root.querySelector(".rec-period");
  const toggle = root.querySelector("[data-page]");

  function draw() {
    const showExpenses = visiblePage === "expenses";
    const { weeks, enabled, week_start: start, manual } = data;
    const refreshing = sending || manual?.running;
    const recognized = showExpenses ? null : recognitionCards(data);
    heading.textContent = showExpenses ? "Расходы" : "Распознавание";
    caption.textContent = "Автосбор отключён в настройках.";
    caption.hidden = showExpenses || enabled !== false;
    period.hidden = !showExpenses || !expenses;
    period.textContent = showExpenses && expenses
      ? `${displayDate(start)} — ${displayDate(expenses.through)}` : "";
    const options = weeks.join(",");
    if (lastWeeks !== options) {
      select.replaceChildren(...weeks.map((date, i) => new Option(
        `${displayDate(date)} — ${displayDate(weekEnd(date))}${i === 0 ? " · текущая" : ""}`, date)));
      lastWeeks = options;
    }
    select.value = week ?? start;
    refresh.querySelector("span").textContent = showExpenses ? "Обновить расходы" : "Обновить данные";
    refresh.disabled = loading || (!showExpenses && !!refreshing);
    copy.hidden = showExpenses;
    copy.disabled = loading || !recognized?.copyText;
    copy.dataset.copyText = recognized?.copyText ?? "";
    status.hidden = showExpenses || (!refreshing && manual?.week !== start);
    status.classList.toggle("report-loading", !!refreshing);
    status.textContent = refreshing ? "Обновляем данные распознавания…" : (
      manual?.error || `Обновлено проектов: ${manual?.updated ?? 0}${manual?.failed ? ` · Не удалось обновить: ${manual.failed}` : ""}`);
    indicator.hidden = !loading;
    indicator.textContent = page === "expenses" ? "Загружаем расходы…" : "Загружаем неделю…";
    toggle.hidden = !data.can_view_expenses;
    toggle.textContent = page === "expenses" ? "← Распознавание" : "Расходы →";
    stage.setAttribute("aria-busy", String(loading));
    list.inert = loading;

    const cards = showExpenses ? expenseCards(expenses) : recognized.cards;
    if (lastCards !== cards) {
      const before = stage.getBoundingClientRect().height;
      heightAnimation?.cancel();
      list.classList.toggle("rec-expenses", showExpenses);
      list.innerHTML = cards;
      if (lastCards !== undefined && !motion.matches) {
        const after = stage.getBoundingClientRect().height;
        if (Math.abs(before - after) > 1) {
          heightAnimation = stage.animate({ height: [`${before}px`, `${after}px`] },
            { duration: 200, easing: "ease-out" });
        }
        list.getAnimations().forEach(animation => animation.cancel());
        list.animate({ opacity: [0.55, 1] }, { duration: 175, easing: "ease-out" });
      }
      lastCards = cards;
    }
  }

  function schedule(delay = data.manual?.running ? 2000 : 30000) {
    clearTimeout(timer);
    if (!stopped) timer = setTimeout(() => load(), delay);
  }

  async function load(showError = false, reloadExpenses = false) {
    const request = ++sequence;
    const previousPage = visiblePage;
    expenseRequest?.abort();
    if (showError) {
      loading = true;
      draw();
    }
    try {
      const next = await api.recognition(week);
      if (stopped || request !== sequence) return;
      if (!next.can_view_expenses) page = "recognition";
      if (page === "expenses") {
        const selected = next.week_start;
        const saved = expenseCache.get(selected);
        if (!reloadExpenses && saved?.until > Date.now()) {
          expenses = saved.data;
        } else {
          expenseRequest = new AbortController();
          try {
            const result = await api.recognitionExpenses(selected, expenseRequest.signal);
            if (stopped || request !== sequence) return;
            expenseCache.set(selected, { data: result, until: Date.now() + 180000 });
            expenses = result;
          } catch (error) {
            if (stopped || request !== sequence) return;
            expenses = saved?.data;
            if (showError) toast("error", "Не удалось загрузить расходы", error.message);
          }
        }
      }
      visiblePage = page;
      data = next;
    } catch (error) {
      if (stopped || request !== sequence) return;
      if (error.status === 422 && week && !showError) {
        week = undefined;
        void load();
        return;
      }
      if (showError) {
        week = data.week_start;
        page = visiblePage;
        toast("error", "Не удалось открыть неделю", error.message);
      }
    }
    if (!stopped && request === sequence) {
      loading = false;
      draw();
      if (previousPage !== visiblePage && section.getBoundingClientRect().top < 0) {
        section.scrollIntoView({ block: "start", behavior: motion.matches ? "instant" : "smooth" });
      }
      schedule();
    }
  }

  draw();
  root.onchange = (event) => {
    if (!event.target.matches("select[data-week]")) return;
    week = event.target.value;
    clearTimeout(timer);
    void load(true);
  };
  root.onclick = async (event) => {
    if (event.target.closest("[data-page]")) {
      page = page === "expenses" ? "recognition" : "expenses";
      clearTimeout(timer);
      void load(true);
      return;
    }
    if (event.target.closest("[data-refresh]")) {
      if (loading) return;
      if (visiblePage === "expenses") {
        clearTimeout(timer);
        void load(true, true);
        return;
      }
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
    expenseRequest?.abort();
    heightAnimation?.cancel();
    root.onclick = root.onchange = null;
  };
}
