"""Weather, air-quality and weather-alert providers behind one shape.

Every forecast provider is normalised into the Open-Meteo forecast JSON shape and every air-quality provider
into the Open-Meteo air-quality shape, so `weather_tools.build_report` stays the only place a report is shaped.
Keyless providers work out of the box; the others read their key from the key vault (Settings → Keys) and are
skipped until one is stored. Keys go out only on the request and are never logged or returned.

Air quality is reported on three scales: India's National Air Quality Index (CPCB), the US EPA index and the
European index. A measured station within reach is preferred over a model.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import httpx

from . import secrets
from .errors import ToolError

log = logging.getLogger(__name__)

AGENT = "jarvis-desktop-assistant/1.4 (single-user desktop assistant)"
STATION_RANGE_KM = 25.0
MAX_ALERTS = 6

_SECRET_PARAM = re.compile(r"(?i)\b(appid|key|apikey|api_key|api-key|token|access_token)=[^&\s\"']+")


class _MaskCredentials(logging.Filter):
    """The HTTP library logs request lines; a key in a query string must not reach a log."""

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


async def _get(provider: str, url: str, *, params: dict[str, Any] | None = None,
               headers: dict[str, str] | None = None) -> Any:
    """One outbound GET returning JSON. Failures name the provider and the status, never the address."""
    try:
        async with httpx.AsyncClient(timeout=10, transport=_TRANSPORT, follow_redirects=False,
                                     headers={"User-Agent": AGENT}) as client:
            response = await client.get(url, params=params, headers=headers)
    except httpx.HTTPError as exc:
        raise ToolError(f"{provider} could not be reached ({type(exc).__name__}).") from None
    if response.status_code in (401, 403):
        raise ToolError(f"{provider} rejected the key (HTTP {response.status_code}). Check it in Settings → Keys.")
    if response.status_code == 429:
        raise ToolError(f"{provider} says the request limit for this key has been reached.")
    if response.status_code >= 400:
        raise ToolError(f"{provider} answered with an error (HTTP {response.status_code}).")
    try:
        return response.json()
    except ValueError:
        raise ToolError(f"{provider} sent an answer that could not be read.") from None


# -- places and time ----------------------------------------------------------------------------------

_COUNTRY_CODES = {
    "india": "IN", "united states": "US", "united states of america": "US", "usa": "US", "canada": "CA",
    "mexico": "MX", "united kingdom": "GB", "great britain": "GB", "ireland": "IE", "germany": "DE", "france": "FR",
    "spain": "ES", "italy": "IT", "portugal": "PT", "netherlands": "NL", "the netherlands": "NL", "belgium": "BE",
    "switzerland": "CH", "austria": "AT", "sweden": "SE", "norway": "NO", "denmark": "DK", "finland": "FI",
    "poland": "PL", "czechia": "CZ", "czech republic": "CZ", "greece": "GR", "hungary": "HU", "romania": "RO",
    "bulgaria": "BG", "croatia": "HR", "slovakia": "SK", "slovenia": "SI", "estonia": "EE", "latvia": "LV",
    "lithuania": "LT", "luxembourg": "LU", "iceland": "IS", "ukraine": "UA", "turkey": "TR", "türkiye": "TR",
    "russia": "RU", "china": "CN", "japan": "JP", "south korea": "KR", "korea": "KR", "singapore": "SG",
    "malaysia": "MY", "thailand": "TH", "indonesia": "ID", "philippines": "PH", "vietnam": "VN", "pakistan": "PK",
    "bangladesh": "BD", "sri lanka": "LK", "nepal": "NP", "united arab emirates": "AE", "saudi arabia": "SA",
    "qatar": "QA", "israel": "IL", "egypt": "EG", "south africa": "ZA", "nigeria": "NG", "kenya": "KE",
    "australia": "AU", "new zealand": "NZ", "brazil": "BR", "argentina": "AR", "chile": "CL", "colombia": "CO",
}
EUROPE = frozenset("AT BE BG HR CY CZ DK EE FI FR DE GR HU IS IE IT LV LI LT LU MT NL NO PL PT RO SK SI ES SE "
                   "CH GB UA RS BA AL MK ME MD".split())


def country_code(value: Any) -> str:
    """ISO 3166-1 alpha-2 from a code or an English country name; '' when not known."""
    text = str(value or "").strip()
    if len(text) == 2 and text.isalpha():
        return text.upper()
    return _COUNTRY_CODES.get(text.lower(), "")


def primary_scale(code: str) -> str:
    """Which air-quality scale people in that country are used to."""
    code = (code or "").upper()
    if code == "IN":
        return "in"
    if code in EUROPE:
        return "eu"
    return "us"


def offset_for(place: dict[str, Any]) -> int:
    """Seconds east of UTC for a place, for providers that answer in UTC only.

    Uses the zone database when the system has one; otherwise this computer's own offset for the user's own
    place, and the nearest whole hour from the longitude for anywhere else.
    """
    name = str(place.get("timezone") or "")
    if name:
        try:
            from zoneinfo import ZoneInfo

            delta = datetime.now(ZoneInfo(name)).utcoffset()
            if delta is not None:
                return int(delta.total_seconds())
        except Exception:  # noqa: BLE001 - no zone database on this system
            pass
    if place.get("source") in ("ip", "settings"):
        delta = datetime.now().astimezone().utcoffset()
        return int(delta.total_seconds()) if delta else 0
    try:
        return int(round(float(place["lon"]) / 15.0)) * 3600
    except (KeyError, TypeError, ValueError):
        return 0


def local_iso(epoch: float, offset_s: int) -> str:
    return datetime.fromtimestamp(epoch, timezone(timedelta(seconds=offset_s))).strftime("%Y-%m-%dT%H:%M")


def _parse_utc(text: str) -> float:
    return datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone(UTC).timestamp()


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(a)))


def clean_text(text: Any, limit: int = 240) -> str:
    """Provider text is outside content: markup and control characters go, and it is kept short."""
    plain = re.sub(r"(?s)<[^>]+>", " ", str(text or ""))
    plain = "".join(ch if ch.isprintable() or ch == " " else " " for ch in plain)
    plain = " ".join(plain.split())
    return plain if len(plain) <= limit else plain[: limit - 1].rstrip() + "…"


# -- air-quality scales ---------------------------------------------------------------------------------

def _piecewise(value: float, table: tuple[tuple[float, float, float, float], ...]) -> float:
    """Linear interpolation inside the band (c_low, c_high, i_low, i_high) that holds `value`."""
    for c_lo, c_hi, i_lo, i_hi in table:
        if value <= c_hi:
            c = max(value, c_lo)
            return i_lo + (c - c_lo) * (i_hi - i_lo) / (c_hi - c_lo) if c_hi > c_lo else i_hi
    return table[-1][3]


# India's National Air Quality Index (CPCB, 2014). Concentrations in µg/m³, CO in mg/m³.
# PM, NO2, SO2, NH3 and Pb are 24-hour averages; O3 and CO are 8-hour averages.
IN_BREAKPOINTS: dict[str, tuple[tuple[float, float, float, float], ...]] = {
    "pm10": ((0, 50, 0, 50), (50, 100, 50, 100), (100, 250, 100, 200), (250, 350, 200, 300),
             (350, 430, 300, 400), (430, 600, 400, 500)),
    "pm2_5": ((0, 30, 0, 50), (30, 60, 50, 100), (60, 90, 100, 200), (90, 120, 200, 300),
              (120, 250, 300, 400), (250, 380, 400, 500)),
    "no2": ((0, 40, 0, 50), (40, 80, 50, 100), (80, 180, 100, 200), (180, 280, 200, 300),
            (280, 400, 300, 400), (400, 520, 400, 500)),
    "o3": ((0, 50, 0, 50), (50, 100, 50, 100), (100, 168, 100, 200), (168, 208, 200, 300),
           (208, 748, 300, 400), (748, 1000, 400, 500)),
    "co": ((0, 1.0, 0, 50), (1.0, 2.0, 50, 100), (2.0, 10, 100, 200), (10, 17, 200, 300),
           (17, 34, 300, 400), (34, 51, 400, 500)),
    "so2": ((0, 40, 0, 50), (40, 80, 50, 100), (80, 380, 100, 200), (380, 800, 200, 300),
            (800, 1600, 300, 400), (1600, 2400, 400, 500)),
    "nh3": ((0, 200, 0, 50), (200, 400, 50, 100), (400, 800, 100, 200), (800, 1200, 200, 300),
            (1200, 1800, 300, 400), (1800, 2400, 400, 500)),
    "pb": ((0, 0.5, 0, 50), (0.5, 1.0, 50, 100), (1.0, 2.0, 100, 200), (2.0, 3.0, 200, 300),
           (3.0, 3.5, 300, 400), (3.5, 4.0, 400, 500)),
}
IN_HOURS = {"pm10": 24, "pm2_5": 24, "no2": 24, "so2": 24, "nh3": 24, "pb": 24, "o3": 8, "co": 8}
IN_BANDS: tuple[tuple[int, str, str], ...] = (
    (50, "Good", "Minimal impact."),
    (100, "Satisfactory", "Minor breathing discomfort to sensitive people."),
    (200, "Moderate", "Breathing discomfort to people with lung, asthma and heart diseases."),
    (300, "Poor", "Breathing discomfort to most people on prolonged exposure."),
    (400, "Very Poor", "Respiratory illness on prolonged exposure."),
    (10_000, "Severe", "Affects healthy people and seriously impacts those with existing diseases."),
)
_IN_PRACTICAL = {
    "Good": "", "Satisfactory": "",
    "Moderate": " Sensitive people should take it easy outdoors.",
    "Poor": " Cut down long or hard exertion outdoors.",
    "Very Poor": " Avoid outdoor exertion; keep windows closed and wear a well-fitted N95 mask outside.",
    "Severe": " Stay indoors with windows closed and run an air purifier if you have one.",
}


def in_sub_index(pollutant: str, concentration: float | None) -> float | None:
    """Indian sub-index for one pollutant from its averaged concentration (µg/m³; CO in mg/m³)."""
    table = IN_BREAKPOINTS.get(pollutant)
    if table is None or concentration is None or concentration < 0:
        return None
    return round(min(500.0, _piecewise(float(concentration), table)))


def in_band(index: float | None) -> tuple[str, str]:
    if index is None:
        return "Unknown", ""
    for upper, category, statement in IN_BANDS:
        if index <= upper:
            return category, statement + _IN_PRACTICAL[category]
    return "Severe", IN_BANDS[-1][2] + _IN_PRACTICAL["Severe"]


def in_aqi(averages: dict[str, float | None]) -> tuple[float | None, str, dict[str, float]]:
    """(index, dominant pollutant, sub-indices). The index is the worst sub-index, as CPCB defines it."""
    subs = {p: s for p in IN_BREAKPOINTS if (s := in_sub_index(p, averages.get(p))) is not None}
    if not subs:
        return None, "", {}
    worst = max(subs, key=lambda p: subs[p])
    return subs[worst], worst, subs


def in_reportable(subs: dict[str, float]) -> bool:
    """CPCB publishes an index only with three pollutants, one of them particulate matter."""
    return len(subs) >= 3 and ("pm2_5" in subs or "pm10" in subs)


# US EPA index (PM2.5 breakpoints as revised in 2024). PM in µg/m³, O3/NO2/SO2 in ppb, CO in ppm.
US_BREAKPOINTS: dict[str, tuple[tuple[float, float, float, float], ...]] = {
    "pm2_5": ((0, 9.0, 0, 50), (9.0, 35.4, 50, 100), (35.4, 55.4, 100, 150), (55.4, 125.4, 150, 200),
              (125.4, 225.4, 200, 300), (225.4, 325.4, 300, 500)),
    "pm10": ((0, 54, 0, 50), (54, 154, 50, 100), (154, 254, 100, 150), (254, 354, 150, 200),
             (354, 424, 200, 300), (424, 604, 300, 500)),
    "o3": ((0, 54, 0, 50), (54, 70, 50, 100), (70, 85, 100, 150), (85, 105, 150, 200), (105, 200, 200, 300),
           (200, 604, 300, 500)),
    "no2": ((0, 53, 0, 50), (53, 100, 50, 100), (100, 360, 100, 150), (360, 649, 150, 200),
            (649, 1249, 200, 300), (1249, 2049, 300, 500)),
    "so2": ((0, 35, 0, 50), (35, 75, 50, 100), (75, 185, 100, 150), (185, 304, 150, 200), (304, 604, 200, 300),
            (604, 1004, 300, 500)),
    "co": ((0, 4.4, 0, 50), (4.4, 9.4, 50, 100), (9.4, 12.4, 100, 150), (12.4, 15.4, 150, 200),
           (15.4, 30.4, 200, 300), (30.4, 50.4, 300, 500)),
}
# µg/m³ → ppb at 25 °C and one atmosphere (CO → ppm).
_UG_PER_PPB = {"o3": 1.96, "no2": 1.88, "so2": 2.62}
_UG_PER_PPM_CO = 1145.0


def us_sub_index(pollutant: str, ug_m3: float | None) -> float | None:
    """US sub-index from a concentration in µg/m³ (gases are converted to ppb or ppm first)."""
    table = US_BREAKPOINTS.get(pollutant)
    if table is None or ug_m3 is None or ug_m3 < 0:
        return None
    value = float(ug_m3)
    if pollutant in _UG_PER_PPB:
        value /= _UG_PER_PPB[pollutant]
    elif pollutant == "co":
        value /= _UG_PER_PPM_CO
    return round(min(500.0, _piecewise(value, table)))


def concentration_from_us(pollutant: str, index: float | None) -> float | None:
    """µg/m³ that gives this US sub-index (for stations that publish indices instead of concentrations)."""
    table = US_BREAKPOINTS.get(pollutant)
    if table is None or index is None or index < 0:
        return None
    value = None
    for c_lo, c_hi, i_lo, i_hi in table:
        if index <= i_hi:
            value = c_lo + (max(index, i_lo) - i_lo) * (c_hi - c_lo) / (i_hi - i_lo)
            break
    if value is None:
        value = table[-1][1]
    if pollutant in _UG_PER_PPB:
        value *= _UG_PER_PPB[pollutant]
    elif pollutant == "co":
        value *= _UG_PER_PPM_CO
    return round(value, 1)


# European Air Quality Index bands (µg/m³), scaled the way Open-Meteo does: each band spans 20 points.
EU_BREAKPOINTS: dict[str, tuple[float, ...]] = {
    "pm2_5": (0, 10, 20, 25, 50, 75, 800), "pm10": (0, 20, 40, 50, 100, 150, 1200),
    "no2": (0, 40, 90, 120, 230, 340, 1000), "o3": (0, 50, 100, 130, 240, 380, 800),
    "so2": (0, 100, 200, 350, 500, 750, 1250),
}


def eu_sub_index(pollutant: str, ug_m3: float | None) -> float | None:
    edges = EU_BREAKPOINTS.get(pollutant)
    if edges is None or ug_m3 is None or ug_m3 < 0:
        return None
    for band in range(len(edges) - 1):
        if ug_m3 <= edges[band + 1]:
            return round(band * 20 + (ug_m3 - edges[band]) / (edges[band + 1] - edges[band]) * 20)
    return 120


# Our pollutant ids ↔ the field names of the Open-Meteo air-quality shape.
OM_FIELD = {"pm2_5": "pm2_5", "pm10": "pm10", "no2": "nitrogen_dioxide", "o3": "ozone", "so2": "sulphur_dioxide",
            "co": "carbon_monoxide", "nh3": "ammonia"}


def air_shape(concentrations: dict[str, float | None], *, us_aqi: float | None = None,
              us_subs: dict[str, float | None] | None = None, when: str = "") -> dict[str, Any]:
    """An Open-Meteo-shaped `current` block from concentrations in µg/m³ (indices are worked out when not given)."""
    subs = {p: us_sub_index(p, c) for p, c in concentrations.items()}
    subs.update({p: v for p, v in (us_subs or {}).items() if v is not None})
    known = [v for v in subs.values() if v is not None]
    eu = [v for p, c in concentrations.items() if (v := eu_sub_index(p, c)) is not None]
    current: dict[str, Any] = {"time": when, "us_aqi": us_aqi if us_aqi is not None else (max(known) if known else None),
                               "european_aqi": max(eu) if eu else None}
    for pollutant, field in OM_FIELD.items():
        if concentrations.get(pollutant) is not None:
            current[field] = concentrations[pollutant]
        if subs.get(pollutant) is not None:
            current[f"us_aqi_{field}"] = subs[pollutant]
    return {"current": current, "current_units": {}, "hourly": {}}


def trailing_mean(times: list[str], values: list[Any], now_iso: str, hours: int) -> tuple[float | None, int]:
    """Mean of the `hours` hourly values up to and including the current hour, and how many were available."""
    stamp = now_iso[:13]
    end = next((i for i, t in enumerate(times) if t[:13] == stamp), len(times) - 1)
    window = [v for v in values[max(0, end - hours + 1): end + 1] if v is not None]
    return (sum(window) / len(window) if window else None), len(window)


def in_averages(air: dict[str, Any], now_iso: str) -> tuple[dict[str, float | None], bool]:
    """Averaged concentrations for the Indian index, and whether they had to be approximated.

    With an hourly series the proper 24-hour and 8-hour means are taken; with only a current reading that
    reading stands in and the result is marked as an estimate. A provider may also hand over ready-made
    averages in `in_averages` (CPCB publishes them).
    """
    ready = air.get("in_averages")
    if isinstance(ready, dict) and ready:
        return {p: ready.get(p) for p in IN_BREAKPOINTS}, False
    cur, hourly = air.get("current") or {}, air.get("hourly") or {}
    times = list(hourly.get("time") or [])
    out: dict[str, float | None] = {}
    estimated = False
    for pollutant, field in OM_FIELD.items():
        mean, count = trailing_mean(times, list(hourly.get(field) or []), now_iso, IN_HOURS[pollutant]) if times else (None, 0)
        if mean is None or count < IN_HOURS[pollutant] * 2 // 3:
            if cur.get(field) is not None:
                estimated = True
                mean = cur[field] if mean is None else mean
        if mean is not None and pollutant == "co":
            mean /= 1000.0  # µg/m³ → mg/m³
        out[pollutant] = mean
    return out, estimated


# -- shape helpers for forecast providers -----------------------------------------------------------------

HOURLY_KEYS = ("temperature_2m", "apparent_temperature", "relative_humidity_2m", "precipitation_probability",
               "precipitation", "weather_code", "wind_speed_10m", "uv_index", "visibility", "dew_point_2m")
DAILY_KEYS = ("weather_code", "temperature_2m_max", "temperature_2m_min", "apparent_temperature_max",
              "apparent_temperature_min", "sunrise", "sunset", "daylight_duration", "uv_index_max",
              "precipitation_sum", "precipitation_probability_max", "wind_speed_10m_max", "wind_gusts_10m_max",
              "wind_direction_10m_dominant")


def empty_shape() -> dict[str, Any]:
    return {"current": {}, "hourly": {"time": [], **{k: [] for k in HOURLY_KEYS}},
            "daily": {"time": [], **{k: [] for k in DAILY_KEYS}}}


def add_hour(shape: dict[str, Any], time: str, **values: Any) -> None:
    shape["hourly"]["time"].append(time)
    for key in HOURLY_KEYS:
        shape["hourly"][key].append(values.get(key))


def add_day(shape: dict[str, Any], date: str, **values: Any) -> None:
    shape["daily"]["time"].append(date)
    for key in DAILY_KEYS:
        shape["daily"][key].append(values.get(key))


def daylight_s(sunrise: str | None, sunset: str | None) -> float | None:
    try:
        return (datetime.fromisoformat(str(sunset)) - datetime.fromisoformat(str(sunrise))).total_seconds()
    except (TypeError, ValueError):
        return None


def days_from_hours(shape: dict[str, Any]) -> None:
    """Fill the daily block from the hourly one, for providers that give no daily summary."""
    hourly = shape["hourly"]
    by_day: dict[str, list[int]] = {}
    for i, stamp in enumerate(hourly["time"]):
        by_day.setdefault(stamp[:10], []).append(i)
    for date, idx in by_day.items():
        def col(key: str) -> list[float]:
            return [hourly[key][i] for i in idx if hourly[key][i] is not None]

        temps, feels, rain, wind, uv, chance, codes = (col("temperature_2m"), col("apparent_temperature"),
                                                       col("precipitation"), col("wind_speed_10m"), col("uv_index"),
                                                       col("precipitation_probability"), col("weather_code"))
        if not temps:
            continue
        add_day(shape, date, weather_code=max(codes) if codes else None, temperature_2m_max=max(temps),
                temperature_2m_min=min(temps), apparent_temperature_max=max(feels) if feels else max(temps),
                apparent_temperature_min=min(feels) if feels else min(temps),
                uv_index_max=max(uv) if uv else None, precipitation_sum=round(sum(rain), 1) if rain else 0.0,
                precipitation_probability_max=max(chance) if chance else None,
                wind_speed_10m_max=max(wind) if wind else None)


def to_imperial(shape: dict[str, Any]) -> dict[str, Any]:
    """Normalisers work in °C, km/h, mm and metres; this converts a finished shape for imperial reports."""
    def f(v: Any) -> Any:
        return None if v is None else round(v * 9 / 5 + 32, 1)

    def mph(v: Any) -> Any:
        return None if v is None else round(v / 1.609344, 1)

    def inch(v: Any) -> Any:
        return None if v is None else round(v / 25.4, 2)

    temp = ("temperature_2m", "apparent_temperature", "dew_point_2m", "temperature_2m_max", "temperature_2m_min",
            "apparent_temperature_max", "apparent_temperature_min")
    speed = ("wind_speed_10m", "wind_gusts_10m", "wind_speed_10m_max", "wind_gusts_10m_max")
    wet = ("precipitation", "precipitation_sum")
    for block in ("current", "hourly", "daily"):
        for key, value in list(shape.get(block, {}).items()):
            convert = f if key in temp else mph if key in speed else inch if key in wet else None
            if convert:
                shape[block][key] = [convert(v) for v in value] if isinstance(value, list) else convert(value)
    return shape


# -- providers ----------------------------------------------------------------------------------------------

class Provider:
    id = ""
    label = ""
    kind = "forecast"  # forecast | air | alerts
    key_name: str | None = None
    key_help = ""
    regions: frozenset[str] | str = "global"
    verified = False
    note = ""
    station = False  # air providers: measured at a monitoring station rather than modelled

    def __init__(self) -> None:
        self.error = ""

    def key(self) -> str:
        return (secrets.get_key(self.key_name) or "") if self.key_name else ""

    def configured(self) -> bool:
        return self.key_name is None or bool(self.key())

    def serves(self, code: str) -> bool:
        return self.regions == "global" or code.upper() in self.regions

    def status(self) -> dict[str, Any]:
        return {"id": self.id, "label": self.label, "kind": self.kind, "configured": self.configured(),
                "verified": self.verified, "regions": "global" if self.regions == "global" else sorted(self.regions),
                "key_name": self.key_name or "", "key_help": self.key_help, "note": self.note, "error": self.error}


_OM_CURRENT = ("temperature_2m,relative_humidity_2m,apparent_temperature,is_day,precipitation,weather_code,"
               "cloud_cover,pressure_msl,wind_speed_10m,wind_direction_10m,wind_gusts_10m")
_OM_HOURLY = ("temperature_2m,apparent_temperature,relative_humidity_2m,precipitation_probability,precipitation,"
              "weather_code,wind_speed_10m,uv_index,visibility,dew_point_2m")
_OM_DAILY = ("weather_code,temperature_2m_max,temperature_2m_min,apparent_temperature_max,apparent_temperature_min,"
             "sunrise,sunset,daylight_duration,uv_index_max,precipitation_sum,precipitation_probability_max,"
             "wind_speed_10m_max,wind_gusts_10m_max,wind_direction_10m_dominant")


class OpenMeteo(Provider):
    """Open-Meteo forecast (https://open-meteo.com/en/docs). Keyless; blends national weather services."""
    id, label, kind, verified = "open-meteo", "Open-Meteo", "forecast", True
    key_help = "No key needed."

    async def forecast(self, place: dict[str, Any], units: str) -> dict[str, Any]:
        return await _get(self.label, "https://api.open-meteo.com/v1/forecast", params={
            "latitude": place["lat"], "longitude": place["lon"], "timezone": "auto", "forecast_days": 7,
            "temperature_unit": "fahrenheit" if units == "imperial" else "celsius",
            "wind_speed_unit": "mph" if units == "imperial" else "kmh",
            "precipitation_unit": "inch" if units == "imperial" else "mm",
            "current": _OM_CURRENT, "hourly": _OM_HOURLY, "daily": _OM_DAILY})


# OpenWeather condition ids → WMO weather codes.
def _owm_code(ident: Any) -> int | None:
    try:
        i = int(ident)
    except (TypeError, ValueError):
        return None
    if 200 <= i < 300:
        return 95
    if 300 <= i < 400:
        return 51 if i <= 301 else 53 if i <= 311 else 55
    if i == 511:
        return 66
    if 500 <= i < 520:
        return 61 if i == 500 else 63 if i == 501 else 65
    if 520 <= i < 600:
        return 80 if i == 520 else 81 if i == 521 else 82
    if 600 <= i < 700:
        return {600: 71, 601: 73, 602: 75, 620: 85, 621: 85, 622: 86}.get(i, 77 if i < 620 else 85)
    if 700 <= i < 800:
        return 45
    return {800: 0, 801: 1, 802: 2}.get(i, 3)


def normalise_openweather(data: dict[str, Any]) -> dict[str, Any]:
    """One Call 3.0 answer (units=metric) → the common shape, in °C, km/h, mm, metres."""
    offset = int(data.get("timezone_offset") or 0)
    shape = empty_shape()
    cur = data.get("current") or {}

    def code(entry: dict[str, Any]) -> int | None:
        weather = entry.get("weather") or [{}]
        return _owm_code(weather[0].get("id"))

    def kmh(v: Any) -> Any:
        return None if v is None else round(float(v) * 3.6, 1)

    if cur:
        sunrise, sunset, now = cur.get("sunrise"), cur.get("sunset"), cur.get("dt") or 0
        rain = (cur.get("rain") or {}).get("1h", 0) + (cur.get("snow") or {}).get("1h", 0)
        shape["current"] = {
            "time": local_iso(now, offset), "is_day": int(bool(sunrise and sunset and sunrise <= now < sunset)),
            "temperature_2m": cur.get("temp"), "apparent_temperature": cur.get("feels_like", cur.get("temp")),
            "relative_humidity_2m": cur.get("humidity"), "precipitation": rain, "weather_code": code(cur),
            "cloud_cover": cur.get("clouds"), "pressure_msl": cur.get("pressure"),
            "wind_speed_10m": kmh(cur.get("wind_speed")), "wind_direction_10m": cur.get("wind_deg"),
            "wind_gusts_10m": kmh(cur.get("wind_gust"))}
    for h in data.get("hourly") or []:
        pop = h.get("pop")
        add_hour(shape, local_iso(h.get("dt") or 0, offset), temperature_2m=h.get("temp"),
                 apparent_temperature=h.get("feels_like", h.get("temp")), relative_humidity_2m=h.get("humidity"),
                 precipitation_probability=None if pop is None else round(pop * 100),
                 precipitation=(h.get("rain") or {}).get("1h", 0) + (h.get("snow") or {}).get("1h", 0),
                 weather_code=code(h), wind_speed_10m=kmh(h.get("wind_speed")), uv_index=h.get("uvi"),
                 visibility=h.get("visibility"), dew_point_2m=h.get("dew_point"))
    for d in data.get("daily") or []:
        temp, feels, pop = d.get("temp") or {}, d.get("feels_like") or {}, d.get("pop")
        felt = [v for v in feels.values() if v is not None]
        rise = local_iso(d["sunrise"], offset) if d.get("sunrise") else None
        fall = local_iso(d["sunset"], offset) if d.get("sunset") else None
        add_day(shape, local_iso(d.get("dt") or 0, offset)[:10], weather_code=code(d),
                temperature_2m_max=temp.get("max"), temperature_2m_min=temp.get("min"),
                apparent_temperature_max=max(felt) if felt else temp.get("max"),
                apparent_temperature_min=min(felt) if felt else temp.get("min"), sunrise=rise, sunset=fall,
                daylight_duration=daylight_s(rise, fall), uv_index_max=d.get("uvi"),
                precipitation_sum=round((d.get("rain") or 0) + (d.get("snow") or 0), 1),
                precipitation_probability_max=None if pop is None else round(pop * 100),
                wind_speed_10m_max=kmh(d.get("wind_speed")), wind_gusts_10m_max=kmh(d.get("wind_gust")),
                wind_direction_10m_dominant=d.get("wind_deg"))
    shape["alerts"] = [{"title": clean_text(a.get("event"), 100), "severity": "warning",
                        "starts": local_iso(a["start"], offset) if a.get("start") else "",
                        "ends": local_iso(a["end"], offset) if a.get("end") else "",
                        "source": clean_text(a.get("sender_name"), 80), "description": clean_text(a.get("description"))}
                       for a in data.get("alerts") or [] if a.get("event")]
    return shape


class OpenWeather(Provider):
    """OpenWeather One Call API 3.0 (https://openweathermap.org/api/one-call-3): current, 48 h, 8 days, alerts."""
    id, label, kind, verified = "openweathermap", "OpenWeather", "forecast", True
    key_name = "openweathermap_key"
    key_help = "openweathermap.org → sign in → API keys; the One Call 3.0 plan has 1,000 free calls a day."

    async def forecast(self, place: dict[str, Any], units: str) -> dict[str, Any]:
        data = await _get(self.label, "https://api.openweathermap.org/data/3.0/onecall", params={
            "lat": place["lat"], "lon": place["lon"], "units": "metric", "exclude": "minutely", "appid": self.key()})
        return normalise_openweather(data)


_WAPI_CODES = {1000: 0, 1003: 2, 1006: 3, 1009: 3, 1030: 45, 1135: 45, 1147: 48, 1063: 61, 1180: 61, 1183: 61,
               1150: 51, 1153: 53, 1168: 56, 1171: 57, 1186: 63, 1189: 63, 1192: 65, 1195: 65, 1198: 66, 1201: 67,
               1240: 80, 1243: 81, 1246: 82, 1066: 71, 1210: 71, 1213: 71, 1216: 73, 1219: 73, 1222: 75, 1225: 75,
               1255: 85, 1258: 86, 1087: 95, 1273: 95, 1276: 95, 1279: 95, 1282: 95, 1069: 66, 1204: 66, 1207: 67}


def _clock_12(date: str, text: Any) -> str | None:
    try:
        return datetime.strptime(f"{date} {str(text).strip()}", "%Y-%m-%d %I:%M %p").strftime("%Y-%m-%dT%H:%M")
    except ValueError:
        return None


def normalise_weatherapi(data: dict[str, Any]) -> dict[str, Any]:
    """WeatherAPI.com forecast.json → the common shape (metric fields are used)."""
    shape = empty_shape()
    cur, loc = data.get("current") or {}, data.get("location") or {}

    def code(entry: dict[str, Any]) -> int | None:
        ident = (entry.get("condition") or {}).get("code")
        return None if ident is None else _WAPI_CODES.get(int(ident), 3)

    def metres(km: Any) -> Any:
        return None if km is None else float(km) * 1000

    if cur:
        shape["current"] = {
            "time": str(loc.get("localtime") or "").replace(" ", "T")[:16], "is_day": cur.get("is_day", 1),
            "temperature_2m": cur.get("temp_c"), "apparent_temperature": cur.get("feelslike_c", cur.get("temp_c")),
            "relative_humidity_2m": cur.get("humidity"), "precipitation": cur.get("precip_mm"),
            "weather_code": code(cur), "cloud_cover": cur.get("cloud"), "pressure_msl": cur.get("pressure_mb"),
            "wind_speed_10m": cur.get("wind_kph"), "wind_direction_10m": cur.get("wind_degree"),
            "wind_gusts_10m": cur.get("gust_kph")}
    for day in (data.get("forecast") or {}).get("forecastday") or []:
        date, d, astro = str(day.get("date")), day.get("day") or {}, day.get("astro") or {}
        hours = day.get("hour") or []
        for h in hours:
            add_hour(shape, str(h.get("time")).replace(" ", "T")[:16], temperature_2m=h.get("temp_c"),
                     apparent_temperature=h.get("feelslike_c", h.get("temp_c")), relative_humidity_2m=h.get("humidity"),
                     precipitation_probability=h.get("chance_of_rain"), precipitation=h.get("precip_mm"),
                     weather_code=code(h), wind_speed_10m=h.get("wind_kph"), uv_index=h.get("uv"),
                     visibility=metres(h.get("vis_km")), dew_point_2m=h.get("dewpoint_c"))
        feels = [h["feelslike_c"] for h in hours if h.get("feelslike_c") is not None]
        gusts = [h["gust_kph"] for h in hours if h.get("gust_kph") is not None]
        rise, fall = _clock_12(date, astro.get("sunrise")), _clock_12(date, astro.get("sunset"))
        add_day(shape, date, weather_code=code(d), temperature_2m_max=d.get("maxtemp_c"),
                temperature_2m_min=d.get("mintemp_c"), apparent_temperature_max=max(feels) if feels else d.get("maxtemp_c"),
                apparent_temperature_min=min(feels) if feels else d.get("mintemp_c"), sunrise=rise, sunset=fall,
                daylight_duration=daylight_s(rise, fall), uv_index_max=d.get("uv"),
                precipitation_sum=d.get("totalprecip_mm"), precipitation_probability_max=d.get("daily_chance_of_rain"),
                wind_speed_10m_max=d.get("maxwind_kph"), wind_gusts_10m_max=max(gusts) if gusts else None)
    shape["alerts"] = [{"title": clean_text(a.get("event") or a.get("headline"), 100),
                        "severity": "warning" if str(a.get("severity", "")).lower() in ("severe", "extreme") else "caution",
                        "starts": str(a.get("effective") or "")[:16], "ends": str(a.get("expires") or "")[:16],
                        "source": "WeatherAPI.com", "description": clean_text(a.get("desc") or a.get("headline"))}
                       for a in (data.get("alerts") or {}).get("alert") or [] if a.get("event") or a.get("headline")]
    return shape


class WeatherApi(Provider):
    """WeatherAPI.com forecast (https://www.weatherapi.com/docs/ — forecast.json with alerts)."""
    id, label, kind = "weatherapi", "WeatherAPI.com", "forecast"
    key_name = "weatherapi_key"
    key_help = "weatherapi.com → sign up → the key is on the account page (free plan: 3-day forecast)."

    async def forecast(self, place: dict[str, Any], units: str) -> dict[str, Any]:
        data = await _get(self.label, "https://api.weatherapi.com/v1/forecast.json", params={
            "key": self.key(), "q": f"{place['lat']},{place['lon']}", "days": 7, "aqi": "no", "alerts": "yes"})
        return normalise_weatherapi(data)


_TOMORROW_CODES = {1000: 0, 1100: 1, 1101: 2, 1102: 3, 1001: 3, 2000: 45, 2100: 45, 4000: 51, 4200: 61, 4001: 63,
                   4201: 65, 5001: 71, 5100: 71, 5000: 73, 5101: 75, 6000: 56, 6200: 66, 6001: 67, 6201: 67,
                   7000: 77, 7101: 77, 7102: 77, 8000: 95}


def normalise_tomorrow(data: dict[str, Any], offset: int) -> dict[str, Any]:
    """Tomorrow.io /v4/weather/forecast (units=metric: m/s, km, mm/h) → the common shape."""
    shape = empty_shape()
    lines = data.get("timelines") or {}

    def kmh(v: Any) -> Any:
        return None if v is None else round(float(v) * 3.6, 1)

    hourly = lines.get("hourly") or []
    for h in hourly:
        v = h.get("values") or {}
        add_hour(shape, local_iso(_parse_utc(h["time"]), offset), temperature_2m=v.get("temperature"),
                 apparent_temperature=v.get("temperatureApparent", v.get("temperature")),
                 relative_humidity_2m=v.get("humidity"), precipitation_probability=v.get("precipitationProbability"),
                 precipitation=v.get("rainIntensity"), weather_code=_TOMORROW_CODES.get(v.get("weatherCode"), 3),
                 wind_speed_10m=kmh(v.get("windSpeed")), uv_index=v.get("uvIndex"),
                 visibility=None if v.get("visibility") is None else v["visibility"] * 1000, dew_point_2m=v.get("dewPoint"))
    if hourly:
        v = hourly[0].get("values") or {}
        shape["current"] = {
            "time": shape["hourly"]["time"][0], "is_day": 1, "temperature_2m": v.get("temperature"),
            "apparent_temperature": v.get("temperatureApparent", v.get("temperature")),
            "relative_humidity_2m": v.get("humidity"), "precipitation": v.get("rainIntensity"),
            "weather_code": _TOMORROW_CODES.get(v.get("weatherCode"), 3), "cloud_cover": v.get("cloudCover"),
            "pressure_msl": v.get("pressureSeaLevel", v.get("pressureSurfaceLevel")),
            "wind_speed_10m": kmh(v.get("windSpeed")), "wind_direction_10m": v.get("windDirection"),
            "wind_gusts_10m": kmh(v.get("windGust"))}
    for d in lines.get("daily") or []:
        v = d.get("values") or {}
        rise = local_iso(_parse_utc(v["sunriseTime"]), offset) if v.get("sunriseTime") else None
        fall = local_iso(_parse_utc(v["sunsetTime"]), offset) if v.get("sunsetTime") else None
        add_day(shape, local_iso(_parse_utc(d["time"]) + 43200, offset)[:10],
                weather_code=_TOMORROW_CODES.get(v.get("weatherCodeMax"), 3), temperature_2m_max=v.get("temperatureMax"),
                temperature_2m_min=v.get("temperatureMin"),
                apparent_temperature_max=v.get("temperatureApparentMax", v.get("temperatureMax")),
                apparent_temperature_min=v.get("temperatureApparentMin", v.get("temperatureMin")),
                sunrise=rise, sunset=fall, daylight_duration=daylight_s(rise, fall), uv_index_max=v.get("uvIndexMax"),
                precipitation_sum=v.get("rainAccumulationSum"),
                precipitation_probability_max=v.get("precipitationProbabilityMax"),
                wind_speed_10m_max=kmh(v.get("windSpeedMax")), wind_gusts_10m_max=kmh(v.get("windGustMax")))
    if shape["current"] and shape["daily"]["sunrise"] and shape["daily"]["sunrise"][0]:
        now = shape["current"]["time"]
        shape["current"]["is_day"] = int(shape["daily"]["sunrise"][0] <= now < (shape["daily"]["sunset"][0] or now))
    return shape


class Tomorrow(Provider):
    """Tomorrow.io Weather Forecast API (https://docs.tomorrow.io/reference/weather-forecast)."""
    id, label, kind = "tomorrow", "Tomorrow.io", "forecast"
    key_name = "tomorrow_key"
    key_help = "app.tomorrow.io → Development → API keys (free plan available)."

    async def forecast(self, place: dict[str, Any], units: str) -> dict[str, Any]:
        data = await _get(self.label, "https://api.tomorrow.io/v4/weather/forecast", params={
            "location": f"{place['lat']},{place['lon']}", "units": "metric", "apikey": self.key()})
        return normalise_tomorrow(data, offset_for(place))


def _vc_code(icon: Any) -> int:
    text = str(icon or "")
    for word, code in (("thunder", 95), ("snow", 73), ("showers", 80), ("rain", 63), ("fog", 45),
                       ("partly-cloudy", 2), ("cloudy", 3), ("wind", 1), ("clear", 0)):
        if word in text:
            return code
    return 3


def normalise_visualcrossing(data: dict[str, Any]) -> dict[str, Any]:
    """Visual Crossing Timeline API (unitGroup=metric) → the common shape."""
    shape = empty_shape()
    days = data.get("days") or []
    cur = data.get("currentConditions") or {}
    today = str(days[0].get("datetime")) if days else datetime.now().date().isoformat()

    def at(date: str, clock: Any) -> str | None:
        return f"{date}T{str(clock)[:5]}" if clock else None

    if cur:
        now = at(today, cur.get("datetime")) or f"{today}T12:00"
        rise, fall = at(today, cur.get("sunrise")), at(today, cur.get("sunset"))
        shape["current"] = {
            "time": now, "is_day": int(bool(rise and fall and rise <= now < fall)) if rise and fall else 1,
            "temperature_2m": cur.get("temp"), "apparent_temperature": cur.get("feelslike", cur.get("temp")),
            "relative_humidity_2m": cur.get("humidity"), "precipitation": cur.get("precip") or 0.0,
            "weather_code": _vc_code(cur.get("icon")), "cloud_cover": cur.get("cloudcover"),
            "pressure_msl": cur.get("pressure"), "wind_speed_10m": cur.get("windspeed"),
            "wind_direction_10m": cur.get("winddir"), "wind_gusts_10m": cur.get("windgust")}
    for d in days:
        date = str(d.get("datetime"))
        for h in d.get("hours") or []:
            add_hour(shape, at(date, h.get("datetime")) or f"{date}T00:00", temperature_2m=h.get("temp"),
                     apparent_temperature=h.get("feelslike", h.get("temp")), relative_humidity_2m=h.get("humidity"),
                     precipitation_probability=h.get("precipprob"), precipitation=h.get("precip") or 0.0,
                     weather_code=_vc_code(h.get("icon")), wind_speed_10m=h.get("windspeed"), uv_index=h.get("uvindex"),
                     visibility=None if h.get("visibility") is None else h["visibility"] * 1000, dew_point_2m=h.get("dew"))
        rise, fall = at(date, d.get("sunrise")), at(date, d.get("sunset"))
        add_day(shape, date, weather_code=_vc_code(d.get("icon")), temperature_2m_max=d.get("tempmax"),
                temperature_2m_min=d.get("tempmin"), apparent_temperature_max=d.get("feelslikemax", d.get("tempmax")),
                apparent_temperature_min=d.get("feelslikemin", d.get("tempmin")), sunrise=rise, sunset=fall,
                daylight_duration=daylight_s(rise, fall), uv_index_max=d.get("uvindex"),
                precipitation_sum=d.get("precip") or 0.0, precipitation_probability_max=d.get("precipprob"),
                wind_speed_10m_max=d.get("windspeed"), wind_gusts_10m_max=d.get("windgust"),
                wind_direction_10m_dominant=d.get("winddir"))
    shape["alerts"] = [{"title": clean_text(a.get("event") or a.get("headline"), 100), "severity": "warning",
                        "starts": str(a.get("onset") or "")[:16], "ends": str(a.get("ends") or "")[:16],
                        "source": "Visual Crossing", "description": clean_text(a.get("description") or a.get("headline"))}
                       for a in data.get("alerts") or [] if a.get("event") or a.get("headline")]
    return shape


class VisualCrossing(Provider):
    """Visual Crossing Timeline Weather API (https://www.visualcrossing.com/resources/documentation/weather-api/timeline-weather-api/)."""
    id, label, kind = "visualcrossing", "Visual Crossing", "forecast"
    key_name = "visualcrossing_key"
    key_help = "visualcrossing.com → sign up → Account → Key (1,000 free records a day)."

    async def forecast(self, place: dict[str, Any], units: str) -> dict[str, Any]:
        data = await _get(self.label, "https://weather.visualcrossing.com/VisualCrossingWebServices/rest/services/"
                          f"timeline/{place['lat']},{place['lon']}", params={
                              "unitGroup": "metric", "key": self.key(), "include": "current,hours,days,alerts",
                              "iconSet": "icons2", "contentType": "json"})
        return normalise_visualcrossing(data)


def _metno_code(symbol: Any) -> int | None:
    text = str(symbol or "").split("_")[0]
    if not text:
        return None
    if "thunder" in text:
        return 95
    table = {"clearsky": 0, "fair": 1, "partlycloudy": 2, "cloudy": 3, "fog": 45, "lightrain": 61, "rain": 63,
             "heavyrain": 65, "lightrainshowers": 80, "rainshowers": 81, "heavyrainshowers": 82, "lightsleet": 66,
             "sleet": 66, "heavysleet": 67, "lightsleetshowers": 66, "sleetshowers": 66, "heavysleetshowers": 67,
             "lightsnow": 71, "snow": 73, "heavysnow": 75, "lightsnowshowers": 85, "snowshowers": 85,
             "heavysnowshowers": 86}
    return table.get(text, 3)


def normalise_metno(data: dict[str, Any], offset: int) -> dict[str, Any]:
    """MET Norway locationforecast/2.0/complete → the common shape. It has no sunrise, sunset or feels-like."""
    shape = empty_shape()
    series = (data.get("properties") or {}).get("timeseries") or []
    for entry in series:
        body = entry.get("data") or {}
        d = (body.get("instant") or {}).get("details") or {}
        ahead = body.get("next_1_hours") or body.get("next_6_hours") or {}
        details = ahead.get("details") or {}
        fog = d.get("fog_area_fraction")
        add_hour(shape, local_iso(_parse_utc(entry["time"]), offset), temperature_2m=d.get("air_temperature"),
                 apparent_temperature=d.get("air_temperature"), relative_humidity_2m=d.get("relative_humidity"),
                 precipitation_probability=details.get("probability_of_precipitation"),
                 precipitation=details.get("precipitation_amount"),
                 weather_code=_metno_code((ahead.get("summary") or {}).get("symbol_code")),
                 wind_speed_10m=None if d.get("wind_speed") is None else round(d["wind_speed"] * 3.6, 1),
                 uv_index=d.get("ultraviolet_index_clear_sky"),
                 visibility=None if fog is None else (1000.0 if fog > 50 else None),
                 dew_point_2m=d.get("dew_point_temperature"))
    if series:
        d = ((series[0].get("data") or {}).get("instant") or {}).get("details") or {}
        hourly = shape["hourly"]
        hour = int(hourly["time"][0][11:13])
        shape["current"] = {
            "time": hourly["time"][0], "is_day": int(6 <= hour < 18), "temperature_2m": d.get("air_temperature"),
            "apparent_temperature": d.get("air_temperature"), "relative_humidity_2m": d.get("relative_humidity"),
            "precipitation": hourly["precipitation"][0], "weather_code": hourly["weather_code"][0],
            "cloud_cover": d.get("cloud_area_fraction"), "pressure_msl": d.get("air_pressure_at_sea_level"),
            "wind_speed_10m": hourly["wind_speed_10m"][0], "wind_direction_10m": d.get("wind_from_direction"),
            "wind_gusts_10m": None if d.get("wind_speed_of_gust") is None else round(d["wind_speed_of_gust"] * 3.6, 1)}
    days_from_hours(shape)
    return shape


class MetNorway(Provider):
    """MET Norway Locationforecast 2.0 (https://api.met.no/weatherapi/locationforecast/2.0/documentation).

    Keyless and worldwide; its terms require a descriptive User-Agent, which every request here carries.
    """
    id, label, kind, verified = "metno", "MET Norway (yr.no)", "forecast", True
    key_help = "No key needed."
    note = "No sunrise, sunset or feels-like temperature; days are built from the hourly forecast."

    async def forecast(self, place: dict[str, Any], units: str) -> dict[str, Any]:
        data = await _get(self.label, "https://api.met.no/weatherapi/locationforecast/2.0/complete", params={
            "lat": round(float(place["lat"]), 4), "lon": round(float(place["lon"]), 4)})
        return normalise_metno(data, offset_for(place))


class ImdNote(Provider):
    """India Meteorological Department: listed so the Connections panel can say why it is not offered."""
    id, label, kind = "imd", "India Meteorological Department", "forecast"
    regions = frozenset({"IN"})
    key_help = "Not available."
    note = ("IMD publishes forecasts on mausam.imd.gov.in but offers no stable public API that an app can register "
            "for, so Jarvis does not read it. Indian forecasts come from the other providers.")

    def configured(self) -> bool:
        return False


# -- air quality ---------------------------------------------------------------------------------------------

_OM_AIR_CURRENT = ("us_aqi,european_aqi,pm10,pm2_5,carbon_monoxide,nitrogen_dioxide,sulphur_dioxide,ozone,ammonia,"
                   "dust,us_aqi_pm2_5,us_aqi_pm10,us_aqi_nitrogen_dioxide,us_aqi_ozone,us_aqi_sulphur_dioxide,"
                   "us_aqi_carbon_monoxide")
_OM_AIR_HOURLY = "us_aqi,pm2_5,pm10,nitrogen_dioxide,ozone,sulphur_dioxide,carbon_monoxide,ammonia"


def _station(provider: str, name: str, lat: float | None, lon: float | None, place: dict[str, Any],
             observed: str = "") -> dict[str, Any]:
    far = None
    if lat is not None and lon is not None:
        far = round(distance_km(float(place["lat"]), float(place["lon"]), float(lat), float(lon)), 1)
    return {"provider": provider, "kind": "station", "station": clean_text(name, 100), "distance_km": far,
            "observed_at": observed}


class OpenMeteoAir(Provider):
    """Open-Meteo Air Quality API (https://open-meteo.com/en/docs/air-quality-api): the CAMS model, hourly.

    One day of history is requested so the Indian index can use proper 24-hour and 8-hour means.
    """
    id, label, kind, verified = "open-meteo-air", "Open-Meteo (CAMS model)", "air", True
    key_help = "No key needed."

    async def air(self, place: dict[str, Any]) -> dict[str, Any]:
        data = await _get(self.label, "https://air-quality-api.open-meteo.com/v1/air-quality", params={
            "latitude": place["lat"], "longitude": place["lon"], "timezone": "auto", "forecast_days": 2,
            "past_days": 1, "current": _OM_AIR_CURRENT, "hourly": _OM_AIR_HOURLY})
        data["_source"] = {"provider": self.id, "kind": "model", "station": "", "distance_km": None,
                           "observed_at": str((data.get("current") or {}).get("time") or "")}
        return data


_WAQI_KEYS = {"pm25": "pm2_5", "pm10": "pm10", "no2": "no2", "o3": "o3", "so2": "so2", "co": "co"}


def normalise_waqi(payload: dict[str, Any], place: dict[str, Any]) -> dict[str, Any]:
    """WAQI feed → the air shape. Its `iaqi` values are US sub-indices, so concentrations are worked back."""
    if payload.get("status") != "ok" or not isinstance(payload.get("data"), dict):
        raise ToolError("WAQI: " + clean_text(payload.get("data") or payload.get("message") or "no data", 80))
    data = payload["data"]
    subs: dict[str, float | None] = {}
    for theirs, ours in _WAQI_KEYS.items():
        value = (data.get("iaqi") or {}).get(theirs, {}).get("v")
        if isinstance(value, (int, float)):
            subs[ours] = float(value)
    conc = {p: concentration_from_us(p, v) for p, v in subs.items()}
    aqi = data.get("aqi")
    shape = air_shape(conc, us_aqi=float(aqi) if isinstance(aqi, (int, float)) else None, us_subs=subs)
    geo = (data.get("city") or {}).get("geo") or [None, None]
    try:
        lat, lon = float(geo[0]), float(geo[1])
    except (TypeError, ValueError, IndexError):
        lat = lon = None
    shape["_source"] = _station("waqi", (data.get("city") or {}).get("name", ""), lat, lon, place,
                                str((data.get("time") or {}).get("s") or "").replace(" ", "T")[:16])
    shape["_derived"] = True  # concentrations come from indices, so other scales are estimates
    return shape


class Waqi(Provider):
    """World Air Quality Index project feed (https://aqicn.org/json-api/doc/ — geolocalized feed).

    Station based; in India it carries the CPCB and state-board monitors.
    """
    id, label, kind, verified, station = "waqi", "WAQI (aqicn.org)", "air", True, True
    key_name = "waqi_token"
    key_help = "aqicn.org/data-platform/token → enter an email address; the token arrives by mail (free)."

    async def air(self, place: dict[str, Any]) -> dict[str, Any]:
        payload = await _get(self.label, f"https://api.waqi.info/feed/geo:{place['lat']};{place['lon']}/",
                             params={"token": self.key()})
        return normalise_waqi(payload, place)


_CPCB_KEYS = {"PM2.5": "pm2_5", "PM10": "pm10", "NO2": "no2", "NH3": "nh3", "SO2": "so2", "CO": "co", "OZONE": "o3"}


def normalise_cpcb(payload: dict[str, Any], place: dict[str, Any]) -> dict[str, Any]:
    """data.gov.in real-time air quality records (one row per station and pollutant) → the nearest station."""
    stations: dict[str, dict[str, Any]] = {}
    for row in payload.get("records") or []:
        ours = _CPCB_KEYS.get(str(row.get("pollutant_id", "")).upper())
        try:
            value = float(row.get("pollutant_avg", row.get("avg_value")))
            lat, lon = float(row["latitude"]), float(row["longitude"])
        except (KeyError, TypeError, ValueError):
            continue
        if ours is None:
            continue
        entry = stations.setdefault(str(row.get("station")), {"lat": lat, "lon": lon, "values": {},
                                                               "when": str(row.get("last_update") or "")})
        entry["values"][ours] = value
    if not stations:
        raise ToolError("CPCB has no reading for this city right now.")
    here = (float(place["lat"]), float(place["lon"]))
    name, best = min(stations.items(), key=lambda kv: distance_km(*here, kv[1]["lat"], kv[1]["lon"]))
    averages = dict(best["values"])  # CPCB publishes averaged values; CO is in mg/m³, the rest in µg/m³
    conc = {p: (v * 1000 if p == "co" else v) for p, v in averages.items()}
    shape = air_shape(conc)
    shape["in_averages"] = averages
    try:
        observed = datetime.strptime(best["when"], "%d-%m-%Y %H:%M:%S").strftime("%Y-%m-%dT%H:%M")
    except ValueError:
        observed = ""
    shape["_source"] = _station("cpcb", name, best["lat"], best["lon"], place, observed)
    return shape


class Cpcb(Provider):
    """Central Pollution Control Board real-time AQI on India's open-data portal
    (https://www.data.gov.in/resource/real-time-air-quality-index-various-locations). Could not be opened while
    this was written, so the resource id and field names are from memory of that page."""
    id, label, kind, station = "cpcb", "CPCB (data.gov.in)", "air", True
    regions = frozenset({"IN"})
    key_name = "datagovin_key"
    key_help = "data.gov.in → register → My Account → API key (free)."
    RESOURCE = "3b01bcb8-0b14-4abf-b6f2-c1bfd384ba69"

    async def air(self, place: dict[str, Any]) -> dict[str, Any]:
        city = str(place.get("city") or str(place.get("name", "")).split(",")[0]).strip()
        if city.lower().startswith("new delhi"):
            city = "Delhi"
        payload = await _get(self.label, f"https://api.data.gov.in/resource/{self.RESOURCE}", params={
            "api-key": self.key(), "format": "json", "limit": 500, "filters[city]": city})
        return normalise_cpcb(payload, place)


_OPENAQ_KEYS = {"pm25": "pm2_5", "pm10": "pm10", "no2": "no2", "o3": "o3", "so2": "so2", "co": "co", "nh3": "nh3"}
_PPM_TO_UG = {"no2": 1880.0, "o3": 1960.0, "so2": 2620.0, "co": 1145.0, "nh3": 696.0}


def normalise_openaq(location: dict[str, Any], latest: dict[str, Any], place: dict[str, Any]) -> dict[str, Any]:
    """An OpenAQ v3 location and its latest values → the air shape (ppm and ppb become µg/m³)."""
    sensors = {s.get("id"): s.get("parameter") or {} for s in location.get("sensors") or []}
    conc: dict[str, float | None] = {}
    observed = ""
    for row in latest.get("results") or []:
        parameter = sensors.get(row.get("sensorsId"), {})
        ours = _OPENAQ_KEYS.get(str(parameter.get("name", "")).lower())
        value = row.get("value")
        if ours is None or not isinstance(value, (int, float)) or value < 0:
            continue
        unit = str(parameter.get("units", "")).lower()
        if unit == "ppm":
            value = value * _PPM_TO_UG.get(ours, 1.0)
        elif unit == "ppb":
            value = value * _PPM_TO_UG.get(ours, 1000.0) / 1000.0
        conc[ours] = round(float(value), 1)
        observed = max(observed, str((row.get("datetime") or {}).get("local") or "")[:16])
    if not conc:
        raise ToolError("OpenAQ has no recent reading near this place.")
    shape = air_shape(conc)
    coords = location.get("coordinates") or {}
    shape["_source"] = _station("openaq", location.get("name", ""), coords.get("latitude"), coords.get("longitude"),
                                place, observed)
    return shape


class OpenAq(Provider):
    """OpenAQ API v3 (https://docs.openaq.org/resources/locations): government and research monitors worldwide.
    The locations resource was checked; the `latest` sub-resource and the radius filter are written from the
    v3 reference without a live call."""
    id, label, kind, station = "openaq", "OpenAQ", "air", True
    key_name = "openaq_key"
    key_help = "explore.openaq.org → register → the API key is in account settings (free)."

    async def air(self, place: dict[str, Any]) -> dict[str, Any]:
        headers = {"X-API-Key": self.key()}
        found = await _get(self.label, "https://api.openaq.org/v3/locations", headers=headers, params={
            "coordinates": f"{place['lat']},{place['lon']}", "radius": 25000, "limit": 5})
        results = found.get("results") or []
        if not results:
            raise ToolError("OpenAQ has no monitor within 25 km.")
        here = (float(place["lat"]), float(place["lon"]))
        nearest = min(results, key=lambda r: distance_km(*here, (r.get("coordinates") or {}).get("latitude", 0),
                                                         (r.get("coordinates") or {}).get("longitude", 0)))
        latest = await _get(self.label, f"https://api.openaq.org/v3/locations/{int(nearest['id'])}/latest", headers=headers)
        return normalise_openaq(nearest, latest, place)


_IQAIR_MAIN = {"p2": "pm2_5", "p1": "pm10", "o3": "o3", "n2": "no2", "s2": "so2", "co": "co"}


def normalise_iqair(payload: dict[str, Any], place: dict[str, Any]) -> dict[str, Any]:
    """IQAir nearest_city → the air shape. It reports the US index and its main pollutant only."""
    if payload.get("status") != "success":
        raise ToolError("IQAir: " + clean_text((payload.get("data") or {}).get("message", "no data"), 80))
    data = payload.get("data") or {}
    pollution = (data.get("current") or {}).get("pollution") or {}
    aqi = pollution.get("aqius")
    main = _IQAIR_MAIN.get(str(pollution.get("mainus", "")))
    subs = {main: float(aqi)} if main and isinstance(aqi, (int, float)) else {}
    shape = air_shape({p: concentration_from_us(p, v) for p, v in subs.items()},
                      us_aqi=float(aqi) if isinstance(aqi, (int, float)) else None, us_subs=subs)
    coords = (data.get("location") or {}).get("coordinates") or [None, None]
    name = ", ".join(str(p) for p in (data.get("city"), data.get("state")) if p)
    shape["_source"] = _station("iqair", name, coords[1], coords[0], place, str(pollution.get("ts") or "")[:16])
    shape["_derived"] = True
    return shape


class IqAir(Provider):
    """IQAir AirVisual API (https://api-docs.iqair.com/ — nearest_city); written from the published reference."""
    id, label, kind, station = "iqair", "IQAir AirVisual", "air", True
    key_name = "iqair_key"
    key_help = "dashboard.iqair.com → API → create a Community key (free)."

    async def air(self, place: dict[str, Any]) -> dict[str, Any]:
        payload = await _get(self.label, "https://api.airvisual.com/v2/nearest_city", params={
            "lat": place["lat"], "lon": place["lon"], "key": self.key()})
        return normalise_iqair(payload, place)


def normalise_openweather_air(payload: dict[str, Any]) -> dict[str, Any]:
    """OpenWeather air pollution (µg/m³ components) → the air shape."""
    rows = payload.get("list") or []
    if not rows:
        raise ToolError("OpenWeather returned no air-quality reading.")
    comp = rows[0].get("components") or {}
    conc = {ours: comp.get(theirs) for theirs, ours in (("pm2_5", "pm2_5"), ("pm10", "pm10"), ("no2", "no2"),
                                                        ("o3", "o3"), ("so2", "so2"), ("co", "co"), ("nh3", "nh3"))}
    shape = air_shape(conc)
    shape["_source"] = {"provider": "openweathermap-air", "kind": "model", "station": "", "distance_km": None,
                        "observed_at": ""}
    return shape


class OpenWeatherAir(Provider):
    """OpenWeather Air Pollution API (https://openweathermap.org/api/air-pollution): a model, same key as the forecast."""
    id, label, kind = "openweathermap-air", "OpenWeather air pollution", "air"
    key_name = "openweathermap_key"
    key_help = "The same key as OpenWeather."

    async def air(self, place: dict[str, Any]) -> dict[str, Any]:
        payload = await _get(self.label, "https://api.openweathermap.org/data/2.5/air_pollution", params={
            "lat": place["lat"], "lon": place["lon"], "appid": self.key()})
        return normalise_openweather_air(payload)


_AIRNOW_KEYS = {"PM2.5": "pm2_5", "PM10": "pm10", "O3": "o3", "NO2": "no2", "SO2": "so2", "CO": "co"}


def normalise_airnow(rows: Any, place: dict[str, Any]) -> dict[str, Any]:
    """AirNow current observations (one row per pollutant, each a US index) → the air shape."""
    subs: dict[str, float | None] = {}
    area, lat, lon, observed = "", None, None, ""
    for row in rows if isinstance(rows, list) else []:
        ours = _AIRNOW_KEYS.get(str(row.get("ParameterName", "")).upper())
        if ours is None or not isinstance(row.get("AQI"), (int, float)) or row["AQI"] < 0:
            continue
        subs[ours] = float(row["AQI"])
        area, lat, lon = str(row.get("ReportingArea") or area), row.get("Latitude", lat), row.get("Longitude", lon)
        if row.get("DateObserved"):
            observed = f"{str(row['DateObserved']).strip()}T{int(row.get('HourObserved') or 0):02d}:00"
    if not subs:
        raise ToolError("AirNow has no observation near this place.")
    shape = air_shape({p: concentration_from_us(p, v) for p, v in subs.items()}, us_aqi=max(v for v in subs.values() if v is not None),
                      us_subs=subs)
    shape["_source"] = _station("airnow", area, lat, lon, place, observed)
    shape["_derived"] = True
    return shape


class AirNow(Provider):
    """US EPA AirNow (https://docs.airnowapi.org/ — current observations by latitude and longitude);
    written from the published reference."""
    id, label, kind, station = "airnow", "AirNow (US EPA)", "air", True
    regions = frozenset({"US", "CA", "MX"})
    key_name = "airnow_key"
    key_help = "docs.airnowapi.org → request an account; the key is on the account page (free)."

    async def air(self, place: dict[str, Any]) -> dict[str, Any]:
        rows = await _get(self.label, "https://www.airnowapi.org/aq/observation/latLong/current/", params={
            "format": "application/json", "latitude": place["lat"], "longitude": place["lon"], "distance": 25,
            "API_KEY": self.key()})
        return normalise_airnow(rows, place)


# -- official alerts -------------------------------------------------------------------------------------------

def normalise_nws(payload: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for feature in payload.get("features") or []:
        p = feature.get("properties") or {}
        if not p.get("event"):
            continue
        severe = str(p.get("severity", "")).lower() in ("severe", "extreme")
        out.append({"title": clean_text(p.get("event"), 100), "severity": "warning" if severe else "caution",
                    "starts": str(p.get("onset") or p.get("effective") or "")[:16],
                    "ends": str(p.get("ends") or p.get("expires") or "")[:16],
                    "source": clean_text(p.get("senderName") or "US National Weather Service", 80),
                    "description": clean_text(p.get("headline") or p.get("description"))})
    return out


class Nws(Provider):
    """US National Weather Service alerts (https://www.weather.gov/documentation/services-web-api — /alerts/active)."""
    id, label, kind, verified = "nws", "US National Weather Service", "alerts", True
    regions = frozenset({"US"})
    key_help = "No key needed."

    async def alerts(self, place: dict[str, Any]) -> list[dict[str, Any]]:
        payload = await _get(self.label, "https://api.weather.gov/alerts/active", params={
            "point": f"{round(float(place['lat']), 4)},{round(float(place['lon']), 4)}"},
            headers={"Accept": "application/geo+json"})
        return normalise_nws(payload)


class MeteoAlarmNote(Provider):
    """European national warnings (MeteoAlarm): listed so the panel can say why they are not read directly."""
    id, label, kind = "meteoalarm", "MeteoAlarm (Europe)", "alerts"
    regions = EUROPE
    key_help = "Not available."
    note = ("MeteoAlarm publishes one feed per country by region name, not by coordinates, so it is not read "
            "directly. European warnings arrive through OpenWeather, WeatherAPI.com or Visual Crossing when one "
            "of those keys is stored.")

    def configured(self) -> bool:
        return False


FORECAST: tuple[Provider, ...] = (OpenMeteo(), OpenWeather(), WeatherApi(), Tomorrow(), VisualCrossing(),
                                  MetNorway(), ImdNote())
AIR: tuple[Provider, ...] = (Waqi(), Cpcb(), AirNow(), OpenAq(), IqAir(), OpenWeatherAir(), OpenMeteoAir())
ALERTS: tuple[Provider, ...] = (Nws(), MeteoAlarmNote())
_BY_KIND = {"forecast": FORECAST, "air": AIR, "alerts": ALERTS}


def all_providers() -> list[Provider]:
    return [*FORECAST, *AIR, *ALERTS]


def order_for(code: str, kind: str = "forecast", explicit: list[str] | None = None) -> list[Provider]:
    """Providers of a kind in the order to try them for a country.

    Those that exist for that country come first (in India: WAQI and CPCB for air), then the worldwide ones in
    their listed order; providers that only serve other regions are left out. An explicit list of ids wins.
    """
    pool = _BY_KIND[kind]
    code = (code or "").upper()
    if explicit:
        by_id = {p.id: p for p in pool}
        chosen = [by_id[i] for i in explicit if i in by_id]
        return chosen + [p for p in pool if p not in chosen and p.serves(code)]
    home = [p for p in pool if p.regions != "global" and code in p.regions]
    india_first = [p for p in pool if p.id in ("waqi",)] if code == "IN" and kind == "air" else []
    rest = [p for p in pool if p.regions == "global" and p not in india_first]
    return [*india_first, *home, *rest]


def status() -> list[dict[str, Any]]:
    """Every provider with what it needs, for the Connections panel. Keys are never included."""
    return [p.status() for p in all_providers()]


async def _attempt(provider: Provider, call: Callable[[], Awaitable[Any]]) -> Any:
    try:
        result = await call()
        provider.error = ""
        return result
    except ToolError as exc:
        provider.error = str(exc)
    except Exception as exc:  # noqa: BLE001 - one provider's answer must never break the report
        provider.error = f"{provider.label} sent an answer that could not be used ({type(exc).__name__})."
        log.debug("%s failed", provider.id, exc_info=True)
    return None


async def fetch_forecast(place: dict[str, Any], units: str, explicit: list[str] | None = None
                         ) -> tuple[dict[str, Any], str]:
    """(forecast in the common shape, provider id). Tries each configured provider until one answers."""
    code = str(place.get("country_code") or "")
    errors = []
    for provider in order_for(code, "forecast", explicit):
        if not provider.configured() or not hasattr(provider, "forecast"):
            continue
        shape = await _attempt(provider, lambda p=provider: p.forecast(place, units))
        if shape and (shape.get("current") or {}).get("temperature_2m") is not None:
            if units == "imperial" and provider.id != "open-meteo":
                shape = to_imperial(shape)
            return shape, provider.id
        errors.append(provider.error or f"{provider.label} returned no forecast.")
    raise ToolError("No weather service returned a forecast. " + " ".join(errors[:2]))


def choose_air(candidates: list[tuple[str, dict[str, Any]]]) -> tuple[dict[str, Any], str] | None:
    """A station within range beats the model; the model beats a station that is far away."""
    stations = [(pid, a) for pid, a in candidates if a["_source"]["kind"] == "station"]
    models = [(pid, a) for pid, a in candidates if a["_source"]["kind"] == "model"]
    near = [(pid, a) for pid, a in stations
            if a["_source"]["distance_km"] is not None and a["_source"]["distance_km"] <= STATION_RANGE_KM]
    if near:
        pid, air = near[0]
    elif models:
        pid, air = models[0]
    elif stations:
        pid, air = min(stations, key=lambda c: c[1]["_source"]["distance_km"] or 1e9)
    else:
        return None
    return air, pid


async def fetch_air(place: dict[str, Any], explicit: list[str] | None = None) -> tuple[dict[str, Any] | None, str]:
    """(air quality in the common shape, provider id).

    Every configured provider is asked at once. The chosen reading supplies the current values; the hourly
    series for the charts and the 24-hour means comes from the model, which is the only source that has one.
    """
    code = str(place.get("country_code") or "")
    ordered = [p for p in order_for(code, "air", explicit) if p.configured() and hasattr(p, "air")]
    answers = await asyncio.gather(*(_attempt(p, lambda p=p: p.air(place)) for p in ordered))
    candidates = [(p.id, a) for p, a in zip(ordered, answers, strict=True) if a and a.get("_source")]
    picked = choose_air(candidates)
    if picked is None:
        return None, ""
    air, provider_id = picked
    model = next((a for pid, a in candidates if pid == "open-meteo-air"), None)
    if model is not None and air is not model:
        merged_current = {**(model.get("current") or {})}
        # A station that reports only some pollutants keeps the model's value for the others, but its own
        # index stands: it is what was measured.
        merged_current.update({k: v for k, v in (air.get("current") or {}).items() if v is not None and k != "time"})
        air = {**air, "current": merged_current, "hourly": model.get("hourly") or {},
               "current_units": model.get("current_units") or {}}
    return air, provider_id


async def fetch_alerts(place: dict[str, Any], from_forecast: list[dict[str, Any]], forecast_id: str
                       ) -> tuple[list[dict[str, Any]], str | None]:
    """Official warnings: those that came with the forecast, else a keyless national service for the country."""
    if from_forecast:
        return from_forecast[:MAX_ALERTS], forecast_id
    code = str(place.get("country_code") or "")
    for provider in order_for(code, "alerts"):
        if not provider.configured() or not hasattr(provider, "alerts") or provider.regions == "global":
            continue
        found = await _attempt(provider, lambda p=provider: p.alerts(place))
        if found is not None:
            return found[:MAX_ALERTS], provider.id
    return [], None


def source_text(forecast_id: str, air: dict[str, Any] | None) -> str:
    labels = {p.id: p.label for p in all_providers()}
    text = f"Weather: {labels.get(forecast_id, forecast_id)}"
    source = (air or {}).get("_source") or {}
    if source:
        name = labels.get(source.get("provider", ""), source.get("provider", ""))
        if source.get("kind") == "station":
            away = f", {source['distance_km']} km away" if source.get("distance_km") is not None else ""
            text += f". Air quality: measured at {source.get('station') or 'a monitoring station'}{away} ({name})"
        else:
            text += f". Air quality: {name}, a model for the area rather than a local sensor"
    return text + "."
