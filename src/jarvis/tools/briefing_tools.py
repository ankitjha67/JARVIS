"""The briefing: what the day looks like, from live data.

`briefing_generate` reads the same snapshot the Desk shows — weather and air quality, to-dos, the next day and
a half of reminders and schedules, unread messages, headlines from followed feeds and the fitness log — and
returns it with a ready-to-speak summary. Each briefing is saved so earlier ones can be looked up.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from ..config import DATA_DIR
from ..policy import Tier
from .registry import Args, tool

log = logging.getLogger(__name__)

_BRIEFINGS_DIR = DATA_DIR / "briefings"
KEEP = 60
Section = Literal["weather", "tasks", "agenda", "messages", "news", "health"]


def _briefings_dir() -> Path:
    _BRIEFINGS_DIR.mkdir(parents=True, exist_ok=True)
    return _BRIEFINGS_DIR


def _hub() -> Any:
    from . import context

    return context._hub  # type: ignore[attr-defined]


def _sections(snap: dict[str, Any], wanted: list[str]) -> dict[str, Any]:
    report = snap["weather"]["report"]
    built: dict[str, Any] = {
        "weather": ({"summary": report["summary"], "current": report["current"], "today": report["daily"][:1],
                     "air_quality": {k: v for k, v in (report.get("air") or {}).items() if k != "next_24h"} or None,
                     "advisories": report["advisories"]} if report else {"unavailable": snap["weather"]["error"]}),
        "tasks": {"overdue": snap["todos"]["overdue"], "due_today": snap["todos"]["due_today"],
                  "open": snap["todos"]["count"],
                  "items": [{"title": i["title"], "due": i["due"], "state": i["state"], "priority": i["priority"]}
                            for i in snap["todos"]["items"]]},
        "agenda": snap["agenda"],
        "messages": {"counts": snap["inbox"]["counts"], "connected": snap["inbox"]["sources"],
                     "latest_unread": [m for m in snap["inbox"]["latest"] if not m["read"]][:6]},
        "news": {"feeds_followed": snap["news"]["feeds"], "by_severity": snap["news"]["by_severity"],
                 "headlines": [{"title": i["title"], "source": i["source"], "severity": i["severity"]}
                               for i in snap["news"]["items"][:8]]},
        "health": {"today": snap["health"].get("today", {}), "last_night": snap["health"].get("last_night", {}),
                   "connected": snap["health"].get("connected", [])},
    }
    return {name: built[name] for name in wanted if name in built}


class BriefingArgs(Args):
    sections: list[Section] = Field(
        default_factory=lambda: ["weather", "tasks", "agenda", "messages", "news", "health"],
        description="Which parts to include",
    )
    refresh: bool = Field(False, description="Re-read feeds, mail and weather first instead of using recent copies")
    save: bool = Field(True, description="Keep this briefing in the history")


@tool("briefing_generate", "The user's briefing from live data: weather and air quality, to-dos, upcoming "
      "reminders and schedules, unread messages, headlines and the fitness log, with a summary to speak. "
      "Use for 'good morning', 'brief me' or 'what does my day look like'.",
      BriefingArgs, Tier.T0, taints=True, summary=lambda a: f"Briefing ({len(a.sections)} sections)")
async def briefing_generate(a: BriefingArgs) -> dict:
    from .. import desk
    from . import inbox_tools

    hub = _hub()
    if a.refresh:
        await inbox_tools.sync_all()
    snap = await desk.snapshot(hub, fresh=a.refresh)
    briefing = {"timestamp": snap["now"], "greeting": snap["greeting"], "spoken": snap["briefing"],
                "sections": _sections(snap, list(a.sections))}
    if a.save:
        folder = _briefings_dir()
        path = folder / f"{datetime.now().strftime('%Y-%m-%d_%H%M%S')}.json"
        path.write_text(json.dumps(briefing, ensure_ascii=False, indent=2, default=str), "utf-8")
        for old in sorted(folder.glob("*.json"))[:-KEEP]:
            old.unlink(missing_ok=True)
    if hasattr(hub, "desk_changed"):
        hub.desk_changed()
    return briefing


class BriefingHistoryArgs(Args):
    limit: int = Field(7, ge=1, le=30, description="Number of past briefings to list")
    date: str = Field("", pattern=r"^(\d{4}-\d{2}-\d{2})?$", description="Give a date (YYYY-MM-DD) to get that day's briefings in full")


@tool("briefing_history", "Past briefings: a list, or the full text for one date.",
      BriefingHistoryArgs, Tier.T0, taints=True, summary=lambda a: f"Briefings for {a.date}" if a.date else f"Last {a.limit} briefings")
async def briefing_history(a: BriefingHistoryArgs) -> dict:
    files = sorted(_briefings_dir().glob("*.json"), reverse=True)
    if a.date:
        files = [f for f in files if f.stem.startswith(a.date)]
    briefings = []
    for f in files[: a.limit]:
        try:
            data = json.loads(f.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        briefings.append(data if a.date else {"file": f.stem, "timestamp": data.get("timestamp", ""),
                                              "spoken": str(data.get("spoken", ""))[:240]})
    return {"briefings": briefings, "total": len(files)}


class QuickStatusArgs(Args):
    pass


@tool("briefing_quick", "A one-line status: time, the next thing due, unread messages and the weather now.",
      QuickStatusArgs, Tier.T0, summary=lambda a: "Quick status")
async def briefing_quick(a: QuickStatusArgs) -> dict:
    from .. import desk

    snap = await desk.snapshot(_hub())
    report = snap["weather"]["report"]
    nxt = snap["agenda"][0] if snap["agenda"] else None
    weather = (f"{report['current']['condition']}, {report['current']['temperature']:.0f}{report['units']['temperature']}"
               + (f", AQI {report['air']['us_aqi']:.0f}" if report.get("air") and report["air"].get("us_aqi") is not None else "")
               if report else "weather unavailable")
    line = (f"{datetime.now().strftime('%H:%M')} · {weather} · "
            + (f"next: {nxt['title']} at {nxt['time'][11:16]}" if nxt else "nothing scheduled")
            + f" · {snap['inbox']['counts']['total_unread']} unread · {snap['todos']['count']} to-dos"
            + (f" ({snap['todos']['overdue']} overdue)" if snap["todos"]["overdue"] else ""))
    return {"status": line, "greeting": snap["greeting"]}
