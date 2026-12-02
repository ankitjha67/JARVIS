"""Health tools: what the wearables say, how to connect one, importing an export, and logging by hand.

All data is read from the health store (see jarvis/health.py), which takes readings from cloud accounts, a
phone, export files and what the user says. Nothing here reads a device directly.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from pydantic import Field

from .. import health
from ..policy import Tier
from .registry import Args, tool

Metric = Literal["sleep_minutes", "sleep_score", "sleep_efficiency", "deep_minutes", "rem_minutes", "light_minutes",
                 "awake_minutes", "resting_hr", "hrv_ms", "vo2_max", "spo2", "steps", "active_minutes", "calories",
                 "distance_km", "weight_kg", "body_temp_delta", "recovery", "stress"]

WATCH_GUIDES: dict[str, str] = {
    "Samsung Galaxy Watch": (
        "Two ways. (1) Import: on the phone open Samsung Health → Settings → Download personal data, copy the "
        "folder or zip to this computer and say 'import my health data from <path>'. (2) Keep it current: in "
        "Samsung Health → Settings → Health Connect, allow sharing; then use an automation app that reads Health "
        "Connect and posts it to Jarvis (see 'phone push')."),
    "Pixel Watch / Fitbit": "Create a personal app at dev.fitbit.com, copy its access token and save it as the key "
                            "'fitbit_token' in Settings → Keys. Or import a Google Takeout of your Fitbit data.",
    "Apple Watch": "On the iPhone open Health → your picture → Export All Health Data, copy export.zip to this "
                   "computer and say 'import my health data from <path>'. There is no live sync from Windows.",
    "Oura Ring": "Create a personal access token at cloud.ouraring.com and save it as the key 'oura_token'.",
    "Whoop": "Create an app at developer.whoop.com, authorise it and save the access token as 'whoop_token'.",
    "Withings": "Create an app at developer.withings.com, authorise it and save the access token as 'withings_token'.",
    "Ultrahuman Ring": "Copy your API token from the Ultrahuman developer portal and save it as 'ultrahuman_token'.",
    "Garmin": "Request your data at garmin.com → Account → Data Management → Export Your Data and import the zip, "
              "or export a report (sleep, steps) from Garmin Connect as CSV. Garmin offers no personal API.",
    "Polar": "Create a client at admin.polaraccesslink.com, authorise it and save the access token as 'polar_token'.",
    "Amazfit / Mi Band": "Export from Zepp Life or Mi Fitness (Profile → Settings → Account → Export data) and import "
                         "the folder or zip, or use the phone push route through Health Connect.",
    "Noise, boAt, Fire-Boltt, Titan, Realme, OnePlus": "Share the watch's app with Health Connect on the phone, then "
                                                       "use the phone push route (ask for a named brand for the steps).",
    "Strava": "Save an access token with the activity:read scope as 'strava_token'. Workouts only.",
    "Anything else": "Any app that can export a CSV with a date column and columns such as steps, sleep_minutes, "
                     "resting_hr, hrv_ms can be imported.",
}


def _notify() -> None:
    from . import context

    hub = getattr(context, "_hub", None)
    if hub is not None and hasattr(hub, "desk_changed"):
        hub.desk_changed()


def _plain(entries: dict[str, Any]) -> dict[str, Any]:
    """{metric: {"value", "unit", ...}} → short strings a model can read out."""
    out: dict[str, Any] = {}
    for name, entry in entries.items():
        if isinstance(entry, dict) and "value" in entry:
            value = entry["value"]
            text = f"{value:g} {entry['unit']}".replace(" /100", "/100")
            out[name] = text + (" (estimate)" if entry.get("estimated") else "")
        else:
            out[name] = entry
    return out


class HealthSummaryArgs(Args):
    days: int = Field(7, ge=1, le=30, description="How many days of history to include")


@tool("health_summary", "The user's health readings from their wearables: last night's sleep (duration, score, "
      "stages, efficiency), resting heart rate, HRV, VO2 max, SpO2, steps, active minutes, recovery, and the last "
      "days of each. Values marked as estimates were worked out by Jarvis, not measured.",
      HealthSummaryArgs, Tier.T0, taints=True, summary=lambda a: f"Health summary ({a.days} days)")
async def health_summary(a: HealthSummaryArgs) -> dict:
    data = await asyncio.to_thread(health.summary, a.days)
    if not data["today"] and not data["last_night"] and not any(len(d) > 2 for d in data["week"]):
        return {"readings": False, "connected": data["connected"],
                "note": "No health readings yet. Call health_sources to explain how to connect a watch or ring."}
    return {"readings": True, "connected": data["connected"], "last_sync": data["last_sync"],
            "today": _plain(data["today"]), "last_night": _plain(data["last_night"]), "baseline_14_days": data["baseline"],
            "week": data["week"]}


class HealthSyncArgs(Args):
    days: int = Field(7, ge=1, le=30, description="How many recent days to fetch")


@tool("health_sync", "Fetch recent readings from every wearable account that has a token saved (Oura, Fitbit, "
      "Whoop, Withings, Ultrahuman, Polar, Strava, Google Fit).", HealthSyncArgs, Tier.T0, summary=lambda a: "Sync wearables")
async def health_sync(a: HealthSyncArgs) -> dict:
    results = await health.sync_all(a.days)
    _notify()
    if not results:
        return {"synced": [], "note": "No wearable account has a token saved. Call health_sources for how to add one."}
    return {"synced": results}


class HealthImportArgs(Args):
    path: str = Field(..., min_length=1, max_length=500,
                      description="A health export on this computer: a folder, a .zip, Apple's export.xml or a .csv")


@tool("health_import", "Import a health export file or folder: Samsung Health (Galaxy Watch), Apple Health, "
      "Fitbit / Google Takeout, Garmin Connect, Google Fit, Zepp Life / Mi Fitness, Whoop, Strava, Oura, or any CSV "
      "with a date column.",
      HealthImportArgs, Tier.T1, taints=True, summary=lambda a: f"Import health data from {a.path[:60]}")
async def health_import(a: HealthImportArgs) -> dict:
    result = await asyncio.to_thread(health.import_path, a.path)
    _notify()
    return result


class HealthLogArgs(Args):
    metric: Metric = Field(..., description="Which reading")
    value: float = Field(..., description="The number, in the metric's unit (minutes, bpm, ms, kg, steps, %)")
    date: str = Field("", pattern=r"^(\d{4}-\d{2}-\d{2})?$", description="YYYY-MM-DD; empty means today")


@tool("health_log", "Record a health reading the user tells you (e.g. slept 7 hours → sleep_minutes 420, "
      "weight 72 kg → weight_kg 72). Readings from a device take precedence over these.",
      HealthLogArgs, Tier.T1, summary=lambda a: f"Log {a.metric}: {a.value:g}")
async def health_log(a: HealthLogArgs) -> dict:
    result = health.log(a.metric, a.value, a.date or None)
    _notify()
    return result


class HealthSourcesArgs(Args):
    device: str = Field("", max_length=80, description="A watch or ring brand to get exact steps for, e.g. "
                        "'Galaxy Watch 4', 'Noise', 'Garmin'. Empty lists every route.")


@tool("health_sources", "Which wearables are connected, and step-by-step how to connect any of them: Samsung Galaxy "
      "Watch, Pixel Watch / Fitbit, Apple Watch, Oura, Whoop, Withings, Ultrahuman, Polar, Garmin, Amazfit / Mi Band, "
      "Noise, boAt, Fire-Boltt and other Health Connect watches, Strava, Google Fit. Name a device for its exact steps.",
      HealthSourcesArgs, Tier.T0, summary=lambda a: f"How to connect {a.device}" if a.device else "Health sources")
async def health_sources(a: HealthSourcesArgs) -> dict:
    if a.device.strip():
        steps = await asyncio.to_thread(health.sources_help, a.device)
        return {"device": a.device.strip(), "steps": steps, "phone_push": health.push_help()}
    data = await asyncio.to_thread(health.summary, 1)
    return {"sources": data["sources"], "how_to_connect": WATCH_GUIDES, "phone_push": health.push_help(),
            "note": "Connectors marked verified=false were written from the vendor's public documentation but could "
                    "not be fully checked; say so if one fails."}


class HealthTrendArgs(Args):
    metric: Metric = Field(..., description="Which reading to follow")
    days: int = Field(14, ge=2, le=90)


@tool("health_trend", "One health metric over the last days: each day's value, the lowest, highest and average, "
      "and whether it is rising, falling or steady.",
      HealthTrendArgs, Tier.T0, taints=True, summary=lambda a: f"{a.metric} over {a.days} days")
async def health_trend(a: HealthTrendArgs) -> dict:
    return await asyncio.to_thread(health.trend, a.metric, a.days)
