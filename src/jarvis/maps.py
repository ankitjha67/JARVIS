"""Live map and traffic from the major providers, behind one interface.

Each provider is a small class that knows its own endpoints and turns its answers into the same shapes:
incidents, road speed readings, routes, raster map tiles and geocoding. The user adds whichever keys they
have (Settings → Keys); for every capability the first configured provider is asked, and the next one takes
over when it fails. OpenStreetMap supplies the base map when no keyed provider can.

Keys are read from the key store at call time, sent only on the outbound request, never logged (request
logs have their credentials masked) and never included in a result.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import struct
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from . import secrets
from .config import DATA_DIR
from .errors import ToolError

log = logging.getLogger(__name__)

TILE_DIR = DATA_DIR / "map_tiles"
TILE_MAX_BYTES = 1_000_000
TILE_CACHE_CAP = 150 * 1024 * 1024
TILE_TTL = {"base": 7 * 86400, "traffic": 180}
TRAFFIC_CACHE_S = 300
MAX_RADIUS_KM = 50.0  # providers cap a traffic query at 10 000 km²
MAX_ITEMS = 80
MAX_ROADS = 12
MAX_GEOMETRY = 60
MAX_FLOW_POINTS = 8
DEFAULT_ORDER = ("tomtom", "here", "azure", "mapbox", "google", "mapquest", "arcgis", "mappls", "olamaps")
# Where a country has map providers of its own they are asked first, then the worldwide ones in the order that
# suits that country (who has the best traffic data there), then everything else in the default order.
REGION_ORDER: dict[str, tuple[str, ...]] = {
    "IN": ("mappls", "olamaps", "tomtom", "here", "google", "azure", "mapbox", "arcgis", "mapquest"),
    "LK": ("mappls",), "NP": ("mappls",), "BT": ("mappls",), "BD": ("mappls",), "MM": ("mappls",),
    "US": ("tomtom", "here", "mapquest", "azure", "mapbox", "google", "arcgis"),
    "CA": ("tomtom", "here", "mapquest", "azure", "mapbox", "google", "arcgis"),
}
RECOMMEND = 3  # how many providers are marked as the ones to set up first
# Services people ask for that cannot be offered, and why (shown by the map_providers tool).
NOT_SUPPORTED: tuple[dict[str, str], ...] = (
    {"name": "Waze", "why": "Waze shares its data only with partner organisations (road authorities, broadcasters); "
                            "there is no key an individual can get."},
    {"name": "Bing Maps", "why": "Bing Maps for developers has been retired in favour of Azure Maps; a Bing Maps key "
                                 "does not work with Azure Maps. Create an Azure Maps key instead."},
    {"name": "Yandex Maps", "why": "Its router and traffic services are sold under a commercial contract and its "
                                   "tiles may not be fetched outside its own map widget."},
    {"name": "Baidu Maps and AMap (Gaode)", "why": "Keys need a mainland-China identity check and the services use "
                                                    "their own shifted coordinate systems, which this map cannot draw correctly."},
    {"name": "Apple Maps", "why": "MapKit needs an Apple developer account and signed tokens, and offers no traffic data feed."},
)
KINDS = ("accident", "closure", "jam", "roadworks", "hazard", "weather", "other")
OSM_AGENT = "jarvis-desktop-hud/1.4 (single-user desktop assistant; tiles cached 7 days)"

_SECRET_PARAM = re.compile(r"(?i)\b(key|apikey|api_key|access_token|subscription-key|session|token|client_secret|"
                           r"client_id)=[^&\s\"']+")


class _MaskCredentials(logging.Filter):
    """The HTTP library logs every request line; credentials in a query string must not reach a log."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            text = record.getMessage()
        except Exception:  # noqa: BLE001 - a malformed record is left for the handler to report
            return True
        masked = _SECRET_PARAM.sub(lambda m: f"{m.group(1)}=***", text)
        if masked != text:
            record.msg, record.args = masked, ()
        return True


for _name in ("httpx", "httpx2", "httpcore"):
    logging.getLogger(_name).addFilter(_MaskCredentials())

_TRANSPORT: httpx.AsyncBaseTransport | None = None  # tests put a mock transport here
_clients: dict[int, httpx.AsyncClient] = {}


def _client() -> httpx.AsyncClient:
    loop_id = id(asyncio.get_running_loop())
    client = _clients.get(loop_id)
    if client is None or client.is_closed:
        _clients.clear()
        client = httpx.AsyncClient(timeout=12, transport=_TRANSPORT, follow_redirects=False,
                                   headers={"User-Agent": OSM_AGENT})
        _clients[loop_id] = client
    return client


def reset_clients() -> None:
    _clients.clear()


async def _request(provider: str, method: str, url: str, **kwargs: Any) -> httpx.Response:
    """One outbound call. Failures are reported by provider and status only, never with the address."""
    try:
        response = await _client().request(method, url, **kwargs)
    except httpx.HTTPError as exc:
        raise ToolError(f"{provider} could not be reached ({type(exc).__name__}).") from None
    if response.status_code in (401, 403):
        raise ToolError(f"{provider} rejected the key (HTTP {response.status_code}). Check it in Settings → Keys.")
    if response.status_code == 429:
        raise ToolError(f"{provider} says the request limit for this key has been reached.")
    if response.status_code >= 400:
        raise ToolError(f"{provider} answered with an error (HTTP {response.status_code}).")
    return response


async def _json(provider: str, method: str, url: str, **kwargs: Any) -> Any:
    response = await _request(provider, method, url, **kwargs)
    try:
        return response.json()
    except ValueError:
        raise ToolError(f"{provider} sent an answer that could not be read.") from None


# -- geometry ---------------------------------------------------------------------------------------

def bbox_around(lat: float, lon: float, radius_km: float) -> list[float]:
    """[west, south, east, north] of the square that holds a circle of this radius."""
    radius_km = max(1.0, min(float(radius_km), MAX_RADIUS_KM))
    dlat = radius_km / 110.574
    dlon = radius_km / (111.320 * max(0.05, math.cos(math.radians(lat))))
    return [round(max(-180.0, lon - dlon), 5), round(max(-85.0, lat - dlat), 5),
            round(min(180.0, lon + dlon), 5), round(min(85.0, lat + dlat), 5)]


def ring_points(lat: float, lon: float, radius_km: float, count: int = 4) -> list[tuple[float, float, str]]:
    """Points part-way out from the centre, one per compass direction, each with its label."""
    names = ("north", "east", "south", "west", "north-east", "south-east", "south-west", "north-west")
    bearings = (0, 90, 180, 270, 45, 135, 225, 315)
    out = []
    for i in range(min(count, 8)):
        b = math.radians(bearings[i])
        dist = radius_km * 0.5
        out.append((round(lat + (dist * math.cos(b)) / 110.574, 5),
                    round(lon + (dist * math.sin(b)) / (111.320 * max(0.05, math.cos(math.radians(lat)))), 5),
                    names[i]))
    return out


def simplify(points: list[list[float]], limit: int = MAX_GEOMETRY) -> list[list[float]]:
    """At most `limit` [lon, lat] pairs, keeping both ends."""
    clean = [[round(float(p[0]), 5), round(float(p[1]), 5)] for p in points if len(p) >= 2]
    if len(clean) <= limit:
        return clean
    step = (len(clean) - 1) / (limit - 1)
    return [clean[round(i * step)] for i in range(limit)]


def tile_in_range(z: int, x: int, y: int) -> bool:
    return 0 <= z <= 19 and 0 <= x < 2 ** z and 0 <= y < 2 ** z


def image_type(data: bytes) -> str | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    return None


def _png_size(data: bytes) -> tuple[int, int] | None:
    if image_type(data) == "image/png" and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    return None


def _severity(level: int) -> str:
    """0-1 → info, 2 → caution, 3+ → warning (each provider maps its own scale onto 0-4 first)."""
    return "warning" if level >= 3 else "caution" if level == 2 else "info"


def _item(provider: str, ident: Any, kind: str, *, road: str = "", start: str = "", end: str = "",
          description: str = "", delay_s: float | None = None, length_m: float | None = None, level: int = 1,
          geometry: list[list[float]] | None = None, lat: float | None = None, lon: float | None = None) -> dict[str, Any]:
    geometry = simplify(geometry or [])
    if (lat is None or lon is None) and geometry:
        lon, lat = geometry[0]
    if kind == "closure":
        level = max(level, 3)
    return {
        "id": f"{provider}:{ident}", "kind": kind if kind in KINDS else "other", "road": str(road or "")[:120],
        "from": str(start or "")[:160], "to": str(end or "")[:160], "description": " ".join(str(description or "").split())[:300],
        "delay_min": round(delay_s / 60, 1) if delay_s else 0.0, "length_km": round(length_m / 1000, 2) if length_m else 0.0,
        "severity": _severity(level), "lat": lat, "lon": lon, "geometry": geometry,
    }


def _reading(name: str, speed: float | None, free: float | None, closed: bool = False,
             lat: float | None = None, lon: float | None = None) -> dict[str, Any] | None:
    if speed is None or not free or free <= 0:
        return None
    speed = 0.0 if closed else max(0.0, float(speed))
    return {"name": str(name or "")[:80], "speed_kmh": round(speed, 1), "free_flow_kmh": round(float(free), 1),
            "delay_pct": round(max(0.0, 1 - speed / float(free)) * 100, 1), "closed": bool(closed), "lat": lat, "lon": lon}


