"""Situation room: multi-feed aggregator that ingests data from various sources
and produces AI-written periodic briefings.

Inspired by K.A.R.A's Bangkok flood scenario where it ingested 13 data feeds
(traffic, weather, news, social, government) to provide real-time situational
awareness with periodic AI-summarised briefings.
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

_SIT_DIR = DATA_DIR / "situation_room"


def _sit_dir() -> Path:
    _SIT_DIR.mkdir(parents=True, exist_ok=True)
    return _SIT_DIR


# ---------------------------------------------------------------------------
# Feed management
# ---------------------------------------------------------------------------

class FeedAddArgs(Args):
    name: str = Field(..., min_length=1, max_length=100, description="Feed name")
    feed_type: Literal["rss", "api", "webhook", "manual", "scrape"] = Field("manual")
    url: str = Field("", max_length=500, description="Feed URL (for rss/api/scrape)")
    interval_minutes: int = Field(30, ge=5, le=1440, description="Poll interval in minutes")
    tags: list[str] = Field(default_factory=list, description="Category tags: news, weather, traffic, social, gov, etc.")
    config: dict[str, Any] = Field(default_factory=dict, description="Feed-specific configuration")


@tool("situation_feed_add", "Add a data feed to the situation room for monitoring.",
      FeedAddArgs, Tier.T1,
      summary=lambda a: f"Add feed: {a.name} ({a.feed_type})")
async def situation_feed_add(a: FeedAddArgs) -> dict:
    feeds_file = _sit_dir() / "feeds.json"
    feeds = []
    if feeds_file.exists():
        feeds = json.loads(feeds_file.read_text("utf-8"))

    feed = {
        "id": f"feed_{int(time.time())}_{a.name.lower().replace(' ', '_')[:30]}",
        "name": a.name,
        "type": a.feed_type,
        "url": a.url,
        "interval_minutes": a.interval_minutes,
        "tags": a.tags,
        "config": a.config,
        "active": True,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "last_poll": None,
        "item_count": 0,
    }
    feeds.append(feed)
    feeds_file.write_text(json.dumps(feeds, ensure_ascii=False, indent=2), "utf-8")
    return {"added": feed["id"], "name": a.name, "total_feeds": len(feeds)}


class FeedListArgs(Args):
    active_only: bool = Field(True)


@tool("situation_feed_list", "List all configured situation room feeds.",
      FeedListArgs, Tier.T0,
      summary=lambda a: "List situation feeds")
async def situation_feed_list(a: FeedListArgs) -> dict:
    feeds_file = _sit_dir() / "feeds.json"
    if not feeds_file.exists():
        return {"feeds": [], "count": 0}
    feeds = json.loads(feeds_file.read_text("utf-8"))
    if a.active_only:
        feeds = [f for f in feeds if f.get("active")]
    return {"feeds": feeds, "count": len(feeds)}


# ---------------------------------------------------------------------------
# Ingest items from feeds
# ---------------------------------------------------------------------------

class SitIngestArgs(Args):
    feed_id: str = Field(..., description="Feed ID to ingest into")
    items: list[dict[str, Any]] = Field(..., min_length=1, max_length=50,
                                         description="List of items: each has title, summary, source, timestamp")


@tool("situation_ingest", "Ingest data items into a situation room feed.",
      SitIngestArgs, Tier.T1,
      summary=lambda a: f"Ingest {len(a.items)} items into {a.feed_id}")
async def situation_ingest(a: SitIngestArgs) -> dict:
    items_dir = _sit_dir() / "items"
    items_dir.mkdir(exist_ok=True)

    ingested = 0
    for item in a.items:
        item_id = f"{a.feed_id}_{int(time.time() * 1000)}_{ingested}"
        entry = {
            "id": item_id,
            "feed_id": a.feed_id,
            "title": item.get("title", ""),
            "summary": item.get("summary", ""),
            "source": item.get("source", ""),
            "url": item.get("url", ""),
            "timestamp": item.get("timestamp", time.strftime("%Y-%m-%dT%H:%M:%S")),
            "severity": item.get("severity", "info"),
            "ingested_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        path = items_dir / f"{item_id}.json"
        path.write_text(json.dumps(entry, ensure_ascii=False, indent=2), "utf-8")
        ingested += 1

    return {"ingested": ingested, "feed_id": a.feed_id}


# ---------------------------------------------------------------------------
# Generate situation briefing
# ---------------------------------------------------------------------------

class SitBriefingArgs(Args):
    hours: int = Field(24, ge=1, le=168, description="Look back N hours")
    tags: list[str] = Field(default_factory=list, description="Filter by feed tags")
    limit: int = Field(50, ge=10, le=200)


@tool("situation_briefing", "Generate a situation briefing from recent feed items.",
      SitBriefingArgs, Tier.T0,
      summary=lambda a: f"Situation briefing (last {a.hours}h)")
async def situation_briefing(a: SitBriefingArgs) -> dict:
    items_dir = _sit_dir() / "items"
    if not items_dir.exists():
        return {"items": [], "summary": "No data ingested yet.", "count": 0}

    cutoff = time.time() - (a.hours * 3600)
    items = []

    for f in sorted(items_dir.glob("*.json"), reverse=True):
        if len(items) >= a.limit:
            break
        try:
            item = json.loads(f.read_text("utf-8"))
            ingested = item.get("ingested_at", "")
            if ingested:
                ts = time.mktime(time.strptime(ingested, "%Y-%m-%dT%H:%M:%S"))
                if ts < cutoff:
                    continue
            items.append(item)
        except Exception:
            continue

    by_severity: dict[str, int] = {}
    for item in items:
        sev = item.get("severity", "info")
        by_severity[sev] = by_severity.get(sev, 0) + 1

    briefing_path = _sit_dir() / f"briefing_{time.strftime('%Y%m%d_%H%M%S')}.json"
    briefing = {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "hours": a.hours,
        "item_count": len(items),
        "by_severity": by_severity,
        "items": items,
    }
    briefing_path.write_text(json.dumps(briefing, ensure_ascii=False, indent=2), "utf-8")

    return {
        "item_count": len(items),
        "by_severity": by_severity,
        "items": [{"title": i["title"], "severity": i["severity"], "source": i.get("source", "")} for i in items[:20]],
        "saved_to": str(briefing_path),
        "hint": "Use the LLM to summarise this briefing into a narrative for the user.",
    }


# ---------------------------------------------------------------------------
# Alert thresholds
# ---------------------------------------------------------------------------

class SitAlertArgs(Args):
    name: str = Field(..., min_length=1, max_length=100)
    condition: str = Field(..., description="Alert condition: keyword match, severity threshold, or count threshold")
    threshold: int = Field(1, ge=1, description="Number of matching items to trigger")
    tags: list[str] = Field(default_factory=list)


@tool("situation_alert", "Set an alert threshold for situation room events.",
      SitAlertArgs, Tier.T1,
      summary=lambda a: f"Set alert: {a.name}")
async def situation_alert(a: SitAlertArgs) -> dict:
    alerts_file = _sit_dir() / "alerts.json"
    alerts = []
    if alerts_file.exists():
        alerts = json.loads(alerts_file.read_text("utf-8"))

    alert = {
        "id": f"alert_{int(time.time())}",
        "name": a.name,
        "condition": a.condition,
        "threshold": a.threshold,
        "tags": a.tags,
        "active": True,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "triggered_count": 0,
    }
    alerts.append(alert)
    alerts_file.write_text(json.dumps(alerts, ensure_ascii=False, indent=2), "utf-8")
    return {"alert_set": alert["id"], "name": a.name, "total_alerts": len(alerts)}
