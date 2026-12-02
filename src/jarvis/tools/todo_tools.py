"""To-do list with due dates: the list Jarvis keeps for the user and shows on the Desk.

Items live in data/todos.json. A due date may be written the way people say it ("tomorrow 9am", "friday",
"in 2 hours") or as an ISO date. When an item with a time falls due, the core announces it once.
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from ..config import DATA_DIR
from ..policy import Tier
from .registry import Args, ToolError, tool

_FILE = DATA_DIR / "todos.json"
_lock = threading.Lock()
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_TIME = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", re.IGNORECASE)


def _path() -> Path:
    return _FILE


def load() -> list[dict[str, Any]]:
    try:
        data = json.loads(_path().read_text("utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save(items: list[dict[str, Any]]) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=1), "utf-8")
    os.replace(tmp, path)  # never leaves a half-written list behind


def parse_due(text: str, now: datetime | None = None) -> str:
    """'' or a local ISO timestamp (date only when no time was given). Raises ToolError when not understood."""
    raw = text.strip().lower()
    if not raw:
        return ""
    now = now or datetime.now()
    try:
        parsed = datetime.fromisoformat(text.strip())
        return parsed.isoformat(timespec="minutes") if ("t" in raw or ":" in raw) else parsed.date().isoformat()
    except ValueError:
        pass
    relative = re.fullmatch(r"in\s+(\d{1,4})\s*(min|mins|minute|minutes|h|hr|hrs|hour|hours|day|days|week|weeks)", raw)
    if relative:
        amount, unit = int(relative.group(1)), relative.group(2)
        delta = (timedelta(minutes=amount) if unit.startswith("min") else timedelta(hours=amount) if unit[0] == "h"
                 else timedelta(days=amount) if unit.startswith("day") else timedelta(weeks=amount))
        when = now + delta
        return when.isoformat(timespec="minutes") if delta < timedelta(days=1) else when.date().isoformat()

    day = None
    rest = raw
    for word, offset in (("day after tomorrow", 2), ("tomorrow", 1), ("tonight", 0), ("today", 0)):
        if word in rest:
            day = now.date() + timedelta(days=offset)
            rest = rest.replace(word, " ")
            if word == "tonight" and not _TIME.search(rest):
                rest += " 20:00"
            break
    if day is None:
        for index, name in enumerate(_WEEKDAYS):
            match = re.search(rf"\b(next\s+)?{name[:3]}(?:{name[3:]})?\b", rest)
            if match:
                ahead = (index - now.weekday()) % 7 or 7
                day = now.date() + timedelta(days=ahead + (7 if match.group(1) and ahead < 7 else 0))
                rest = rest.replace(match.group(0), " ")
                break
    rest = re.sub(r"\b(at|by|on|this|morning|afternoon|evening)\b", " ", rest).strip()
    clock = _TIME.search(rest) if rest else None
    if clock and (clock.group(2) or clock.group(3) or day is not None):
        hour, minute, half = int(clock.group(1)), int(clock.group(2) or 0), (clock.group(3) or "").lower()
        if half == "pm" and hour < 12:
            hour += 12
        if half == "am" and hour == 12:
            hour = 0
        if hour > 23 or minute > 59:
            raise ToolError(f"'{text}' is not a time I understand.")
        base = day or now.date()
        when = datetime.combine(base, datetime.min.time()).replace(hour=hour, minute=minute)
        if day is None and when <= now:
            when += timedelta(days=1)  # "5pm" said at 6pm means tomorrow
        return when.isoformat(timespec="minutes")
    if day is not None:
        return day.isoformat()
    raise ToolError(f"I could not read '{text}' as a due date. Try 'tomorrow 9am', 'friday' or 2026-12-31T18:00.")


def due_state(item: dict[str, Any], now: datetime | None = None) -> str:
    """overdue | today | upcoming | none"""
    due = item.get("due") or ""
    if not due:
        return "none"
    now = now or datetime.now()
    try:
        when = datetime.fromisoformat(due)
    except ValueError:
        return "none"
    has_time = "T" in due
    if (has_time and when < now) or (not has_time and when.date() < now.date()):
        return "overdue"
    return "today" if when.date() == now.date() else "upcoming"


_ORDER = {"overdue": 0, "today": 1, "upcoming": 2, "none": 3}
_PRIORITY = {"high": 0, "normal": 1, "low": 2}


def open_items(now: datetime | None = None) -> list[dict[str, Any]]:
    """Unfinished items, most pressing first, each with its `state`."""
    items = [dict(i, state=due_state(i, now)) for i in load() if not i.get("done")]
    items.sort(key=lambda i: (_ORDER[i["state"]], _PRIORITY.get(i.get("priority", "normal"), 1),
                              i.get("due") or "9999", i.get("created", "")))
    return items


def done_recently(limit: int = 6) -> list[dict[str, Any]]:
    """The last few finished items, newest first."""
    done = sorted((i for i in load() if i.get("done")), key=lambda i: i.get("done_at", ""), reverse=True)
    return done[:limit]


def add(title: str, due: str = "", priority: str = "normal", notes: str = "", source: str = "user",
        noticed_in: str = "", noticed_detail: str = "", auto_key: str = "") -> dict[str, Any]:
    """`noticed_in` ("Weather", "Messages") and `noticed_detail` say where an item Jarvis added by itself came from."""
    item = {"id": uuid.uuid4().hex[:8], "title": title.strip()[:200], "notes": notes.strip(), "due": parse_due(due),
            "priority": priority, "done": False, "created": datetime.now().isoformat(timespec="seconds"),
            "done_at": "", "source": source, "announced": False, "noticed_in": noticed_in[:40],
            "noticed_detail": noticed_detail[:120], "auto_key": auto_key}
    with _lock:
        items = load()
        items.append(item)
        _save(items)
    return item


def drop_stale_noticed(today: str) -> int:
    """Remove unfinished items Jarvis noticed for an earlier day (yesterday's umbrella is no use today)."""
    with _lock:
        items = load()
        keep = [i for i in items if not (i.get("auto_key") and not i.get("done") and i.get("noticed_in") == "Weather"
                                         and (i.get("due") or today)[:10] < today)]
        if len(keep) != len(items):
            _save(keep)
        return len(items) - len(keep)


def _find(items: list[dict[str, Any]], ref: str) -> dict[str, Any]:
    """By id, or by the words of the title when the model was not given an id."""
    wanted = ref.strip().lower()
    for item in items:
        if item["id"] == wanted:
            return item
    matches = [i for i in items if not i.get("done") and wanted and wanted in i["title"].lower()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ToolError("More than one to-do matches: " + "; ".join(f"{m['title']} ({m['id']})" for m in matches[:5]))
    raise ToolError(f"No to-do matches '{ref}'.")


def complete(ref: str, done: bool = True) -> dict[str, Any]:
    with _lock:
        items = load()
        item = _find(items, ref)
        item["done"] = done
        item["done_at"] = datetime.now().isoformat(timespec="seconds") if done else ""
        _save(items)
    return item


def take_due(now: datetime | None = None) -> list[dict[str, Any]]:
    """Items whose time has just arrived and that have not been announced yet (marks them announced)."""
    now = now or datetime.now()
    fired: list[dict[str, Any]] = []
    with _lock:
        items = load()
        for item in items:
            due = item.get("due") or ""
            if item.get("done") or item.get("announced") or "T" not in due:
                continue
            try:
                when = datetime.fromisoformat(due)
            except ValueError:
                continue
            if when <= now:
                item["announced"] = True
                if now - when < timedelta(hours=6):  # do not announce a backlog after days away
                    fired.append(dict(item))
        if any(i.get("announced") for i in items):
            _save(items)
    return fired


def _notify() -> None:
    from . import context

    hub = getattr(context, "_hub", None)
    if hub is not None and hasattr(hub, "desk_changed"):
        hub.desk_changed()


class TodoAddArgs(Args):
    title: str = Field(..., min_length=1, max_length=200, description="What needs doing")
    due: str = Field("", max_length=60, description="When: 'today', 'tomorrow 9am', 'friday', 'in 2 hours' or an ISO date/time. Empty for no date.")
    priority: Literal["high", "normal", "low"] = "normal"
    notes: str = Field("", max_length=1000)


@tool("todo_add", "Add an item to the user's to-do list, optionally with a due date and priority.",
      TodoAddArgs, Tier.T1, summary=lambda a: f"To-do: {a.title[:60]}")
async def todo_add(a: TodoAddArgs) -> dict:
    item = add(a.title, a.due, a.priority, a.notes, source="jarvis")
    _notify()
    return {"added": item}


class TodoListArgs(Args):
    include_done: bool = Field(False, description="Also list items finished in the last 7 days")


@tool("todo_list", "List the user's to-do items, most pressing first (overdue, due today, upcoming, undated).",
      TodoListArgs, Tier.T0, summary=lambda a: "List to-dos")
async def todo_list(a: TodoListArgs) -> dict:
    items = open_items()
    out: dict[str, Any] = {"open": items, "count": len(items),
                           "overdue": sum(i["state"] == "overdue" for i in items),
                           "due_today": sum(i["state"] == "today" for i in items)}
    if a.include_done:
        cutoff = (datetime.now() - timedelta(days=7)).isoformat()
        out["done_recently"] = [i for i in load() if i.get("done") and (i.get("done_at") or "") >= cutoff]
    return out


class TodoDoneArgs(Args):
    item: str = Field(..., min_length=1, max_length=200, description="The item's id, or words from its title")
    done: bool = Field(True, description="False re-opens a finished item")


@tool("todo_done", "Tick off a to-do item (or re-open it).",
      TodoDoneArgs, Tier.T1, summary=lambda a: f"{'Done' if a.done else 'Re-open'}: {a.item[:60]}")
async def todo_done(a: TodoDoneArgs) -> dict:
    item = complete(a.item, a.done)
    _notify()
    return {"updated": item, "remaining": len(open_items())}


class TodoUpdateArgs(Args):
    item: str = Field(..., min_length=1, max_length=200, description="The item's id, or words from its title")
    title: str | None = Field(None, max_length=200)
    due: str | None = Field(None, max_length=60, description="New due date; an empty string removes it")
    priority: Literal["high", "normal", "low"] | None = None
    notes: str | None = Field(None, max_length=1000)


@tool("todo_update", "Change a to-do item's title, due date, priority or notes.",
      TodoUpdateArgs, Tier.T1, summary=lambda a: f"Update to-do: {a.item[:60]}")
async def todo_update(a: TodoUpdateArgs) -> dict:
    with _lock:
        items = load()
        item = _find(items, a.item)
        if a.title:
            item["title"] = a.title.strip()
        if a.due is not None:
            item["due"], item["announced"] = parse_due(a.due), False
        if a.priority:
            item["priority"] = a.priority
        if a.notes is not None:
            item["notes"] = a.notes.strip()
        _save(items)
    _notify()
    return {"updated": item}


class TodoDeleteArgs(Args):
    item: str = Field(..., min_length=1, max_length=200, description="The item's id, or words from its title")


@tool("todo_delete", "Remove a to-do item from the list entirely.",
      TodoDeleteArgs, Tier.T1, summary=lambda a: f"Delete to-do: {a.item[:60]}")
async def todo_delete(a: TodoDeleteArgs) -> dict:
    with _lock:
        items = load()
        item = _find(items, a.item)
        items.remove(item)
        _save(items)
    _notify()
    return {"deleted": item["title"], "remaining": len([i for i in items if not i.get("done")])}
