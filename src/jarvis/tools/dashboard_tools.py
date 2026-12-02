"""Dashboard data tools: generate chart-ready data from real sources for the
HUD's dashboard panels.

Inspired by K.A.R.A's 5-tab desk (Home/Life/Comms/Work/You) with rich data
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
from .registry import Args, tool

log = logging.getLogger(__name__)

_DASH_DIR = DATA_DIR / "dashboard"


def _dash_dir() -> Path:
    _DASH_DIR.mkdir(parents=True, exist_ok=True)
    return _DASH_DIR


# ---------------------------------------------------------------------------
# Widget registration
# ---------------------------------------------------------------------------

class WidgetAddArgs(Args):
    widget_id: str = Field(..., min_length=1, max_length=60, description="Unique widget identifier")
    title: str = Field(..., min_length=1, max_length=100)
    widget_type: Literal["stat", "line_chart", "bar_chart", "pie_chart", "gauge", "list", "heatmap"] = Field("stat")
    tab: Literal["home", "life", "comms", "work", "you"] = Field("home", description="Dashboard tab")
    data_source: str = Field("", description="Tool name or data path that feeds this widget")
    config: dict[str, Any] = Field(default_factory=dict)


@tool("dashboard_widget_add", "Register a dashboard widget for the HUD.",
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
    return {"added": a.widget_id, "tab": a.tab, "total_widgets": len(widgets)}


# ---------------------------------------------------------------------------
# Push data to a widget
# ---------------------------------------------------------------------------

class WidgetDataArgs(Args):
    widget_id: str = Field(..., description="Target widget ID")
    value: Any = Field(None, description="Stat value or primary metric")
    series: list[dict[str, Any]] = Field(default_factory=list,
                                          description="Chart data points: [{label, value}, ...]")
    label: str = Field("", description="Display label for the value")
    trend: Literal["up", "down", "flat", ""] = Field("")
    metadata: dict[str, Any] = Field(default_factory=dict)


@tool("dashboard_push", "Push data to a dashboard widget.",
      WidgetDataArgs, Tier.T0,
      summary=lambda a: f"Push data to {a.widget_id}")
async def dashboard_push(a: WidgetDataArgs) -> dict:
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
