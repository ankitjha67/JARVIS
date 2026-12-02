"""Dashboard data tools: generate chart-ready data from real sources for the
HUD's dashboard panels.

The Desk has five tabs (Home/Life/Comms/Work/You) with rich data
visualisations — activity charts, health metrics, productivity scores, and
communication analytics.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from ..config import DATA_DIR
from ..policy import Tier
from .registry import Args, ToolError, tool

log = logging.getLogger(__name__)

_DASH_DIR = DATA_DIR / "dashboard"


HISTORY_LINES = 500  # per widget; older snapshots are dropped when the file grows past twice this


def _dash_dir() -> Path:
    _DASH_DIR.mkdir(parents=True, exist_ok=True)
    return _DASH_DIR


def load_widgets() -> dict[str, dict[str, Any]]:
    try:
        data = json.loads((_dash_dir() / "widgets.json").read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _latest(widget_id: str) -> dict[str, Any] | None:
    try:
        return json.loads((_dash_dir() / "data" / f"{widget_id}_latest.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None


def widgets_with_data(tab: str | None = None) -> list[dict[str, Any]]:
    """Every registered widget with its latest reading, for the Desk."""
    out = []
    for wid, widget in load_widgets().items():
        if tab and widget.get("tab") != tab:
            continue
        out.append({**widget, "data": _latest(wid)})
    return out


def _notify() -> None:
    from . import context

    hub = getattr(context, "_hub", None)
    if hub is not None and hasattr(hub, "desk_changed"):
        hub.desk_changed()


# ---------------------------------------------------------------------------
# Widget registration
# ---------------------------------------------------------------------------

class WidgetAddArgs(Args):
    widget_id: str = Field(..., min_length=1, max_length=60, pattern=r"^[a-z0-9][a-z0-9_-]*$",
                           description="Unique widget identifier: lower-case letters, digits, - and _")
    title: str = Field(..., min_length=1, max_length=100)
    widget_type: Literal["stat", "line_chart", "bar_chart", "pie_chart", "gauge", "list", "heatmap"] = Field("stat")
    tab: Literal["home", "life", "comms", "work", "you"] = Field("home", description="Dashboard tab")
    data_source: str = Field("", description="Tool name or data path that feeds this widget")
    config: dict[str, Any] = Field(default_factory=dict)


@tool("dashboard_widget_add", "Add a card to the Desk in the HUD (a number, a chart, a gauge or a list). "
      "Fill it with dashboard_push.",
      WidgetAddArgs, Tier.T1,
      summary=lambda a: f"Add widget: {a.title} ({a.widget_type})")
async def dashboard_widget_add(a: WidgetAddArgs) -> dict:
    widgets_file = _dash_dir() / "widgets.json"
    widgets = {}
    if widgets_file.exists():
        widgets = json.loads(widgets_file.read_text("utf-8"))

    widgets[a.widget_id] = {
        "id": a.widget_id,
        "title": a.title,
        "type": a.widget_type,
        "tab": a.tab,
        "data_source": a.data_source,
        "config": a.config,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    widgets_file.write_text(json.dumps(widgets, ensure_ascii=False, indent=2), "utf-8")
    _notify()
    return {"added": a.widget_id, "tab": a.tab, "total_widgets": len(widgets)}


class WidgetRemoveArgs(Args):
    widget_id: str = Field(..., min_length=1, max_length=60, pattern=r"^[a-z0-9][a-z0-9_-]*$")


@tool("dashboard_widget_remove", "Remove a card from the Desk, with its stored readings.",
      WidgetRemoveArgs, Tier.T1, summary=lambda a: f"Remove widget: {a.widget_id}")
async def dashboard_widget_remove(a: WidgetRemoveArgs) -> dict:
    widgets = load_widgets()
    if a.widget_id not in widgets:
        raise ToolError(f"There is no widget called {a.widget_id}.")
    del widgets[a.widget_id]
    (_dash_dir() / "widgets.json").write_text(json.dumps(widgets, ensure_ascii=False, indent=2), "utf-8")
    for suffix in ("_latest.json", "_history.jsonl"):
        (_dash_dir() / "data" / f"{a.widget_id}{suffix}").unlink(missing_ok=True)
    _notify()
    return {"removed": a.widget_id, "total_widgets": len(widgets)}


# ---------------------------------------------------------------------------
# Push data to a widget
# ---------------------------------------------------------------------------

class WidgetDataArgs(Args):
    widget_id: str = Field(..., pattern=r"^[a-z0-9][a-z0-9_-]*$", max_length=60, description="Target widget ID")
    value: float | str | None = Field(None, description="The headline number or text")
    series: list[dict[str, Any]] = Field(default_factory=list, max_length=200,
                                          description="Chart points or list rows: [{label, value}, ...]")
    label: str = Field("", description="Display label for the value")
    trend: Literal["up", "down", "flat", ""] = Field("")
    metadata: dict[str, Any] = Field(default_factory=dict)


@tool("dashboard_push", "Give a Desk card its current reading (and chart points). The card updates at once.",
      WidgetDataArgs, Tier.T0,
      summary=lambda a: f"Push data to {a.widget_id}")
async def dashboard_push(a: WidgetDataArgs) -> dict:
    if a.widget_id not in load_widgets():
        raise ToolError(f"There is no widget called {a.widget_id}. Create it with dashboard_widget_add first.")
    data_dir = _dash_dir() / "data"
    data_dir.mkdir(exist_ok=True)

    snapshot = {
        "widget_id": a.widget_id,
        "value": a.value,
        "series": a.series,
        "label": a.label,
        "trend": a.trend,
        "metadata": a.metadata,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }

    latest = data_dir / f"{a.widget_id}_latest.json"
    latest.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), "utf-8")

    history = data_dir / f"{a.widget_id}_history.jsonl"
    with history.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(snapshot, ensure_ascii=False) + "\n")
    if history.stat().st_size > 400_000:
        lines = history.read_text("utf-8").splitlines()
        if len(lines) > HISTORY_LINES * 2:
            history.write_text("\n".join(lines[-HISTORY_LINES:]) + "\n", "utf-8")
    _notify()

    return {"pushed": a.widget_id, "timestamp": snapshot["timestamp"]}


# ---------------------------------------------------------------------------
# Read dashboard state
# ---------------------------------------------------------------------------

class DashboardReadArgs(Args):
    tab: str | None = Field(None, description="Filter by tab: home, life, comms, work, you")
    include_data: bool = Field(True, description="Include latest data for each widget")


@tool("dashboard_read", "Read the current dashboard state with widget data.",
      DashboardReadArgs, Tier.T0,
      summary=lambda a: f"Dashboard: {a.tab or 'all tabs'}")
async def dashboard_read(a: DashboardReadArgs) -> dict:
    widgets_file = _dash_dir() / "widgets.json"
    if not widgets_file.exists():
        return {"widgets": [], "count": 0}

    widgets = json.loads(widgets_file.read_text("utf-8"))
    result = []

    for wid, widget in widgets.items():
        if a.tab and widget.get("tab") != a.tab:
            continue
        entry = dict(widget)
        if a.include_data:
            data_file = _dash_dir() / "data" / f"{wid}_latest.json"
            if data_file.exists():
                try:
                    entry["data"] = json.loads(data_file.read_text("utf-8"))
                except Exception:
                    entry["data"] = None
        result.append(entry)

    return {"widgets": result, "count": len(result)}


# ---------------------------------------------------------------------------
# Snapshot the entire dashboard
# ---------------------------------------------------------------------------

class DashboardSnapshotArgs(Args):
    pass


@tool("dashboard_snapshot", "Save a timestamped snapshot of all dashboard data.",
      DashboardSnapshotArgs, Tier.T0,
      summary=lambda a: "Dashboard snapshot")
async def dashboard_snapshot(a: DashboardSnapshotArgs) -> dict:
    snap_dir = _dash_dir() / "snapshots"
    snap_dir.mkdir(exist_ok=True)

    widgets_file = _dash_dir() / "widgets.json"
    widgets = json.loads(widgets_file.read_text("utf-8")) if widgets_file.exists() else {}

    snapshot = {"timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"), "widgets": {}}
    data_dir = _dash_dir() / "data"

    for wid in widgets:
        latest = data_dir / f"{wid}_latest.json"
        if latest.exists():
            try:
                snapshot["widgets"][wid] = json.loads(latest.read_text("utf-8"))
            except Exception:
                continue

    path = snap_dir / f"snap_{time.strftime('%Y%m%d_%H%M%S')}.json"
    path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), "utf-8")
    return {"saved": str(path), "widget_count": len(snapshot["widgets"])}


# ---------------------------------------------------------------------------
# Show a card
# ---------------------------------------------------------------------------

CARDS = ("desk", "weather", "todo", "agenda", "messages", "news", "health", "memos", "traffic")
_CARD_TAB = {"todo": "home", "agenda": "home", "messages": "comms", "news": "work", "health": "you",
             "memos": "comms", "traffic": "life", "desk": "home", "weather": ""}


class DeskShowArgs(Args):
    card: Literal["desk", "weather", "todo", "agenda", "messages", "news", "health", "memos", "traffic"] = Field(
        ..., description="Which card to bring forward")


@tool("desk_show", "Bring a card forward in the HUD: the Desk, weather, to-do list, agenda, messages, news, "
      "health, voice memos or traffic. Use when the user says 'show me my …'.",
      DeskShowArgs, Tier.T0, summary=lambda a: f"Show the {a.card} card")
async def desk_show(a: DeskShowArgs) -> dict:
    from . import context

    hub = getattr(context, "_hub", None)
    if hub is None or not hasattr(hub, "show_card"):
        raise ToolError("The display is not available.")
    hub.show_card(a.card, _CARD_TAB[a.card])
    return {"shown": a.card}
