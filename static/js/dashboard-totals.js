import { forecastDelta } from "./plan.js";

function numbers(values) {
  return values.map((value) => typeof value === "string" && value.trim() ? Number(value) : value)
    .filter(Number.isFinite);
}

function sum(values) {
  const known = numbers(values);
  return known.length ? known.reduce((total, value) => total + value, 0) : null;
}

function averageNonZero(values) {
  const known = numbers(values).filter((value) => value !== 0);
  return known.length ? known.reduce((total, value) => total + value, 0) / known.length : null;
}

function sumFields(entries, fields) {
  const result = Object.fromEntries(fields.map((field) => [field, sum(entries.map((entry) => entry?.[field]))]));
  return Object.values(result).some((value) => value !== null) ? result : null;
}

export function dashboardTotals(clients) {
  const snapshots = clients.map(({ snapshot }) => snapshot);
  const progress = snapshots.map((snapshot) => snapshot?.progress);
  const extras = snapshots.map((snapshot) => snapshot?.extras);
  const signalEntries = extras.map((entry) => entry?.signals).filter(Boolean);
  const signals = sumFields(signalEntries, ["done", "total"]);
  const signalDay = signalEntries[0]?.day;
  if (signals && signalDay && signalEntries.every(({ day }) => day === signalDay)) signals.day = signalDay;

  return {
    execution: averageNonZero(progress.map((entry) => entry?.execution_percent)),
    forecast: averageNonZero(progress.map((entry) => entry?.forecast_percent)),
    forecastDelta: sum(progress.filter((entry) => Number(entry?.forecast_percent) !== 0).map(forecastDelta)),
    sales: sumFields(snapshots.map((snapshot) => snapshot?.kpi?.sales_amount), ["current", "plan"]),
    orders: sumFields(snapshots.map((snapshot) => snapshot?.kpi?.vtl_orders_count), ["current", "plan"]),
    activity: sumFields(extras.map((entry) => entry?.activity), ["prev_hours", "hours"]),
    previousTasks: sumFields(extras.map((entry) => entry?.tasks_prev), ["done", "total"]),
    currentTasks: sumFields(extras.map((entry) => entry?.tasks), ["done", "total", "recordings"]),
    tasksCreated: sum(extras.map((entry) => entry?.tasks_created)),
    signals,
    analysisTasks: sum(extras.map((entry) => entry?.analysis_tasks)),
    badges: sumFields(extras.map((entry) => entry?.badges && {
      done: entry.badges.issued, total: entry.badges.total,
    }), ["done", "total"]),
  };
}