def _line(geometry: dict[str, Any] | None) -> list[list[float]]:
    """[lon, lat] pairs from a GeoJSON Point, LineString or MultiLineString."""
    if not geometry:
        return []
    coords = geometry.get("coordinates") or []
    kind = geometry.get("type")
    if kind == "Point":
        return [coords] if len(coords) >= 2 else []
    if kind == "MultiLineString":
        return [p for part in coords for p in part]
    return list(coords)


# -- providers --------------------------------------------------------------------------------------

class Provider:
    id = ""
    label = ""
    key_name = ""
    key_help = ""
    doc = ""
    capabilities: tuple[str, ...] = ()
    # Capabilities whose endpoint and answer shape were checked against the provider's documentation when
    # this was written. The rest follow the documented API from memory and have not been run with a key.
    checked: tuple[str, ...] = ()
    note = ""
    # ISO country codes this provider is native to, or "global". Used to put a country's own providers first.
    regions: frozenset[str] = frozenset({"global"})
    # Further key-store names this provider can use (optional unless `configured` says otherwise).
    extra_keys: tuple[str, ...] = ()

    def key(self) -> str:
        return secrets.get_key(self.key_name) or ""

    def configured(self) -> bool:
        return bool(self.key())

    @property
    def verified(self) -> bool:
        return set(self.capabilities) <= set(self.checked)

    def has(self, capability: str) -> bool:
        return capability in self.capabilities

    async def incidents(self, bbox: list[float]) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def flow(self, bbox: list[float], points: list[tuple[float, float, str]]) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def route(self, origin: tuple[float, float], destination: tuple[float, float]) -> dict[str, Any]:
        raise NotImplementedError

    async def tile(self, z: int, x: int, y: int, layer: str) -> bytes:
        raise NotImplementedError

    async def geocode(self, query: str) -> dict[str, Any]:
        raise NotImplementedError

    async def reverse(self, lat: float, lon: float) -> str:
        """The name of the road at a point ("" when the provider knows none)."""
        raise NotImplementedError


def _route(provider: str, duration_s: float, typical_s: float | None, distance_m: float) -> dict[str, Any]:
    typical = float(typical_s) if typical_s else float(duration_s)
    return {"provider": provider, "duration_min": round(duration_s / 60, 1), "typical_min": round(typical / 60, 1),
            "delay_min": round(max(0.0, duration_s - typical) / 60, 1), "distance_km": round(distance_m / 1000, 1)}


_TOMTOM_KIND = {1: "accident", 2: "weather", 3: "hazard", 4: "weather", 5: "weather", 6: "jam", 7: "roadworks",
                8: "closure", 9: "roadworks", 10: "weather", 11: "weather", 14: "hazard"}
_TOMTOM_FIELDS = ("{incidents{type,geometry{type,coordinates},properties{id,iconCategory,magnitudeOfDelay,"
                  "events{description,code,iconCategory},startTime,endTime,from,to,length,delay,roadNumbers}}}")


def _flow_segment(provider: str, data: dict[str, Any], label: str, lat: float, lon: float) -> dict[str, Any] | None:
    """The shared answer shape of TomTom Flow Segment Data and Azure Maps Traffic Flow Segment."""
    seg = data.get("flowSegmentData") or {}
    return _reading(f"Main road, {label} side", seg.get("currentSpeed"), seg.get("freeFlowSpeed"),
                    bool(seg.get("roadClosure")), lat, lon)


