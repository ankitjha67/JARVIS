"""Live traffic and commute times, from whichever map providers the user has added keys for.

The work is done in `jarvis.maps`; these tools hand the model a trimmed report (the HUD's traffic panel gets
the full one, with road geometry, through the core). Incident text is written by the provider, so results
that carry it are treated as outside content.
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from .. import maps
from ..policy import Tier
from .registry import Args, tool


def for_model(report: dict[str, Any], limit: int = 12) -> dict[str, Any]:
    """Everything needed to answer, without geometry or dozens of minor incidents."""
    items = [{k: i[k] for k in ("kind", "road", "from", "to", "description", "delay_min", "length_km", "severity")}
             for i in report["items"][:limit]]
    return {k: report[k] for k in ("configured", "place", "summary", "congestion_pct", "incidents", "closures", "jams",
                                   "slowest", "roads", "providers_used", "fetched_at", "error")} | {
        "items": items, "more_items": max(0, len(report["items"]) - len(items))}


def _publish(report: dict[str, Any]) -> None:
    """Show the full report in the HUD's traffic panel as well as answering."""
    try:
        from . import context

        hub = getattr(context, "_hub", None)
        if hub is not None and hasattr(hub, "publish_traffic"):
            hub.publish_traffic(report)
    except Exception:  # noqa: BLE001 - the panel is a convenience; the answer must not depend on it
        pass


class TrafficNowArgs(Args):
    place: str = Field("", max_length=200, description="City or area, e.g. 'Gurugram'. Leave empty for where the user is.")
    radius_km: float = Field(15, ge=2, le=50, description="How far around the centre to look")
    refresh: bool = Field(False, description="Ask the providers again instead of using the reading from the last 5 minutes")


@tool("traffic_now",
      "Live road traffic around a place: how much slower than free flow the main roads are, incidents, closures "
      "and jams with their delays, and the slowest roads. Uses the user's location when no place is given. Needs "
      "a map provider key (see map_providers).",
      TrafficNowArgs, Tier.T0, taints=True, summary=lambda a: f"Traffic around {a.place or 'current location'}")
async def traffic_now(a: TrafficNowArgs) -> dict:
    if a.place:
        spot = await maps.geocode(a.place)
        report = await maps.fetch_traffic(spot["lat"], spot["lon"], a.radius_km, a.refresh, place=spot["name"])
    else:
        report = await maps.fetch_traffic(radius_km=a.radius_km, fresh=a.refresh)
    _publish(report)
    return for_model(report)


class CommuteArgs(Args):
    origin: str = Field(..., min_length=2, max_length=200, description="Where the drive starts (address or place name)")
    destination: str = Field(..., min_length=2, max_length=200, description="Where it ends")


@tool("traffic_commute",
      "Driving time between two places right now, compared with the usual time, using live traffic.",
      CommuteArgs, Tier.T0, summary=lambda a: f"Drive time: {a.origin[:30]} → {a.destination[:30]}")
async def traffic_commute(a: CommuteArgs) -> dict:
    return await maps.commute(a.origin, a.destination)


class MapProvidersArgs(Args):
    pass


@tool("map_providers",
      "Which map and traffic providers are set up (Mappls/MapmyIndia and Ola Maps for India; TomTom, HERE, Azure "
      "Maps, Mapbox, Google Maps, MapQuest and Esri ArcGIS worldwide), which suit the user's country best, what "
      "each can do, and where to get each key. Keys are added in Settings → Keys under the name shown.",
      MapProvidersArgs, Tier.T0, summary=lambda a: "Map providers")
async def map_providers(a: MapProvidersArgs) -> dict:
    rows = maps.status()
    ready = [r["label"] for r in rows if r["configured"] and r["key_name"]]
    return {"providers": rows, "ready": ready,
            "recommended": [r["label"] for r in rows if r.get("recommended") and r["key_name"]],
            "not_supported": maps.not_supported(),
            "note": "Add a key in Settings → Keys using the key_name shown." if not ready else
            "For each capability the first ready provider in this order is used; the next takes over if it fails."}
