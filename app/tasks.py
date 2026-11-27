"""Normalize the Optimizer task lists shared by counters and their drill-downs."""

from datetime import date

from .local_time import day_of

CATEGORIES = ("development", "organizational", "control")
ANALYSIS_SOURCES = {"analysis_asis", "analysis_edited", "shift_asis", "shift_edited", "trends_asis", "trends_edited"}


def week_tasks(week: dict) -> dict:
    return {task["id"]: task for day in week["days"] for task in day["tasks"]}


def task_item(task: dict, as_of: date | None = None) -> dict:
    category = task.get("task_category")
    if task.get("control_of_task_id") or category == "control" or task.get("task_type") == "control":
        category = "control"
    elif category != "organizational":
        category = "development"

    assigned = task.get("start_datetime")
    updated = task.get("updated_at")
    status_known = as_of is None or bool(updated and day_of(updated) <= as_of)
    return {
        "id": task["id"], "category": category,
        "employee_id": task.get("employee_id"), "person": task.get("employee_name") or task.get("manager_name"),
        "metric": task.get("metric_affected"),
        "assigned_day": day_of(assigned).isoformat() if assigned else None,
        "status": task.get("status") if status_known else None,
        "has_result": bool((task.get("work_result") or "").strip()) if status_known else None,
        "recording": task.get("_recording"),
    }


def breakdown(tasks, as_of: date | None = None) -> dict:
    items = [task_item(task, as_of) for task in tasks]
    items.sort(key=lambda task: (task["assigned_day"] or "", (task["person"] or "").casefold()))
    return {"items": items, "counts": {key: sum(item["category"] == key for item in items) for key in CATEGORIES},
            "total": len(items)}


def weekly_breakdown(week: dict, as_of: date | None = None) -> dict:
    tasks = week_tasks(week).values()
    if as_of is not None:
        tasks = [task for task in tasks if day_of(task["created_at"]) <= as_of]
    details = breakdown(tasks, as_of)
    items = details["items"]
    done = sum(item["status"] == "completed" for item in items) if all(item["status"] for item in items) else None
    return {"week_start": week["week_start"], "label": week.get("week_label"), "done": done, **details}


def comparison(data: dict | None) -> dict | None:
    if not data or data.get("avg_before") is None or data.get("avg_after") is None:
        return None
    before, after = data["avg_before"], data["avg_after"]
    improvement = data.get("is_improvement")
    return {
        "before": data.get("avg_before_text") or str(before), "after": data.get("avg_after_text") or str(after),
        "trend": "neutral" if before == after or not isinstance(improvement, bool)
        else "improved" if improvement else "declined",
    }
