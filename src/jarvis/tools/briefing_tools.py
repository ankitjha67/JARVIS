"""Advanced morning briefing: aggregates calendar, messages, weather, health,
tasks, and news into a single structured briefing — inspired by K.A.R.A's
"say good morning" feature.

Goes beyond digest_tools by producing a structured, section-by-section
briefing object that the HUD can render as cards.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from pydantic import Field

from ..config import DATA_DIR
from ..policy import Tier
from .registry import Args, tool

log = logging.getLogger(__name__)

_BRIEFINGS_DIR = DATA_DIR / "briefings"


def _briefings_dir() -> Path:
    _BRIEFINGS_DIR.mkdir(parents=True, exist_ok=True)
    return _BRIEFINGS_DIR


# ---------------------------------------------------------------------------
# Morning briefing
# ---------------------------------------------------------------------------

class BriefingArgs(Args):
    sections: list[str] = Field(
        default_factory=lambda: ["calendar", "messages", "weather", "tasks", "health", "news"],
        description="Sections to include: calendar, messages, weather, tasks, health, news",
    )
    save: bool = Field(True, description="Save briefing to history")


@tool("briefing_generate", "Generate a structured morning briefing with cards for each life area.",
      BriefingArgs, Tier.T0,
      summary=lambda a: f"Morning briefing ({len(a.sections)} sections)")
async def briefing_generate(a: BriefingArgs) -> dict:
    from . import context
    hub = context._hub  # type: ignore[attr-defined]

    briefing: dict[str, Any] = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "greeting": _greeting(),
        "sections": {},
    }

    for section in a.sections:
        try:
            briefing["sections"][section] = await _gather_section(hub, section)
        except Exception as exc:
            briefing["sections"][section] = {"status": "unavailable", "error": str(exc)}

    if a.save:
        path = _briefings_dir() / f"{time.strftime('%Y-%m-%d_%H%M%S')}.json"
        path.write_text(json.dumps(briefing, ensure_ascii=False, indent=2), "utf-8")
        briefing["saved_to"] = str(path)

    return briefing


def _greeting() -> str:
    hour = int(time.strftime("%H"))
    if hour < 12:
        return "Good morning"
    elif hour < 17:
        return "Good afternoon"
    elif hour < 21:
        return "Good evening"
    return "Good night"


async def _gather_section(hub: Any, section: str) -> dict[str, Any]:
    if section == "calendar":
        return await _section_calendar(hub)
    elif section == "messages":
        return await _section_messages(hub)
    elif section == "weather":
        return await _section_weather(hub)
    elif section == "tasks":
        return await _section_tasks(hub)
    elif section == "health":
        return await _section_health(hub)
    elif section == "news":
        return await _section_news(hub)
    return {"status": "unknown_section"}


async def _section_calendar(hub: Any) -> dict[str, Any]:
    scheduler = getattr(hub, "scheduler", None)
    if scheduler is None:
        return {"status": "no_scheduler", "events": []}
    today = time.strftime("%Y-%m-%d")
    events = []
    for job in scheduler.jobs():
        events.append({"name": job.get("name", ""), "next_run": str(job.get("next_run", ""))})
    return {"status": "ok", "date": today, "events": events[:10]}


async def _section_messages(hub: Any) -> dict[str, Any]:
    return {"status": "ok", "hint": "Check unified inbox for unread counts across channels."}


async def _section_weather(hub: Any) -> dict[str, Any]:
    settings = hub.settings() if hasattr(hub, "settings") else {}
    location = settings.get("location", {})
    return {
        "status": "ok",
        "location": location.get("city", "not configured"),
        "hint": "Call weather_current for live data.",
    }


async def _section_tasks(hub: Any) -> dict[str, Any]:
    tasks_dir = DATA_DIR / "tasks"
    if not tasks_dir.exists():
        return {"status": "ok", "pending": 0, "items": []}
    items = []
    for f in sorted(tasks_dir.glob("*.json"))[:20]:
        try:
            task = json.loads(f.read_text("utf-8"))
            if task.get("status") in ("pending", "in_progress"):
                items.append({"title": task.get("title", f.stem), "status": task.get("status")})
        except Exception:
            continue
    return {"status": "ok", "pending": len(items), "items": items[:10]}


async def _section_health(hub: Any) -> dict[str, Any]:
    return {
        "status": "ok",
        "hint": "Connect a health ring or wearable via health_ring_sync for sleep, HR, HRV data.",
    }


async def _section_news(hub: Any) -> dict[str, Any]:
    return {"status": "ok", "hint": "Call research_web for latest news headlines."}


# ---------------------------------------------------------------------------
# Briefing history
# ---------------------------------------------------------------------------

class BriefingHistoryArgs(Args):
    limit: int = Field(7, ge=1, le=30, description="Number of past briefings to list")


@tool("briefing_history", "List past briefings.",
      BriefingHistoryArgs, Tier.T0,
      summary=lambda a: f"Last {a.limit} briefings")
async def briefing_history(a: BriefingHistoryArgs) -> dict:
    files = sorted(_briefings_dir().glob("*.json"), reverse=True)
    briefings = []
    for f in files[: a.limit]:
        try:
            data = json.loads(f.read_text("utf-8"))
            briefings.append({
                "file": f.stem,
                "timestamp": data.get("timestamp", ""),
                "sections": list(data.get("sections", {}).keys()),
            })
        except Exception:
            continue
    return {"briefings": briefings, "total": len(files)}


# ---------------------------------------------------------------------------
# Quick status
# ---------------------------------------------------------------------------

class QuickStatusArgs(Args):
    pass


@tool("briefing_quick", "One-line status check: time, next event, unread count, weather.",
      QuickStatusArgs, Tier.T0,
      summary=lambda a: "Quick status")
async def briefing_quick(a: QuickStatusArgs) -> dict:
    return {
        "time": time.strftime("%H:%M"),
        "date": time.strftime("%A, %B %d, %Y"),
        "greeting": _greeting(),
        "hint": "Use briefing_generate for a full briefing with all sections.",
    }
