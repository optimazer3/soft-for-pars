// Settings: schedule, pacing of requests, history, sign-in.
import { api } from "../api.js";
import { calendarDay, fmtTime, html, icon, localDate, localDateTime, mount, plural, toast, withBusy } from "../ui.js";

export async function render(root) {
  const s = await api.settings();
  const firstTime = s.first_schedule_time || "07:00";
  let times = [...s.schedule_times];

  mount(root, html`
    <div class="page-head"><div>
      <h1 class="page-title">Настройки</h1>
      <div class="page-sub" id="next"></div>
    </div></div>
    <div class="form-layout">
      <div class="side-col">
        <div class="card">
          <h3 class="card-title">Расписание</h3>
          <div class="setting-row">
            <div><div class="t">Автоматическое обновление</div><div class="d">Данные всех включённых клиентов обновляются в указанное время</div></div>
            <label class="switch"><input type="checkbox" id="enabled" aria-label="Автоматическое обновление" ${s.schedule_enabled ? "checked" : ""}><span></span></label>
          </div>
          <div class="setting-row block">
            <div class="t">Время обновления по Самаре (UTC+4)</div>
            <div class="times" id="times"></div>
            <div class="add-time">
              <input type="time" id="new-time" value="12:00" min="${firstTime}" aria-label="Новое время">
              <button class="btn btn-sm" id="add" type="button">${icon("plus")} Добавить</button>
            </div>
            <div class="d" id="last-scheduled"></div>
          </div>
        </div>

        <div class="card">
          <h3 class="card-title">История</h3>
          <div class="setting-row block">
            <div class="range-head"><span class="t">Хранить данные прошлых дней</span><b id="ret-v"></b></div>
            <div class="d">Более старые данные удаляются автоматически, последние показатели клиента сохраняются всегда</div>
            <input type="range" class="range" id="ret" min="1" max="30" value="${s.snapshot_retention_days}" aria-label="Срок хранения">
          </div>
        </div>
        <div><button class="btn btn-primary" id="save" type="button">${icon("check")} Сохранить настройки</button></div>
      </div>
      <div class="side-col">
        <div class="card">
          <h3 class="card-title">Бережный режим</h3>
          <div class="setting-row block">
            <div class="range-head"><span class="t">Одновременных запросов</span><b id="conc-v"></b></div>
            <div class="d">Сколько запросов к сайтам клиентов выполняется одновременно</div>
            <input type="range" class="range" id="conc" min="1" max="5" value="${s.concurrency}" aria-label="Одновременных запросов">
          </div>
          <div class="setting-row block">
            <div class="range-head"><span class="t">Пауза между запросами к одному сайту</span><b id="int-v"></b></div>
            <input type="range" class="range" id="int" min="300" max="3000" step="100" value="${s.request_interval_ms}" aria-label="Пауза между запросами">
          </div>
          <div class="setting-row block">
            <div class="range-head"><span class="t">Повторное обновление клиента — не чаще, чем раз в</span><b id="cd-v"></b></div>
            <input type="range" class="range" id="cd" min="0" max="60" step="5" value="${s.cooldown_min}" aria-label="Минимальный интервал обновления">
            <div class="note" id="estimate"></div>
          </div>
        </div>

      </div>

    </div>`);

  const $ = (q) => root.querySelector(q);
  const drawTimes = () => {
    mount($("#times"), html`${times.map((t) => html`<span class="time-chip">${t}${t === firstTime ? ""
      : html`<button type="button" data-t="${t}" title="Убрать" aria-label="Убрать ${t}">${icon("x")}</button>`}</span>`)}`);
  };
  const drawNext = (iso) => {
    if (!iso) { $("#next").textContent = "Автоматическое обновление выключено"; return; }
    const d = new Date(iso);
    const today = calendarDay() === calendarDay(d);
    $("#next").textContent = `Следующее обновление — ${today ? "сегодня" : localDate(d, { day: "numeric", month: "long" })} в ${fmtTime(d)} по Самаре`;
  };
  const drawLast = (run) => {
    $("#last-scheduled").textContent = run
      ? `Последний автосбор ${localDateTime(new Date(run.slot), { day: "numeric", month: "long", hour: "2-digit", minute: "2-digit" })} · обновлено ${run.updated} из ${run.total} · ошибок ${run.failed}`
      : "Результат появится после первого автосбора";
  };
  drawTimes();
  drawNext(s.schedule_enabled ? s.next_run : null);
  drawLast(s.last_scheduled_result);

  $("#times").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-t]");
    if (!b) return;
    times = times.filter((t) => t !== b.dataset.t);
    drawTimes();
  });
  $("#add").addEventListener("click", () => {
    const v = $("#new-time").value;
    if (!v || !$("#new-time").reportValidity()) return;
    if (times.includes(v)) { toast("info", "Это время уже добавлено"); return; }
    times = [...times, v].sort();
    drawTimes();
  });

  const drawRanges = () => {
    const conc = +$("#conc").value;
    const interval = +$("#int").value / 1000;
    const cd = +$("#cd").value;
    $("#conc-v").textContent = conc;
    $("#int-v").textContent = `${interval.toLocaleString("ru-RU")} с`;
    $("#cd-v").textContent = cd ? `${cd} мин` : "без ограничения";
    $("#ret-v").textContent = plural(+$("#ret").value, "день", "дня", "дней");
    // ~24 requests per client with 3 branches, including daily figures.
    const rate = Math.min(conc / Math.max(interval, 2), 1 / 0.3);
    const minutes = (n) => Math.max(1, Math.round((n * 24) / rate / 60));
    $("#estimate").innerHTML = String(html`Полное обновление займёт примерно <b>${minutes(50)} мин</b> для 50 клиентов и <b>${minutes(100)} мин</b> для 100.`);
  };
  ["#conc", "#int", "#cd", "#ret"].forEach((q) => $(q).addEventListener("input", drawRanges));
  drawRanges();

  $("#save").addEventListener("click", (e) => withBusy(e.currentTarget, async () => {
    try {
      const res = await api.saveSettings({
        schedule_enabled: $("#enabled").checked,
        schedule_times: times,
        concurrency: +$("#conc").value,
        request_interval_ms: +$("#int").value,
        cooldown_min: +$("#cd").value,
        snapshot_retention_days: +$("#ret").value,
      });
      times = res.schedule_times;
      drawTimes();
      drawNext(res.schedule_enabled ? res.next_run : null);
      drawLast(res.last_scheduled_result);
      window.dispatchEvent(new Event("settings:changed"));
      toast("success", "Настройки сохранены");
    } catch (err) {
      toast("error", "Не удалось сохранить", err.message);
    }
  }));
  const onSyncDone = () => api.settings().then((data) => {
    if (!root.isConnected) return;
    drawNext(data.next_run);
    drawLast(data.last_scheduled_result);
  }).catch(() => {});
  window.addEventListener("sync:done", onSyncDone);
  return () => window.removeEventListener("sync:done", onSyncDone);
}