class TomTom(Provider):
    """TomTom. Docs: developer.tomtom.com/traffic-api/documentation/traffic-incidents/incident-details (v5),
    traffic-flow/flow-segment-data (v4), traffic-flow/raster-flow-tiles, map-display-api raster tiles,
    routing-api calculate-route, search-api geocode and reverse-geocode."""

    id, label, key_name = "tomtom", "TomTom", "tomtom_key"
    key_help = "developer.tomtom.com → sign up → My Dashboard → Keys (free tier, no card)"
    capabilities = ("incidents", "flow", "route", "tile_base", "tile_traffic", "geocode", "reverse")
    checked = ("incidents",)
    base = "https://api.tomtom.com"

    @staticmethod
    def parse_incidents(data: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for feature in data.get("incidents") or []:
            p = feature.get("properties") or {}
            category = int(p.get("iconCategory") or 0)
            magnitude = int(p.get("magnitudeOfDelay") or 0)  # 1 minor, 2 moderate, 3 major, 4 undefined (closures)
            events = "; ".join(str(e.get("description", "")) for e in p.get("events") or [] if e.get("description"))
            out.append(_item("tomtom", p.get("id") or len(out), _TOMTOM_KIND.get(category, "other"),
                             road=", ".join(p.get("roadNumbers") or []), start=p.get("from", ""), end=p.get("to", ""),
                             description=events, delay_s=p.get("delay"), length_m=p.get("length"),
                             level=3 if magnitude == 4 and category == 8 else min(magnitude, 3),
                             geometry=_line(feature.get("geometry"))))
        return out

    async def incidents(self, bbox: list[float]) -> list[dict[str, Any]]:
        data = await _json(self.label, "GET", f"{self.base}/traffic/services/5/incidentDetails", params={
            "key": self.key(), "bbox": ",".join(map(str, bbox)), "fields": _TOMTOM_FIELDS, "language": "en-GB",
            "timeValidityFilter": "present"})
        return self.parse_incidents(data)

    async def flow(self, bbox: list[float], points: list[tuple[float, float, str]]) -> list[dict[str, Any]]:
        async def one(lat: float, lon: float, label: str) -> dict[str, Any] | None:
            data = await _json(self.label, "GET", f"{self.base}/traffic/services/4/flowSegmentData/absolute/10/json",
                               params={"key": self.key(), "point": f"{lat},{lon}", "unit": "KMPH"})
            return _flow_segment(self.id, data, label, lat, lon)

        results = await asyncio.gather(*(one(*p) for p in points[:MAX_FLOW_POINTS]), return_exceptions=True)
        readings = [r for r in results if isinstance(r, dict)]
        if not readings and results:
            first = next((r for r in results if isinstance(r, BaseException)), None)
            if first:
                raise first
        return readings

    async def route(self, origin: tuple[float, float], destination: tuple[float, float]) -> dict[str, Any]:
        path = f"{origin[0]},{origin[1]}:{destination[0]},{destination[1]}"
        data = await _json(self.label, "GET", f"{self.base}/routing/1/calculateRoute/{path}/json", params={
            "key": self.key(), "traffic": "true", "computeTravelTimeFor": "all"})
        s = ((data.get("routes") or [{}])[0]).get("summary") or {}
        if not s:
            raise ToolError("TomTom found no route between those places.")
        return _route(self.id, s.get("travelTimeInSeconds", 0),
                      s.get("historicTrafficTravelTimeInSeconds") or s.get("noTrafficTravelTimeInSeconds"),
                      s.get("lengthInMeters", 0))

    async def tile(self, z: int, x: int, y: int, layer: str) -> bytes:
        url = (f"{self.base}/traffic/map/4/tile/flow/relative0-dark/{z}/{x}/{y}.png" if layer == "traffic"
               else f"{self.base}/map/1/tile/basic/night/{z}/{x}/{y}.png")
        return (await _request(self.label, "GET", url, params={"key": self.key(), "tileSize": 256})).content

    async def geocode(self, query: str) -> dict[str, Any]:
        data = await _json(self.label, "GET", f"{self.base}/search/2/geocode/{quote(query, safe='')}.json",
                           params={"key": self.key(), "limit": 1})
        hit = (data.get("results") or [None])[0]
        if not hit:
            raise ToolError(f"TomTom could not find “{query}”.")
        return {"name": (hit.get("address") or {}).get("freeformAddress", query),
                "lat": hit["position"]["lat"], "lon": hit["position"]["lon"],
                "country": str((hit.get("address") or {}).get("countryCode") or "").upper()[:2]}

    async def reverse(self, lat: float, lon: float) -> str:
        data = await _json(self.label, "GET", f"{self.base}/search/2/reverseGeocode/{lat},{lon}.json",
                           params={"key": self.key(), "radius": 150})
        address = ((data.get("addresses") or [{}])[0]).get("address") or {}
        numbers = address.get("routeNumbers") or []
        return road_label(address.get("streetName") or address.get("street") or "", numbers[0] if numbers else "")


_HERE_KIND = {"accident": "accident", "construction": "roadworks", "congestion": "jam", "roadclosure": "closure",
              "roadhazard": "hazard", "disabledvehicle": "hazard", "weather": "weather", "lanerestriction": "roadworks",
              "plannedevent": "other", "masstransit": "other", "other": "other"}
_HERE_LEVEL = {"low": 1, "minor": 1, "major": 2, "critical": 3}


def _here_shape(location: dict[str, Any]) -> list[list[float]]:
    return [[p["lng"], p["lat"]] for link in (location.get("shape") or {}).get("links") or []
            for p in link.get("points") or [] if "lat" in p and "lng" in p]


class Here(Provider):
    """HERE. Docs: docs.here.com/traffic-api (Traffic API v7: /v7/incidents and /v7/flow with
    in=bbox:… and locationReferencing=shape), Raster Tile API v3, Routing API v8, Geocoding & Search v1."""

    id, label, key_name = "here", "HERE", "here_key"
    key_help = "platform.here.com → Access Manager → Apps → Register new app → Create API key (free plan)"
    capabilities = ("incidents", "flow", "route", "tile_base", "tile_traffic", "geocode")
    checked = ("flow",)
    traffic = "https://data.traffic.hereapi.com/v7"

    @staticmethod
    def parse_incidents(data: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for row in data.get("results") or []:
            d, loc = row.get("incidentDetails") or {}, row.get("location") or {}
            kind = "closure" if d.get("roadClosed") else _HERE_KIND.get(str(d.get("type", "")).lower(), "other")
            text = (d.get("description") or {}).get("value") or (d.get("summary") or {}).get("value") or ""
            out.append(_item("here", d.get("id") or len(out), kind, road=(loc.get("description") or ""),
                             description=text, length_m=loc.get("length"),
                             level=_HERE_LEVEL.get(str(d.get("criticality", "")).lower(), 1), geometry=_here_shape(loc)))
        return out

    @staticmethod
    def parse_flow(data: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for row in data.get("results") or []:
            loc, cur = row.get("location") or {}, row.get("currentFlow") or {}
            shape = _here_shape(loc)
            speed = cur.get("speedUncapped", cur.get("speed"))
            reading = _reading(loc.get("description") or "Unnamed road",
                               speed * 3.6 if speed is not None else None,  # metres per second → km/h
                               (cur.get("freeFlow") or 0) * 3.6, cur.get("traversability") == "closed",
                               shape[0][1] if shape else None, shape[0][0] if shape else None)
            if reading:
                reading["length_m"] = loc.get("length") or 0
                out.append(reading)
        return out

    def _where(self, bbox: list[float]) -> dict[str, str]:
        return {"in": "bbox:" + ",".join(map(str, bbox)), "locationReferencing": "shape", "apiKey": self.key()}

    async def incidents(self, bbox: list[float]) -> list[dict[str, Any]]:
        return self.parse_incidents(await _json(self.label, "GET", f"{self.traffic}/incidents", params=self._where(bbox)))

    async def flow(self, bbox: list[float], points: list[tuple[float, float, str]]) -> list[dict[str, Any]]:
        return self.parse_flow(await _json(self.label, "GET", f"{self.traffic}/flow", params=self._where(bbox)))

    async def route(self, origin: tuple[float, float], destination: tuple[float, float]) -> dict[str, Any]:
        data = await _json(self.label, "GET", "https://router.hereapi.com/v8/routes", params={
            "transportMode": "car", "origin": f"{origin[0]},{origin[1]}", "destination": f"{destination[0]},{destination[1]}",
            "return": "summary", "apiKey": self.key()})
        sections = ((data.get("routes") or [{}])[0]).get("sections") or []
        if not sections:
            raise ToolError("HERE found no route between those places.")
        summaries = [s.get("summary") or {} for s in sections]
        return _route(self.id, sum(s.get("duration", 0) for s in summaries),
                      sum(s.get("baseDuration", s.get("duration", 0)) for s in summaries),
                      sum(s.get("length", 0) for s in summaries))

    async def tile(self, z: int, x: int, y: int, layer: str) -> bytes:
        url = (f"https://traffic.maps.hereapi.com/v3/flow/mc/{z}/{x}/{y}/png8" if layer == "traffic"
               else f"https://maps.hereapi.com/v3/base/mc/{z}/{x}/{y}/png8")
        params = {"apiKey": self.key(), "size": 256}
        if layer != "traffic":
            params["style"] = "explore.night"
        return (await _request(self.label, "GET", url, params=params)).content

    async def geocode(self, query: str) -> dict[str, Any]:
        data = await _json(self.label, "GET", "https://geocode.search.hereapi.com/v1/geocode",
                           params={"q": query, "limit": 1, "apiKey": self.key()})
        hit = (data.get("items") or [None])[0]
        if not hit:
            raise ToolError(f"HERE could not find “{query}”.")
        return {"name": hit.get("title", query), "lat": hit["position"]["lat"], "lon": hit["position"]["lng"]}


_AZURE_KIND = {"accident": "accident", "congestion": "jam", "construction": "roadworks", "roadhazard": "hazard",
               "disabledvehicle": "hazard", "weather": "weather", "plannedevent": "other", "masstransit": "other",
               "miscellaneous": "other", "othernews": "other", "alert": "hazard"}


class Azure(Provider):
    """Azure Maps. Docs: learn.microsoft.com/rest/api/maps/traffic/get-traffic-incident (2025-01-01),
    traffic/get-traffic-flow-segment (1.0), render/get-map-tile (tilesets microsoft.base.darkgrey and
    microsoft.traffic.relative.dark), route/get-route-directions (1.0), search/get-search-address (1.0).
    The key travels in the subscription-key header, not in the address."""

    id, label, key_name = "azure", "Azure Maps", "azure_maps_key"
    key_help = ("portal.azure.com → create an Azure Maps account → Authentication → Primary Key "
                "(a Bing Maps key does not work here)")
    capabilities = ("incidents", "flow", "route", "tile_base", "tile_traffic", "geocode")
    checked = ("incidents", "flow")
    base = "https://atlas.microsoft.com"

    def _headers(self) -> dict[str, str]:
        return {"subscription-key": self.key()}

    @staticmethod
    def parse_incidents(data: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for feature in data.get("features") or []:
            p = feature.get("properties") or {}
            closed = bool(p.get("isRoadClosed"))
            kind = "closure" if closed else _AZURE_KIND.get(str(p.get("incidentType", "")).lower(), "other")
            line = _line(feature.get("geometry"))
            end = _line((p.get("endPoint") or {}) if isinstance(p.get("endPoint"), dict) else None)
            out.append(_item("azure", feature.get("id") or len(out), kind, road=p.get("title", ""),
                             description=p.get("description", ""), delay_s=p.get("delay"),
                             level=min(3, int(p.get("severity") or 1)), geometry=line + end))
        return out

    async def incidents(self, bbox: list[float]) -> list[dict[str, Any]]:
        data = await _json(self.label, "GET", f"{self.base}/traffic/incident", headers=self._headers(),
                           params={"api-version": "2025-01-01", "bbox": ",".join(map(str, bbox))})
        return self.parse_incidents(data)

    async def flow(self, bbox: list[float], points: list[tuple[float, float, str]]) -> list[dict[str, Any]]:
        async def one(lat: float, lon: float, label: str) -> dict[str, Any] | None:
            data = await _json(self.label, "GET", f"{self.base}/traffic/flow/segment/json", headers=self._headers(),
                               params={"api-version": "1.0", "style": "absolute", "zoom": 10, "query": f"{lat},{lon}",
                                       "unit": "KMPH"})
            return _flow_segment(self.id, data, label, lat, lon)

        results = await asyncio.gather(*(one(*p) for p in points[:MAX_FLOW_POINTS]), return_exceptions=True)
        readings = [r for r in results if isinstance(r, dict)]
        if not readings and results:
            first = next((r for r in results if isinstance(r, BaseException)), None)
            if first:
                raise first
        return readings

    async def route(self, origin: tuple[float, float], destination: tuple[float, float]) -> dict[str, Any]:
        data = await _json(self.label, "GET", f"{self.base}/route/directions/json", headers=self._headers(), params={
            "api-version": "1.0", "query": f"{origin[0]},{origin[1]}:{destination[0]},{destination[1]}",
            "traffic": "true", "computeTravelTimeFor": "all"})
        s = ((data.get("routes") or [{}])[0]).get("summary") or {}
        if not s:
            raise ToolError("Azure Maps found no route between those places.")
        return _route(self.id, s.get("travelTimeInSeconds", 0),
                      s.get("historicTrafficTravelTimeInSeconds") or s.get("noTrafficTravelTimeInSeconds"),
                      s.get("lengthInMeters", 0))

    async def tile(self, z: int, x: int, y: int, layer: str) -> bytes:
        tileset = "microsoft.traffic.relative.dark" if layer == "traffic" else "microsoft.base.darkgrey"
        return (await _request(self.label, "GET", f"{self.base}/map/tile", headers=self._headers(), params={
            "api-version": "2024-04-01", "tilesetId": tileset, "zoom": z, "x": x, "y": y, "tileSize": 256})).content

    async def geocode(self, query: str) -> dict[str, Any]:
        data = await _json(self.label, "GET", f"{self.base}/search/address/json", headers=self._headers(),
                           params={"api-version": "1.0", "query": query, "limit": 1})
        hit = (data.get("results") or [None])[0]
        if not hit:
            raise ToolError(f"Azure Maps could not find “{query}”.")
        return {"name": (hit.get("address") or {}).get("freeformAddress", query),
                "lat": hit["position"]["lat"], "lon": hit["position"]["lon"]}


class Mapbox(Provider):
    """Mapbox. Docs: docs.mapbox.com/api/navigation/directions (profile mapbox/driving-traffic),
    docs.mapbox.com/api/maps/static-tiles (styles dark-v11 and traffic-night-v2), api/search/geocoding.
    Mapbox publishes no incident feed, and its live-traffic tileset is vector only; the traffic layer here
    is the traffic-night style drawn as a whole map, so it replaces the base map instead of sitting on it."""

    id, label, key_name = "mapbox", "Mapbox", "mapbox_token"
    key_help = "account.mapbox.com → Access tokens → default public token (free tier)"
    capabilities = ("route", "tile_base", "tile_traffic", "geocode")
    checked = ()
    note = "No incident list; congestion is estimated from routes."
    base = "https://api.mapbox.com"

    async def route(self, origin: tuple[float, float], destination: tuple[float, float]) -> dict[str, Any]:
        path = f"{origin[1]},{origin[0]};{destination[1]},{destination[0]}"
        data = await _json(self.label, "GET", f"{self.base}/directions/v5/mapbox/driving-traffic/{path}",
                           params={"access_token": self.key(), "overview": "false"})
        r = (data.get("routes") or [None])[0]
        if not r:
            raise ToolError("Mapbox found no route between those places.")
        return _route(self.id, r.get("duration", 0), r.get("duration_typical"), r.get("distance", 0))

    async def tile(self, z: int, x: int, y: int, layer: str) -> bytes:
        style = "traffic-night-v2" if layer == "traffic" else "dark-v11"
        return (await _request(self.label, "GET", f"{self.base}/styles/v1/mapbox/{style}/tiles/256/{z}/{x}/{y}",
                               params={"access_token": self.key()})).content

    async def geocode(self, query: str) -> dict[str, Any]:
        data = await _json(self.label, "GET", f"{self.base}/geocoding/v5/mapbox.places/{quote(query, safe='')}.json",
                           params={"access_token": self.key(), "limit": 1})
        hit = (data.get("features") or [None])[0]
        if not hit:
            raise ToolError(f"Mapbox could not find “{query}”.")
        return {"name": hit.get("place_name", query), "lat": hit["center"][1], "lon": hit["center"][0]}


class Google(Provider):
    """Google Maps Platform. Docs: developers.google.com/maps/documentation/routes (computeRoutes with
    routingPreference TRAFFIC_AWARE), developers.google.com/maps/documentation/tile (createSession, then
    2dtiles; layerTraffic as an overlay), developers.google.com/maps/documentation/geocoding.
    Google offers no public feed of traffic incidents, so none is reported from this provider."""

    id, label, key_name = "google", "Google Maps", "google_maps_key"
    key_help = "console.cloud.google.com → APIs & Services → enable Routes, Map Tiles and Geocoding → Credentials → API key"
    capabilities = ("route", "tile_base", "tile_traffic", "geocode")
    checked = ()
    note = "Google has no public incident feed; congestion is estimated from routes."

    def __init__(self) -> None:
        self._sessions: dict[str, tuple[str, float]] = {}

    async def route(self, origin: tuple[float, float], destination: tuple[float, float]) -> dict[str, Any]:
        def place(p: tuple[float, float]) -> dict[str, Any]:
            return {"location": {"latLng": {"latitude": p[0], "longitude": p[1]}}}

        data = await _json(self.label, "POST", "https://routes.googleapis.com/directions/v2:computeRoutes",
                           headers={"X-Goog-Api-Key": self.key(),
                                    "X-Goog-FieldMask": "routes.duration,routes.staticDuration,routes.distanceMeters"},
                           json={"origin": place(origin), "destination": place(destination), "travelMode": "DRIVE",
                                 "routingPreference": "TRAFFIC_AWARE"})
        r = (data.get("routes") or [None])[0]
        if not r:
            raise ToolError("Google Maps found no route between those places.")
        seconds = lambda v: float(str(v or "0s").rstrip("s") or 0)  # noqa: E731 - durations arrive as "1234s"
        return _route(self.id, seconds(r.get("duration")), seconds(r.get("staticDuration")), r.get("distanceMeters", 0))

    async def _session(self, layer: str) -> str:
        cached = self._sessions.get(layer)
        if cached and cached[1] - time.time() > 300:
            return cached[0]
        body: dict[str, Any] = {"mapType": "roadmap", "language": "en-US", "region": "US"}
        if layer == "traffic":
            body.update(layerTypes=["layerTraffic"], overlay=True)
        data = await _json(self.label, "POST", "https://tile.googleapis.com/v1/createSession",
                           headers={"X-Goog-Api-Key": self.key()}, json=body)
        token = str(data.get("session") or "")
        if not token:
            raise ToolError("Google Maps did not open a map session.")
        self._sessions[layer] = (token, float(data.get("expiry") or time.time() + 3600))
        return token

    async def tile(self, z: int, x: int, y: int, layer: str) -> bytes:
        session = await self._session(layer)
        return (await _request(self.label, "GET", f"https://tile.googleapis.com/v1/2dtiles/{z}/{x}/{y}",
                               headers={"X-Goog-Api-Key": self.key()}, params={"session": session})).content

    async def geocode(self, query: str) -> dict[str, Any]:
        data = await _json(self.label, "GET", "https://maps.googleapis.com/maps/api/geocode/json",
                           params={"address": query, "key": self.key()})
        hit = (data.get("results") or [None])[0]
        if not hit:
            raise ToolError(f"Google Maps could not find “{query}”.")
        loc = hit["geometry"]["location"]
        return {"name": hit.get("formatted_address", query), "lat": loc["lat"], "lon": loc["lng"]}


_MAPQUEST_KIND = {1: "roadworks", 2: "other", 3: "jam", 4: "accident"}


class MapQuest(Provider):
    """MapQuest. Docs: developer.mapquest.com/documentation/api/traffic/incidents/get.html (v2),
    directions/v2/route, geocoding/v1/address. No raster tile service is offered for third-party clients."""

    id, label, key_name = "mapquest", "MapQuest", "mapquest_key"
    key_help = "developer.mapquest.com → sign up → Manage Keys → Consumer Key"
    capabilities = ("incidents", "route", "geocode")
    checked = ("incidents",)
    base = "https://www.mapquestapi.com"

    @staticmethod
    def parse_incidents(data: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for row in data.get("incidents") or []:
            text = row.get("fullDesc") or row.get("shortDesc") or ""
            closed = "closed" in text.lower() and "lane" not in text.lower()
            delay = row.get("delayFromFreeFlow") or row.get("delayFromTypical") or 0
            out.append(_item("mapquest", row.get("id") or len(out), "closure" if closed else _MAPQUEST_KIND.get(int(row.get("type") or 0), "other"),
                             road=str(row.get("shortDesc") or "").split(":")[0].strip(), description=text,
                             delay_s=float(delay) * 60, length_m=float(row.get("distance") or 0) * 1609.34,
                             level=min(3, max(0, int(row.get("severity") or 0) - 1)),
                             lat=row.get("lat"), lon=row.get("lng"),
                             geometry=[[row["lng"], row["lat"]]] if "lat" in row and "lng" in row else []))
        return out

    async def incidents(self, bbox: list[float]) -> list[dict[str, Any]]:
        west, south, east, north = bbox
        data = await _json(self.label, "GET", f"{self.base}/traffic/v2/incidents", params={
            "key": self.key(), "boundingBox": f"{north},{west},{south},{east}",
            "filters": "incidents,construction,congestion,event"})
        return self.parse_incidents(data)

    async def route(self, origin: tuple[float, float], destination: tuple[float, float]) -> dict[str, Any]:
        data = await _json(self.label, "GET", f"{self.base}/directions/v2/route", params={
            "key": self.key(), "from": f"{origin[0]},{origin[1]}", "to": f"{destination[0]},{destination[1]}", "unit": "k"})
        r = data.get("route") or {}
        if not r.get("time"):
            raise ToolError("MapQuest found no route between those places.")
        live = r.get("realTime") if (r.get("realTime") or 0) > 0 else r["time"]
        return _route(self.id, float(live), float(r["time"]), float(r.get("distance") or 0) * 1000)

    async def geocode(self, query: str) -> dict[str, Any]:
        data = await _json(self.label, "GET", f"{self.base}/geocoding/v1/address",
                           params={"key": self.key(), "location": query, "maxResults": 1})
        hit = (((data.get("results") or [{}])[0]).get("locations") or [None])[0]
        if not hit:
            raise ToolError(f"MapQuest could not find “{query}”.")
        name = ", ".join(str(hit.get(k)) for k in ("adminArea5", "adminArea3", "adminArea1") if hit.get(k)) or query
        return {"name": name, "lat": hit["latLng"]["lat"], "lon": hit["latLng"]["lng"]}


_ARCGIS_KIND = {"accident": "accident", "congestion": "jam", "construction": "roadworks", "disabled vehicle": "hazard",
                "lane_restriction": "roadworks", "lane restriction": "roadworks", "mass transit": "other",
                "miscellaneous": "other", "other news": "other", "planned event": "other", "road hazard": "hazard",
                "road_closure": "closure", "road closure": "closure", "weather": "weather"}
_ARCGIS_LEVEL = {"critical": 3, "major": 2, "minor": 1, "low impact": 0}
_ROAD_NUMBER = re.compile(r"(?i)\b(NH|SH|NE|AH|MDR|ODR)[\s-]*(\d+[A-Z]?)\b")


def road_label(name: str, number: str = "") -> str:
    """A road's name with its highway number written the usual way ("NH 48", "SH 13"; "Aurobindo Marg (NH 148A)")."""
    name = " ".join(str(name or "").split())
    number = " ".join(str(number or "").split())
    tidy = lambda text: _ROAD_NUMBER.sub(lambda m: f"{m.group(1).upper()} {m.group(2).upper()}", text)  # noqa: E731
    name, number = tidy(name), tidy(number)
    if number and number.lower() not in name.lower():
        return f"{name} ({number})" if name else number
    return name


def mercator_bounds(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    """A tile's edges in Web Mercator metres: (west, south, east, north)."""
    half = 20037508.342789244
    size = 2 * half / 2 ** z
    return (-half + x * size, half - (y + 1) * size, -half + (x + 1) * size, half - y * size)


def tile_centre(z: int, x: int, y: int) -> tuple[float, float]:
    """(lat, lon) of the middle of a tile."""
    n = 2 ** z
    lon = (x + 0.5) / n * 360 - 180
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 0.5) / n))))
    return lat, lon


class Mappls(Provider):
    """Mappls (MapmyIndia), India's own map and traffic provider; also covers Sri Lanka, Nepal, Bhutan,
    Bangladesh and Myanmar. Docs: github.com/mappls-api/mappls-rest-apis — mappls-routing-api (base
    route.mappls.com/route/direction, resources route_adv = without traffic and route_eta = the same route
    with live-traffic delay, India only; the static key travels as the access_token query parameter),
    geocoding and reverse-geocoding APIs. Older accounts authenticate with OAuth client credentials instead
    (outpost.mappls.com/api/security/oauth/token); when a client id and secret are stored a bearer token is
    fetched, kept in memory only and used for the search calls.

    Mappls publishes no REST feed of traffic incidents and serves its map as vector tiles through its own
    SDK only, so neither is offered here: congestion is worked out from live-traffic routes, and the map is
    drawn by another provider or OpenStreetMap."""

    id, label, key_name = "mappls", "Mappls (MapmyIndia)", "mappls_key"
    key_help = ("auth.mappls.com/console → create an app → copy the static REST key (free tier). Older accounts: "
                "also store mappls_client_id and mappls_client_secret.")
    extra_keys = ("mappls_client_id", "mappls_client_secret")
    capabilities = ("route", "geocode", "reverse")
    checked = ("route",)
    regions = frozenset({"IN", "LK", "NP", "BT", "BD", "MM"})
    note = "No incident list or map tiles; congestion is estimated from live-traffic routes."
    routes = "https://route.mappls.com/route/direction"
    search = "https://search.mappls.com/search/address"
    atlas = "https://atlas.mappls.com/api/places"
    token_url = "https://outpost.mappls.com/api/security/oauth/token"

    def __init__(self) -> None:
        self._token: tuple[str, float] = ("", 0.0)  # (bearer token, when it stops being valid); never stored

    def _client_credentials(self) -> tuple[str, str]:
        return secrets.get_key("mappls_client_id") or "", secrets.get_key("mappls_client_secret") or ""

    def configured(self) -> bool:
        return bool(self.key()) or all(self._client_credentials())

    async def _bearer(self) -> str:
        """The OAuth token for accounts that use client credentials ("" when only a static key is stored)."""
        client_id, client_secret = self._client_credentials()
        if not (client_id and client_secret):
            return ""
        token, until = self._token
        if token and until - time.time() > 60:
            return token
        data = await _json(self.label, "POST", self.token_url, data={
            "grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret})
        token = str(data.get("access_token") or "")
        if not token:
            raise ToolError("Mappls did not issue an access token. Check the client id and secret in Settings → Keys.")
        self._token = (token, time.time() + float(data.get("expires_in") or 3600))
        return token

    async def _auth(self) -> tuple[dict[str, str], dict[str, str]]:
        """(query parameters, headers) that authenticate a call: the static key, else the bearer token."""
        if self.key():
            return {"access_token": self.key()}, {}
        return {}, {"Authorization": f"Bearer {await self._bearer()}"}

    @staticmethod
    def parse_route(data: dict[str, Any]) -> tuple[float, float]:
        """(seconds, metres) of the first route; the answer follows the OSRM shape."""
        route = (data.get("routes") or [None])[0]
        if not route or route.get("duration") is None:
            raise ToolError("Mappls found no route between those places.")
        return float(route["duration"]), float(route.get("distance") or 0)

    async def _directions(self, resource: str, origin: tuple[float, float], destination: tuple[float, float]) -> tuple[float, float]:
        params, headers = await self._auth()
        path = f"{origin[1]},{origin[0]};{destination[1]},{destination[0]}"  # longitude first
        data = await _json(self.label, "GET", f"{self.routes}/{resource}/driving/{path}", headers=headers,
                           params={**params, "region": "ind", "overview": "false", "steps": "false"})
        return self.parse_route(data)

    async def route(self, origin: tuple[float, float], destination: tuple[float, float]) -> dict[str, Any]:
        usual, distance = await self._directions("route_adv", origin, destination)
        try:  # the same route with live-traffic delay applied (India only)
            live, _ = await self._directions("route_eta", origin, destination)
        except ToolError:
            live = usual
        return _route(self.id, live, usual, distance)

    @staticmethod
    def parse_geocode(data: dict[str, Any], query: str) -> dict[str, Any]:
        rows = data.get("copResults") or data.get("results") or []
        hit = rows if isinstance(rows, dict) else (rows[0] if rows else None)
        if not hit:
            raise ToolError(f"Mappls could not find “{query}”.")
        lat, lon = hit.get("latitude", hit.get("lat")), hit.get("longitude", hit.get("lng"))
        if lat is None or lon is None:
            raise ToolError(f"Mappls found “{query}” but returned no position for it.")
        return {"name": hit.get("formattedAddress") or hit.get("formatted_address") or query,
                "lat": float(lat), "lon": float(lon), "country": "IN"}

    async def geocode(self, query: str) -> dict[str, Any]:
        params, headers = await self._auth()
        url = f"{self.search}/geocode" if params else f"{self.atlas}/geocode"
        data = await _json(self.label, "GET", url, headers=headers, params={**params, "address": query, "itemCount": 1})
        return self.parse_geocode(data, query)

    @staticmethod
    def parse_reverse(data: dict[str, Any]) -> str:
        hit = (data.get("results") or [{}])[0]
        return road_label(hit.get("street") or "", "") or road_label(hit.get("subLocality") or "", "")

    async def reverse(self, lat: float, lon: float) -> str:
        params, headers = await self._auth()
        url = f"{self.search}/rev-geocode" if params else f"{self.atlas}/rev_geocode"
        return self.parse_reverse(await _json(self.label, "GET", url, headers=headers, params={**params, "lat": lat, "lng": lon}))


class OlaMaps(Provider):
    """Ola Maps (Krutrim), India. Docs: maps.olakrutrim.com → API reference: Routing (POST
    api.olamaps.io/routing/v1/directions with origin and destination as "lat,lng"), Places
    (places/v1/geocode), Map tiles (tiles/v1/styles/{style}/static/{lon},{lat},{zoom}/{w}x{h}.png). The key
    travels as the api_key query parameter. The documentation could not be opened when this was written, so
    every call here follows the published API from memory and is marked as not yet confirmed."""

    id, label, key_name = "olamaps", "Ola Maps", "olamaps_key"
    key_help = "maps.olakrutrim.com → sign in → Credentials → create an API key (free monthly quota)"
    capabilities = ("route", "tile_base", "geocode")
    checked = ()
    regions = frozenset({"IN"})
    note = "No incident list or traffic overlay; congestion is estimated from routes."
    base = "https://api.olamaps.io"
    style = "default-dark-standard"

    @staticmethod
    def parse_route(data: dict[str, Any]) -> tuple[float, float]:
        route = (data.get("routes") or [None])[0]
        legs = (route or {}).get("legs") or []
        if not legs:
            raise ToolError("Ola Maps found no route between those places.")
        number = lambda v: float(v.get("value", 0) if isinstance(v, dict) else v or 0)  # noqa: E731 - both shapes occur
        return sum(number(leg.get("duration")) for leg in legs), sum(number(leg.get("distance")) for leg in legs)

    async def route(self, origin: tuple[float, float], destination: tuple[float, float]) -> dict[str, Any]:
        data = await _json(self.label, "POST", f"{self.base}/routing/v1/directions", params={
            "origin": f"{origin[0]},{origin[1]}", "destination": f"{destination[0]},{destination[1]}",
            "traffic_metadata": "true", "api_key": self.key()})
        seconds, metres = self.parse_route(data)
        return _route(self.id, seconds, None, metres)

    async def tile(self, z: int, x: int, y: int, layer: str) -> bytes:
        lat, lon = tile_centre(z, x, y)
        # Static images use 512-pixel tiles, so a 256-pixel picture one level out covers exactly one map tile.
        url = f"{self.base}/tiles/v1/styles/{self.style}/static/{lon:.6f},{lat:.6f},{max(0, z - 1)}/256x256.png"
        return (await _request(self.label, "GET", url, params={"api_key": self.key()})).content

    @staticmethod
    def parse_geocode(data: dict[str, Any], query: str) -> dict[str, Any]:
        hit = (data.get("geocodingResults") or data.get("results") or [None])[0]
        loc = ((hit or {}).get("geometry") or {}).get("location") or {}
        if "lat" not in loc or "lng" not in loc:
            raise ToolError(f"Ola Maps could not find “{query}”.")
        return {"name": hit.get("formatted_address") or hit.get("name") or query, "lat": float(loc["lat"]),
                "lon": float(loc["lng"]), "country": "IN"}

    async def geocode(self, query: str) -> dict[str, Any]:
        data = await _json(self.label, "GET", f"{self.base}/places/v1/geocode", params={"address": query, "api_key": self.key()})
        return self.parse_geocode(data, query)


class ArcGIS(Provider):
    """Esri ArcGIS location services. Docs: developers.arcgis.com/rest/routing/traffic-service (the World
    Traffic map service at traffic.arcgis.com/arcgis/rest/services/World/Traffic/MapServer: a dynamic map
    service whose incident layers carry IncidentType and Severity — critical means a closure — and whose
    speeds are drawn as a share of free flow), rest/routing (route-api.arcgis.com … Route_World/solve),
    rest/geocode (findAddressCandidates), rest/basemap-styles. The access token travels as the token
    parameter. Only the traffic service page was read; the request details follow the standard ArcGIS REST
    forms and have not been run with a key."""

    id, label, key_name = "arcgis", "Esri ArcGIS", "arcgis_key"
    key_help = ("location.arcgis.com → sign up → API keys → create a key with the Basemaps, Geocoding, Routing "
                "and Traffic privileges")
    capabilities = ("incidents", "route", "tile_base", "tile_traffic", "geocode")
    checked = ()
    traffic = "https://traffic.arcgis.com/arcgis/rest/services/World/Traffic/MapServer"

    def __init__(self) -> None:
        self._layers: tuple[list[int], float] = ([], 0.0)

    @staticmethod
    def parse_incidents(data: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for feature in data.get("features") or []:
            a, g = feature.get("attributes") or {}, feature.get("geometry") or {}
            raw = str(a.get("IncidentType") or a.get("incidenttype") or "").lower()
            severity = str(a.get("Severity") or a.get("severity") or "").lower()
            kind = "closure" if severity == "critical" else _ARCGIS_KIND.get(raw, "other")
            paths = g.get("paths") or []
            line = [p for path in paths for p in path] or ([[g["x"], g["y"]]] if "x" in g and "y" in g else [])
            out.append(_item("arcgis", a.get("OBJECTID") or a.get("objectid") or len(out), kind,
                             road=road_label(a.get("Location") or a.get("location") or ""),
                             description=a.get("Description") or a.get("description") or a.get("FullDescription") or "",
                             level=_ARCGIS_LEVEL.get(severity, 1), geometry=line))
        return out

    async def _incident_layers(self) -> list[int]:
        """The ids of the detailed incident layers, read from the service itself and kept for a day."""
        ids, at = self._layers
        if ids and time.time() - at < 86400:
            return ids
        data = await _json(self.label, "GET", self.traffic, params={"f": "json", "token": self.key()})
        ids = [int(layer["id"]) for layer in data.get("layers") or []
               if "incident" in str(layer.get("name", "")).lower() and "detail" in str(layer.get("name", "")).lower()
               and not layer.get("subLayerIds")]
        self._layers = (ids, time.time())
        return ids

    async def incidents(self, bbox: list[float]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for layer in (await self._incident_layers())[:12]:
            data = await _json(self.label, "GET", f"{self.traffic}/{layer}/query", params={
                "f": "json", "where": "1=1", "geometry": ",".join(map(str, bbox)), "geometryType": "esriGeometryEnvelope",
                "inSR": 4326, "outSR": 4326, "spatialRel": "esriSpatialRelIntersects", "outFields": "*",
                "resultRecordCount": 100, "token": self.key()})
            if data.get("error"):
                continue  # a layer for another region answers with an error object, not an HTTP error
            for item in self.parse_incidents(data):
                if item["id"] not in seen:
                    seen.add(item["id"])
                    out.append(item)
            if out:
                break  # each region has its own layers; the first one with features is the one for this area
        return out

    async def route(self, origin: tuple[float, float], destination: tuple[float, float]) -> dict[str, Any]:
        data = await _json(self.label, "GET", "https://route-api.arcgis.com/arcgis/rest/services/World/Route/NAServer/Route_World/solve", params={
            "f": "json", "stops": f"{origin[1]},{origin[0]};{destination[1]},{destination[0]}", "startTime": "now",
            "returnDirections": "false", "returnRoutes": "true", "token": self.key()})
        attrs = (((data.get("routes") or {}).get("features") or [{}])[0]).get("attributes") or {}
        minutes = attrs.get("Total_TravelTime")
        if minutes is None:
            raise ToolError("ArcGIS found no route between those places.")
        return _route(self.id, float(minutes) * 60, None, float(attrs.get("Total_Kilometers") or 0) * 1000)

    async def tile(self, z: int, x: int, y: int, layer: str) -> bytes:
        if layer == "traffic":
            west, south, east, north = mercator_bounds(z, x, y)
            return (await _request(self.label, "GET", f"{self.traffic}/export", params={
                "f": "image", "bbox": f"{west},{south},{east},{north}", "bboxSR": 3857, "imageSR": 3857,
                "size": "256,256", "format": "png32", "transparent": "true", "token": self.key()})).content
        url = ("https://ibasemaps-api.arcgis.com/arcgis/rest/services/Canvas/World_Dark_Gray_Base/MapServer/"
               f"tile/{z}/{y}/{x}")
        return (await _request(self.label, "GET", url, params={"token": self.key()})).content

    async def geocode(self, query: str) -> dict[str, Any]:
        data = await _json(self.label, "GET", "https://geocode-api.arcgis.com/arcgis/rest/services/World/GeocodeServer/findAddressCandidates", params={
            "f": "json", "singleLine": query, "maxLocations": 1, "outFields": "Country", "token": self.key()})
        hit = (data.get("candidates") or [None])[0]
        if not hit:
            raise ToolError(f"ArcGIS could not find “{query}”.")
        return {"name": hit.get("address", query), "lat": hit["location"]["y"], "lon": hit["location"]["x"],
                "country": iso_from_alpha3(str((hit.get("attributes") or {}).get("Country") or ""))}


class OpenStreetMap(Provider):
    """OpenStreetMap standard tiles: the base map when no keyed provider is set up. Policy:
    operations.osmfoundation.org/policies/tiles — identify the app, cache for at least a week, no bulk fetch."""

    id, label, key_name = "osm", "OpenStreetMap", ""
    key_help = "No key needed (base map only; light use)."
    capabilities = ("tile_base",)
    checked = ("tile_base",)

    def configured(self) -> bool:
        return True

    async def tile(self, z: int, x: int, y: int, layer: str) -> bytes:
        return (await _request(self.label, "GET", f"https://tile.openstreetmap.org/{z}/{x}/{y}.png",
                               headers={"User-Agent": OSM_AGENT})).content


_PROVIDERS: dict[str, Provider] = {p.id: p for p in (
    TomTom(), Here(), Azure(), Mapbox(), Google(), MapQuest(), ArcGIS(), Mappls(), OlaMaps(), OpenStreetMap())}
_errors: dict[str, str] = {}  # provider id → what went wrong last time (shown in status)

# Country names as the location lookup reports them → ISO codes (only where the order or a provider differs).
_COUNTRY_ISO = {
    "india": "IN", "bharat": "IN", "sri lanka": "LK", "nepal": "NP", "bhutan": "BT", "bangladesh": "BD",
    "myanmar": "MM", "burma": "MM", "united states": "US", "united states of america": "US", "usa": "US",
    "canada": "CA", "united kingdom": "GB", "germany": "DE", "france": "FR", "australia": "AU", "japan": "JP",
    "singapore": "SG", "united arab emirates": "AE", "brazil": "BR", "mexico": "MX", "indonesia": "ID",
}
_ALPHA3 = {"IND": "IN", "LKA": "LK", "NPL": "NP", "BTN": "BT", "BGD": "BD", "MMR": "MM", "USA": "US", "CAN": "CA",
           "GBR": "GB", "DEU": "DE", "FRA": "FR", "AUS": "AU", "JPN": "JP", "SGP": "SG", "ARE": "AE"}
# A rough box per country with its own providers: (south, west, north, east). Only decides who is asked first.
_COUNTRY_BOX = {"IN": (6.5, 68.1, 35.7, 97.4), "LK": (5.9, 79.5, 9.9, 81.9), "NP": (26.3, 80.0, 30.5, 88.2),
                "BD": (20.6, 88.0, 26.7, 92.7)}


def country_code(name: str | None) -> str | None:
    """An ISO code from a country name or code; None when it is not one this module orders by."""
    text = str(name or "").strip()
    if len(text) == 2 and text.isalpha():
        return text.upper()
    return _COUNTRY_ISO.get(text.lower())


def iso_from_alpha3(code: str) -> str:
    return _ALPHA3.get(code.upper(), "")


def country_at(lat: float, lon: float) -> str | None:
    """The country a point is probably in, for the countries that have their own providers (smallest box wins)."""
    hits = [(abs(n - s) * abs(e - w), cc) for cc, (s, w, n, e) in _COUNTRY_BOX.items() if s <= lat <= n and w <= lon <= e]
    return min(hits)[1] if hits else None


def user_country() -> str | None:
    """The user's country from the last known location; never waits on the network."""
    try:
        from . import location

        return country_code(location.cached().get("country"))
    except Exception:  # noqa: BLE001 - ordering must never fail because the place is unknown
        return None


def order_for(country: str | None) -> list[str]:
    """Provider ids in the order to ask them for a country: its own providers first, then the worldwide ones."""
    first = REGION_ORDER.get((country or "").upper(), ())
    order = [p for p in first if p in _PROVIDERS]
    native = [p.id for p in _PROVIDERS.values() if country and country.upper() in p.regions and p.id not in order]
    order = native + order if native else order
    # A provider that only works in other countries goes last for everyone else.
    world = [p for p in DEFAULT_ORDER if p not in order and "global" in _PROVIDERS[p].regions]
    regional = [p for p in DEFAULT_ORDER if p not in order and p not in world]
    return order + world + regional


def providers(order: list[str] | tuple[str, ...] | None = None) -> list[Provider]:
    """Keyed providers in preference order (unknown names ignored, the rest appended), then OpenStreetMap."""
    wanted = [p for p in (order or DEFAULT_ORDER) if p in _PROVIDERS and p != "osm"]
    wanted += [p for p in DEFAULT_ORDER if p not in wanted]
    return [_PROVIDERS[p] for p in wanted] + [_PROVIDERS["osm"]]


def status(order: list[str] | tuple[str, ...] | None = None) -> list[dict[str, Any]]:
    """What each provider can do and whether its key is stored, best choice for the user's country first.

    Never contains a key."""
    country = user_country()
    order = order or order_for(country)
    recommended = set(order[:RECOMMEND])
    return [{"id": p.id, "label": p.label, "configured": p.configured(), "verified": p.verified,
             "capabilities": list(p.capabilities), "unverified_capabilities": [c for c in p.capabilities if c not in p.checked],
             "key_name": p.key_name, "key_names": [k for k in (p.key_name, *p.extra_keys) if k],
             "key_help": p.key_help, "note": p.note, "regions": sorted(p.regions),
             "recommended": p.id in recommended, "error": _errors.get(p.id, "")}
            for p in providers(order)]


def not_supported() -> list[dict[str, str]]:
    return [dict(row) for row in NOT_SUPPORTED]


async def _first(capability: str, call: Any, order: list[str] | tuple[str, ...] | None = None) -> tuple[Any, str]:
    """Ask each configured provider that has the capability, in order, until one answers."""
    problems = []
    for provider in providers(order):
        if not provider.has(capability) or not provider.configured():
            continue
        try:
            result = await call(provider)
            _errors.pop(provider.id, None)
            return result, provider.id
        except ToolError as exc:
            _errors[provider.id] = str(exc)
            problems.append(str(exc))
        except Exception as exc:  # noqa: BLE001 - a provider's malformed answer must not stop the others
            message = f"{provider.label} sent an answer that could not be used ({type(exc).__name__})."
            _errors[provider.id] = message
            problems.append(message)
            log.warning("%s %s failed: %s", provider.id, capability, type(exc).__name__)
    if problems:
        raise ToolError(" ".join(problems))
    raise LookupError(capability)


def needs_key_message(country: str | None = None) -> str:
    country = country or user_country()
    ranked = [p for p in providers(order_for(country)) if p.key_name]
    best = ", ".join(f"{p.label} ({p.key_name})" for p in ranked[:RECOMMEND])
    rest = ", ".join(f"{p.label} ({p.key_name})" for p in ranked[RECOMMEND:])
    return ("No map or traffic key is stored yet. Add one in Settings → Keys. Best where you are: " + best
            + ". Also supported: " + rest + ". TomTom, HERE, Azure Maps and ArcGIS give incidents and road speeds; "
            "Mappls, Ola Maps, Mapbox and Google give live-traffic routes.")


# -- traffic ----------------------------------------------------------------------------------------

def congestion(readings: list[dict[str, Any]]) -> float | None:
    """How much slower than free flow the sampled roads are, as a percentage (longer segments weigh more)."""
    usable = [r for r in readings if r["free_flow_kmh"] > 0]
    if not usable:
        return None
    weights = [max(1.0, float(r.get("length_m") or 1.0)) for r in usable]
    speed = sum(r["speed_kmh"] * w for r, w in zip(usable, weights, strict=True))
    free = sum(r["free_flow_kmh"] * w for r, w in zip(usable, weights, strict=True))
    return round(max(0.0, 1 - speed / free) * 100, 1)


def worst_roads(readings: list[dict[str, Any]], limit: int = MAX_ROADS) -> list[dict[str, Any]]:
    """One row per road name (its slowest reading), most delayed first."""
    by_name: dict[str, dict[str, Any]] = {}
    for r in readings:
        best = by_name.get(r["name"])
        if best is None or r["delay_pct"] > best["delay_pct"]:
            by_name[r["name"]] = r
    rows = sorted(by_name.values(), key=lambda r: (-r["delay_pct"], r["name"]))[:limit]
    return [{k: r[k] for k in ("name", "speed_kmh", "free_flow_kmh", "delay_pct")} for r in rows]


_RANK = {"warning": 0, "caution": 1, "info": 2}


def rank_items(items: list[dict[str, Any]], limit: int = MAX_ITEMS) -> list[dict[str, Any]]:
    return sorted(items, key=lambda i: (_RANK[i["severity"]], -i["delay_min"], -i["length_km"], i["id"]))[:limit]


def summarise(report: dict[str, Any]) -> str:
    parts = []
    pct = report.get("congestion_pct")
    where = report.get("place") or "your area"
    if pct is not None:
        mood = "flowing freely" if pct < 8 else "a little slow" if pct < 20 else "slow" if pct < 35 else "heavily congested"
        parts.append(f"Traffic around {where} is {mood}: main roads are {pct:.0f}% slower than free flow.")
    counts = []
    for key, one, many in (("incidents", "incident", "incidents"), ("closures", "closure", "closures"), ("jams", "jam", "jams")):
        n = report.get(key) or 0
        if n:
            counts.append(f"{n} {one if n == 1 else many}")
    if counts:
        parts.append(("There " + ("is " if (report.get("incidents") or 0) == 1 else "are ") + ", ".join(counts[:1])
                      + (", including " + " and ".join(counts[1:]) if counts[1:] else "") + "."))
    elif pct is not None:
        parts.append("No incidents are reported.")
    slowest = report.get("slowest")
    if slowest and slowest["speed_kmh"] < slowest["free_flow_kmh"] * 0.7:
        parts.append(f"Slowest is {slowest['road']} at {slowest['speed_kmh']:.0f} km/h.")
    return " ".join(parts) or f"No live traffic readings are available around {where} right now."


async def _spokes(lat: float, lon: float, radius_km: float, order: Any) -> tuple[list[dict[str, Any]], str]:
    """Without a speed feed, estimate congestion from four routes out of the centre (live against typical time)."""
    used = ""
    readings = []
    for plat, plon, label in ring_points(lat, lon, radius_km * 1.6, 4):
        try:
            route, used = await _first("route", lambda p, a=plat, b=plon: p.route((lat, lon), (a, b)), order)
        except (ToolError, LookupError):
            continue
        hours_live, hours_typical = route["duration_min"] / 60, route["typical_min"] / 60
        if hours_live > 0 and hours_typical > 0 and route["distance_km"] > 0:
            reading = _reading(f"Towards the {label}", route["distance_km"] / hours_live,
                               route["distance_km"] / hours_typical, False, plat, plon)
            if reading:
                readings.append(reading)
    return readings, used


_traffic_cache: dict[tuple[float, float, float], tuple[float, dict[str, Any]]] = {}
_road_names: dict[tuple[float, float], str] = {}  # rounded point → road name ("" = looked up, none found)
MAX_NAME_LOOKUPS = 2  # keeps a refresh within about a dozen provider calls


async def name_roads(readings: list[dict[str, Any]], order: Any) -> None:
    """Give speed readings that only know their compass side the name of the road they were taken on.

    At most a few look-ups per refresh, each remembered, and only when a configured provider can do it."""
    namer = next((p for p in providers(order) if p.has("reverse") and p.configured()), None)
    if namer is None:
        return
    asked = 0
    for reading in readings:
        if not reading["name"].startswith(("Main road, ", "Towards the ")) or reading.get("lat") is None:
            continue
        spot = (round(reading["lat"], 3), round(reading["lon"], 3))
        if spot not in _road_names:
            if asked >= MAX_NAME_LOOKUPS:
                continue
            asked += 1
            if len(_road_names) > 2000:
                _road_names.clear()
            try:  # a nicety: a failure here is not recorded against the provider
                _road_names[spot] = str(await namer.reverse(spot[0], spot[1]) or "")
            except Exception:  # noqa: BLE001 - the compass label stays
                _road_names[spot] = ""
        if _road_names.get(spot):
            reading["name"] = _road_names[spot][:80]


def _empty(place: str, lat: float | None, lon: float | None, bbox: list[float] | None, error: str, configured: bool) -> dict[str, Any]:
    return {"configured": configured, "providers_used": {}, "place": place, "center": [lat, lon] if lat is not None else None,
            "bbox": bbox, "congestion_pct": None, "incidents": 0, "closures": 0, "jams": 0, "slowest": None, "roads": [],
            "items": [], "summary": error, "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "error": error}


async def fetch_traffic(lat: float | None = None, lon: float | None = None, radius_km: float = 15, fresh: bool = False,
                        *, place: str = "", order: list[str] | None = None) -> dict[str, Any]:
    """Incidents, closures and road speeds around a point (the user's own place when none is given)."""
    country: str | None = None
    if lat is None or lon is None:
        from . import location

        loc = await asyncio.to_thread(location.get)
        try:
            lat, lon = float(loc["lat"]), float(loc["lon"])
        except (KeyError, TypeError, ValueError):
            return _empty(place, None, None, None, "Jarvis does not know where you are yet. Name a place, or set "
                          "your location in Settings.", any(p.configured() for p in providers(order) if p.key_name))
        place = place or loc.get("city") or loc.get("display") or ""
        country = country_code(loc.get("country"))
    country = country or country_at(lat, lon)
    order = order or order_for(country)  # the country's own providers are asked first
    radius_km = max(1.0, min(float(radius_km), MAX_RADIUS_KM))
    bbox = bbox_around(lat, lon, radius_km)
    if not any(p.configured() for p in providers(order) if p.key_name):
        return _empty(place, lat, lon, bbox, needs_key_message(country), False)
    key = (round(lat, 2), round(lon, 2), round(radius_km))
    cached = _traffic_cache.get(key)
    if cached and not fresh and time.monotonic() - cached[0] < TRAFFIC_CACHE_S:
        return cached[1]

    used: dict[str, str] = {}
    problems: list[str] = []
    items: list[dict[str, Any]] = []
    try:
        items, used["incidents"] = await _first("incidents", lambda p: p.incidents(bbox), order)
    except ToolError as exc:
        problems.append(str(exc))
    except LookupError:
        pass
    items = rank_items(items)

    points = ring_points(lat, lon, radius_km, 4)
    for item in items[: MAX_FLOW_POINTS - len(points)]:  # also read the speed where the worst incidents are
        if item["lat"] is not None and item["lon"] is not None:
            points.append((item["lat"], item["lon"], item["road"] or "incident"))
    readings: list[dict[str, Any]] = []
    try:
        readings, used["flow"] = await _first("flow", lambda p: p.flow(bbox, points), order)
    except ToolError as exc:
        problems.append(str(exc))
    except LookupError:
        pass
    if not readings:
        readings, provider = await _spokes(lat, lon, radius_km, order)
        if readings:
            used["flow"] = f"{provider} (estimated from routes)"

    await name_roads(readings, order)
    roads = worst_roads(readings)
    slowest = roads[0] if roads else None
    report: dict[str, Any] = {
        "configured": True, "providers_used": used, "place": place, "center": [lat, lon], "bbox": bbox,
        "congestion_pct": congestion(readings), "incidents": len(items),
        "closures": sum(i["kind"] == "closure" for i in items), "jams": sum(i["kind"] == "jam" for i in items),
        "slowest": {"road": slowest["name"], "speed_kmh": slowest["speed_kmh"],
                    "free_flow_kmh": slowest["free_flow_kmh"]} if slowest else None,
        "roads": roads, "items": items,
        "fetched_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "error": " ".join(problems) if problems and not (items or readings) else "",
    }
    report["summary"] = report["error"] or summarise(report)
    if not report["error"]:
        _traffic_cache[key] = (time.monotonic(), report)
    return report


async def geocode(query: str, order: list[str] | None = None) -> dict[str, Any]:
    """A place name → {"name", "lat", "lon"}; the keyless Open-Meteo geocoder answers when no provider can."""
    try:
        place, _ = await _first("geocode", lambda p: p.geocode(query), order or order_for(user_country()))
        if not place.get("country"):
            place["country"] = country_at(place["lat"], place["lon"]) or ""
        return place
    except (ToolError, LookupError):
        data = await _json("The place lookup", "GET", "https://geocoding-api.open-meteo.com/v1/search",
                           params={"name": query, "count": 1, "language": "en"})
        hit = (data.get("results") or [None])[0]
        if not hit:
            raise ToolError(f"No place called “{query}” was found.") from None
        return {"name": ", ".join(str(p) for p in (hit.get("name"), hit.get("admin1"), hit.get("country")) if p),
                "lat": hit["latitude"], "lon": hit["longitude"], "country": str(hit.get("country_code") or "").upper()[:2]}


async def commute(origin: str, destination: str, order: list[str] | None = None) -> dict[str, Any]:
    """Driving time between two named places now, against the usual time."""
    start, end = await asyncio.gather(geocode(origin, order), geocode(destination, order))
    order = order or order_for(start.get("country") or country_at(start["lat"], start["lon"]) or user_country())
    try:
        route, provider = await _first("route", lambda p: p.route((start["lat"], start["lon"]), (end["lat"], end["lon"])), order)
    except LookupError:
        raise ToolError(needs_key_message()) from None
    label = _PROVIDERS[provider].label
    delay = route["delay_min"]
    summary = (f"{start['name']} to {end['name']}: about {route['duration_min']:.0f} minutes by car right now over "
               f"{route['distance_km']:.0f} km" + (f", {delay:.0f} minutes longer than usual." if delay >= 2 else ", close to the usual time."))
    return {**route, "provider": label, "origin": start["name"], "destination": end["name"], "summary": summary}


# -- tiles ------------------------------------------------------------------------------------------

_tile_writes = 0


def _tile_path(provider: str, layer: str, z: int, x: int, y: int) -> Path:
    return TILE_DIR / provider / layer / str(z) / str(x) / f"{y}.tile"


def _read_cached(path: Path, ttl: float) -> bytes | None:
    try:
        if time.time() - path.stat().st_mtime < ttl:
            return path.read_bytes()
    except OSError:
        pass
    return None


def evict_tiles(cap: int = TILE_CACHE_CAP) -> int:
    """Delete the oldest cached tiles until the cache is under its size cap. Returns how many were removed."""
    try:
        files = [(f.stat().st_mtime, f.stat().st_size, f) for f in TILE_DIR.rglob("*.tile")]
    except OSError:
        return 0
    total = sum(size for _, size, _ in files)
    removed = 0
    for _, size, path in sorted(files, key=lambda row: row[0]):
        if total <= cap:
            break
        try:
            path.unlink()
            total -= size
            removed += 1
        except OSError:
            continue
    return removed


def _store(path: Path, data: bytes) -> None:
    global _tile_writes
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    except OSError:
        log.debug("could not cache a map tile", exc_info=True)
        return
    _tile_writes += 1
    if _tile_writes % 200 == 0:
        evict_tiles()


def _check_tile(label: str, data: bytes) -> str:
    kind = image_type(data)
    if kind is None:
        raise ToolError(f"{label} did not send a map image.")
    if len(data) > TILE_MAX_BYTES:
        raise ToolError(f"{label} sent a map image that is too large.")
    size = _png_size(data)
    if size is not None and size != (256, 256):
        raise ToolError(f"{label} sent a map tile of the wrong size.")
    return kind


async def fetch_tile(z: int, x: int, y: int, layer: str = "base", provider: str | None = None,
                     order: list[str] | None = None) -> tuple[bytes, str, str]:
    """One 256-pixel map tile: (image bytes, content type, id of the provider that drew it)."""
    if layer not in TILE_TTL:
        raise ToolError("The map layer must be base or traffic.")
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in (z, x, y)) or not tile_in_range(z, x, y):
        raise ToolError("That map tile does not exist.")
    capability = f"tile_{layer}"
    if order is None and provider is None:
        order = order_for(country_at(*tile_centre(z, x, y)) if z >= 4 else user_country())
    if provider is not None:
        chosen = _PROVIDERS.get(provider)
        if chosen is None or not chosen.has(capability) or not chosen.configured():
            raise ToolError("That map provider is not available for this layer.")
        candidates = [chosen]
    else:
        candidates = [p for p in providers(order) if p.has(capability) and p.configured()]
    if not candidates:
        raise ToolError("No provider with a live traffic layer is set up. Add a TomTom, HERE, Azure Maps, ArcGIS, "
                        "Mapbox or Google Maps key in Settings → Keys.")
    for candidate in candidates:  # a fresh cached copy from any usable provider is served before asking anyone
        data = await asyncio.to_thread(_read_cached, _tile_path(candidate.id, layer, z, x, y), TILE_TTL[layer])
        if data is not None and image_type(data):
            return data, image_type(data) or "image/png", candidate.id

    async def draw(p: Provider) -> tuple[bytes, str]:
        data = await p.tile(z, x, y, layer)
        return data, _check_tile(p.label, data)

    if provider is not None:  # an explicit choice is not quietly swapped for another provider
        (data, kind), used = await draw(candidates[0]), candidates[0].id
    else:
        try:
            (data, kind), used = await _first(capability, draw, order)
        except LookupError:
            raise ToolError("No map provider could draw that tile.") from None
    await asyncio.to_thread(_store, _tile_path(used, layer, z, x, y), data)
    return data, kind, used
