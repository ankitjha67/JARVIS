"""Calendar from subscription feeds.

Google Calendar, Outlook, iCloud and Samsung Calendar can each publish a private address that returns the
calendar in iCalendar (ICS) form. Reading that address needs no sign-in flow, so that is how Jarvis sees the
user's calendar. The address is itself a secret (anyone who has it can read the calendar), so it is kept in
the key store as `calendar_ics_1` … `calendar_ics_5` and never appears in settings, logs, errors or replies.

The feed is parsed here (no extra dependency): folded lines, time zones, all-day events, durations,
cancellations, and repeating events (daily, weekly, monthly, yearly, with exceptions and moved occurrences).
Event text comes from outside, so the tool that returns it is marked as tainted.
"""

from __future__ import annotations

import asyncio
import calendar as month_calendar
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field

from .. import secrets
from ..config import DATA_DIR
from ..policy import Tier
from .registry import Args, ToolError, tool

log = logging.getLogger(__name__)

VAULT_NAMES = tuple(f"calendar_ics_{n}" for n in range(1, 6))
_LABELS = DATA_DIR / "calendar_labels.json"  # names only, never addresses
MAX_BYTES = 5_000_000
CACHE_S = 900
MAX_STEPS = 4000  # ceiling on how far one repeating event is stepped, whatever its rule says
MAX_EVENTS = 20_000
NEEDS = ("In your calendar's settings, copy its private address in iCal format (Google Calendar: Settings → your "
         "calendar → “Secret address in iCal format”; Outlook: Settings → Calendar → Shared calendars → Publish; "
         "iCloud: share the calendar as a Public Calendar), then paste it into Settings → Keys under the name "
         "calendar_ics_1. Up to five calendars: calendar_ics_1 to calendar_ics_5. Never paste the address in chat.")

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_DURATION = re.compile(r"^([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")
_BYDAY = re.compile(r"^([+-]?\d{1,2})?(MO|TU|WE|TH|FR|SA|SU)$")
_WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}

# Outlook writes Windows zone names; these are the ones seen most often.
_WINDOWS_ZONES = {
    "India Standard Time": "Asia/Kolkata", "UTC": "UTC", "GMT Standard Time": "Europe/London",
    "Greenwich Standard Time": "Atlantic/Reykjavik", "W. Europe Standard Time": "Europe/Berlin",
    "Central Europe Standard Time": "Europe/Budapest", "Romance Standard Time": "Europe/Paris",
    "Central European Standard Time": "Europe/Warsaw", "E. Europe Standard Time": "Europe/Chisinau",
    "FLE Standard Time": "Europe/Kiev", "GTB Standard Time": "Europe/Bucharest",
    "Russian Standard Time": "Europe/Moscow", "Turkey Standard Time": "Europe/Istanbul",
    "Israel Standard Time": "Asia/Jerusalem", "Arabian Standard Time": "Asia/Dubai",
    "Arab Standard Time": "Asia/Riyadh", "Pakistan Standard Time": "Asia/Karachi",
    "Bangladesh Standard Time": "Asia/Dhaka", "SE Asia Standard Time": "Asia/Bangkok",
    "Singapore Standard Time": "Asia/Singapore", "China Standard Time": "Asia/Shanghai",
    "Tokyo Standard Time": "Asia/Tokyo", "Korea Standard Time": "Asia/Seoul",
    "AUS Eastern Standard Time": "Australia/Sydney", "E. Australia Standard Time": "Australia/Brisbane",
    "New Zealand Standard Time": "Pacific/Auckland", "Eastern Standard Time": "America/New_York",
    "Central Standard Time": "America/Chicago", "Mountain Standard Time": "America/Denver",
    "US Mountain Standard Time": "America/Phoenix", "Pacific Standard Time": "America/Los_Angeles",
    "Alaskan Standard Time": "America/Anchorage", "Hawaiian Standard Time": "Pacific/Honolulu",
    "Atlantic Standard Time": "America/Halifax", "E. South America Standard Time": "America/Sao_Paulo",
    "Argentina Standard Time": "America/Argentina/Buenos_Aires", "South Africa Standard Time": "Africa/Johannesburg",
    "Egypt Standard Time": "Africa/Cairo", "Sri Lanka Standard Time": "Asia/Colombo",
    "Nepal Standard Time": "Asia/Kathmandu",
}

# Zones with one offset all year, in minutes east of UTC: enough to place an event correctly when neither the
# feed nor this computer describes the zone (Python on Windows ships no zone database).
_FIXED_OFFSETS = {
    "UTC": 0, "Etc/UTC": 0, "Asia/Kolkata": 330, "Asia/Calcutta": 330, "Asia/Colombo": 330, "Asia/Kathmandu": 345,
    "Asia/Dhaka": 360, "Asia/Karachi": 300, "Asia/Dubai": 240, "Asia/Riyadh": 180, "Asia/Qatar": 180,
    "Asia/Bangkok": 420, "Asia/Jakarta": 420, "Asia/Ho_Chi_Minh": 420, "Asia/Singapore": 480,
    "Asia/Kuala_Lumpur": 480, "Asia/Manila": 480, "Asia/Shanghai": 480, "Asia/Hong_Kong": 480, "Asia/Taipei": 480,
    "Asia/Tokyo": 540, "Asia/Seoul": 540, "Australia/Brisbane": 600, "Europe/Moscow": 180, "Europe/Istanbul": 180,
    "Africa/Johannesburg": 120, "Africa/Lagos": 60, "Africa/Nairobi": 180, "America/Phoenix": -420,
    "America/Bogota": -300, "America/Lima": -300, "America/Argentina/Buenos_Aires": -180, "America/Sao_Paulo": -180,
    "Pacific/Honolulu": -600, "Atlantic/Reykjavik": 0,
}

Fetcher = Callable[[str], bytes]


class FeedZone(tzinfo):
    """A time zone as the feed itself defines it (VTIMEZONE): offsets and the yearly rules for changing them."""

    def __init__(self, name: str, observances: list[tuple[datetime, timedelta, timedelta, dict[str, str]]]) -> None:
        self.name = name
        self._observances = observances  # (first onset as wall time, offset before, offset after, yearly rule)

    def _onsets(self, year: int) -> list[tuple[datetime, timedelta, timedelta]]:
        """Every change of offset in a year: (wall-clock moment in the old offset, old offset, new offset)."""
        out = []
        for first, before, after, rule in self._observances:
            if rule.get("FREQ", "").upper() == "YEARLY" and year >= first.year:
                try:
                    month = int(rule.get("BYMONTH", first.month))
                except ValueError:
                    month = first.month
                for day in _month_days(year, month, rule, first.day) if (rule.get("BYDAY") or rule.get("BYMONTHDAY")) else [first.day]:
                    out.append((datetime(year, month, day, first.hour, first.minute), before, after))
            elif not rule or first.year == year:
                out.append((first, before, after))  # a one-off change stays in force until a later one
        return out

    def _offset(self, moment: datetime, utc: bool) -> timedelta:
        best: tuple[datetime, timedelta] | None = None
        for year in (moment.year - 1, moment.year):
            for wall, before, after in self._onsets(year):
                at = wall - before if utc else wall
                if at <= moment and (best is None or at > best[0]):
                    best = (at, after)
        if best:
            return best[1]
        # Before the first change on record: whichever offset was in force before the earliest observance.
        return min(self._observances, key=lambda o: o[0])[1] if self._observances else timedelta()

    def utcoffset(self, dt: datetime | None) -> timedelta:
        return self._offset(dt.replace(tzinfo=None), utc=False) if dt else timedelta()

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta()

    def tzname(self, dt: datetime | None) -> str:
        return self.name

    def fromutc(self, dt: datetime) -> datetime:
        return dt + self._offset(dt.replace(tzinfo=None), utc=True)


def _zone(name: str, feed_zones: dict[str, tzinfo] | None = None) -> tzinfo | None:
    """A zone by name: this computer's database, then the feed's own definition, then a fixed offset.

    None (treated as local time) when nothing describes it.
    """
    name = name.strip().strip('"')
    iana = _WINDOWS_ZONES.get(name, name)
    try:
        return ZoneInfo(iana)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        pass
    if feed_zones and name in feed_zones:
        return feed_zones[name]
    if iana in _FIXED_OFFSETS:
        return timezone(timedelta(minutes=_FIXED_OFFSETS[iana]), iana)
    return None


def _offset(value: str) -> timedelta | None:
    m = re.fullmatch(r"([+-])(\d{2})(\d{2})(\d{2})?", value.strip())
    if not m:
        return None
    span = timedelta(hours=int(m.group(2)), minutes=int(m.group(3)), seconds=int(m.group(4) or 0))
    return -span if m.group(1) == "-" else span


def feed_zones(lines: list[str]) -> dict[str, tzinfo]:
    """The time zones a feed defines for itself."""
    zones: dict[str, tzinfo] = {}
    name, part, parts = "", None, []
    for line in lines:
        key, _params, value = _split(line)
        upper = value.upper()
        if key == "BEGIN" and upper == "VTIMEZONE":
            name, parts = "", []
        elif key == "BEGIN" and upper in ("STANDARD", "DAYLIGHT"):
            part = {}
        elif key == "END" and upper in ("STANDARD", "DAYLIGHT") and part is not None:
            try:
                first = datetime.strptime(part.get("DTSTART", "")[:15], "%Y%m%dT%H%M%S")
            except ValueError:
                first = None
            before, after = _offset(part.get("TZOFFSETFROM", "")), _offset(part.get("TZOFFSETTO", ""))
            if first and before is not None and after is not None:
                rule = {k.upper(): v for k, _, v in (p.partition("=") for p in part.get("RRULE", "").split(";")) if v}
                parts.append((first, before, after, rule))
            part = None
        elif key == "END" and upper == "VTIMEZONE":
            if name and parts:
                zones[name] = FeedZone(name, parts)
            name, parts = "", []
        elif part is not None:
            part[key] = value
        elif key == "TZID":
            name = value.strip()
    return zones


@dataclass
class When:
    """A moment as the feed wrote it: wall-clock time, the zone it is in (None = local), and whether it is a day."""
    wall: datetime
    tz: tzinfo | None = None
    all_day: bool = False

    def local(self) -> datetime:
        if self.tz is None or self.all_day:
            return self.wall
        return self.wall.replace(tzinfo=self.tz).astimezone().replace(tzinfo=None)

    def in_zone(self, tz: tzinfo | None) -> datetime:
        """This moment as wall-clock time in another zone (used to line exceptions up with their series)."""
        if self.all_day or self.tz is tz:
            return self.wall
        aware = self.wall.replace(tzinfo=self.tz) if self.tz else self.wall.astimezone()
        return (aware.astimezone(tz) if tz else aware.astimezone()).replace(tzinfo=None)


@dataclass
class Event:
    uid: str
    title: str
    start: When
    length: timedelta
    location: str = ""
    rrule: dict[str, str] = field(default_factory=dict)
    exdates: list[When] = field(default_factory=list)
    recurrence_id: When | None = None


def _text(value: str, limit: int) -> str:
    value = value.replace("\\n", " ").replace("\\N", " ").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")
    return " ".join(_CONTROL.sub(" ", value).split())[:limit]


def unfold(data: bytes) -> list[str]:
    """Content lines with continuation lines (those starting with a space or tab) joined back on."""
    lines: list[str] = []
    for raw in data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        elif raw:
            lines.append(raw)
    return lines


def _split(line: str) -> tuple[str, dict[str, str], str]:
    """NAME;PARAM=x;PARAM="a:b":value → (NAME, params, value). A colon inside quotes is not the separator."""
    quoted, cut = False, -1
    for i, ch in enumerate(line):
        if ch == '"':
            quoted = not quoted
        elif ch == ":" and not quoted:
            cut = i
            break
    if cut < 0:
        return line.upper(), {}, ""
    head, value = line[:cut], line[cut + 1:]
    parts = re.split(r';(?=(?:[^"]*"[^"]*")*[^"]*$)', head)
    params = {}
    for part in parts[1:]:
        key, _, val = part.partition("=")
        params[key.upper()] = val.strip('"')
    return parts[0].upper(), params, value


def _when(value: str, params: dict[str, str], zones: dict[str, tzinfo] | None = None) -> When | None:
    value = value.strip()
    try:
        if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", value):
            return When(datetime.strptime(value[:8], "%Y%m%d"), None, True)
        wall = datetime.strptime(value[:15], "%Y%m%dT%H%M%S")
    except ValueError:
        return None
    if value.endswith("Z"):
        return When(wall, timezone.utc)
    return When(wall, _zone(params["TZID"], zones) if params.get("TZID") else None)


def _duration(value: str) -> timedelta | None:
    m = _DURATION.match(value.strip())
    if not m:
        return None
    weeks, days, hours, minutes, seconds = (int(g or 0) for g in m.groups()[1:])
    span = timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)
    return -span if m.group(1) == "-" else span


def parse(data: bytes) -> list[Event]:
    """Every usable event in a feed. Cancelled events and ones without a start are left out."""
    events: list[Event] = []
    current: dict[str, Any] | None = None
    depth = 0  # alarms and other parts nested inside an event are skipped
    lines = unfold(data)
    zones = feed_zones(lines)
    for line in lines:
        name, params, value = _split(line)
        if name == "BEGIN":
            if value.upper() == "VEVENT" and current is None:
                current = {"exdates": []}
            elif current is not None:
                depth += 1
            continue
        if name == "END":
            if current is not None and depth:
                depth -= 1
            elif current is not None and value.upper() == "VEVENT":
                event = _build(current)
                if event:
                    events.append(event)
                    if len(events) >= MAX_EVENTS:
                        break
                current = None
            continue
        if current is None or depth:
            continue
        if name in ("DTSTART", "DTEND", "RECURRENCE-ID"):
            current[name] = _when(value, params, zones)
        elif name == "EXDATE":
            current["exdates"] += [w for w in (_when(v, params, zones) for v in value.split(",")) if w]
        elif name == "RRULE":
            current["RRULE"] = {k.upper(): v for k, _, v in (p.partition("=") for p in value.split(";")) if v}
        elif name in ("SUMMARY", "LOCATION", "UID", "STATUS", "DURATION"):
            current[name] = value
    return events


def _build(raw: dict[str, Any]) -> Event | None:
    start: When | None = raw.get("DTSTART")
    if start is None or str(raw.get("STATUS", "")).upper() == "CANCELLED":
        return None
    end: When | None = raw.get("DTEND")
    if end is not None:
        length = end.in_zone(start.tz) - start.wall
    else:
        length = _duration(str(raw.get("DURATION", ""))) or (timedelta(days=1) if start.all_day else timedelta())
    if length < timedelta():
        length = timedelta()
    return Event(uid=str(raw.get("UID", ""))[:300], title=_text(str(raw.get("SUMMARY", "")), 200) or "(no title)",
                 start=start, length=length, location=_text(str(raw.get("LOCATION", "")), 200),
                 rrule=raw.get("RRULE") or {}, exdates=raw["exdates"], recurrence_id=raw.get("RECURRENCE-ID"))


def _add_months(year: int, month: int, count: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + count
    return index // 12, index % 12 + 1


def _month_days(year: int, month: int, rule: dict[str, str], default_day: int) -> list[int]:
    """The days of one month a monthly or yearly rule picks."""
    last = month_calendar.monthrange(year, month)[1]
    if rule.get("BYMONTHDAY"):
        days = []
        for part in rule["BYMONTHDAY"].split(","):
            try:
                n = int(part)
            except ValueError:
                continue
            day = n if n > 0 else last + 1 + n
            if 1 <= day <= last:
                days.append(day)
        return sorted(set(days))
    if rule.get("BYDAY"):
        days = []
        for part in rule["BYDAY"].split(","):
            m = _BYDAY.match(part.strip().upper())
            if not m:
                continue
            matching = [d for d in range(1, last + 1) if date(year, month, d).weekday() == _WEEKDAYS[m.group(2)]]
            if m.group(1):
                n = int(m.group(1))
                if n and abs(n) <= len(matching):
                    days.append(matching[n - 1] if n > 0 else matching[n])
            else:
                days += matching
        return sorted(set(days))
    return [default_day] if default_day <= last else []


def occurrences(event: Event, window_start: datetime, window_end: datetime) -> Iterator[datetime]:
    """Start times (wall clock, in the event's own zone) of a repeating event that could fall in the window.

    `window_start` / `window_end` are in the event's zone too. Rules are stepped in wall-clock time so a 9 am
    meeting stays at 9 am across a daylight-saving change.
    """
    rule, first = event.rrule, event.start.wall
    freq = rule.get("FREQ", "").upper()
    try:
        interval = max(1, int(rule.get("INTERVAL", "1")))
        count = int(rule["COUNT"]) if rule.get("COUNT") else None
    except ValueError:
        return
    until: datetime | None = None
    if rule.get("UNTIL"):
        parsed = _when(rule["UNTIL"], {})
        if parsed:
            until = parsed.in_zone(event.start.tz) if not parsed.all_day else parsed.wall + timedelta(days=1, seconds=-1)
    clock = first.time()
    earliest = window_start - event.length

    def periods() -> Iterator[list[datetime]]:
        """Candidate starts, one batch per repeat period, in order."""
        skip = 0
        if count is None:  # without a COUNT nothing depends on earlier occurrences: jump close to the window
            if freq == "DAILY":
                skip = max(0, (earliest - first).days // interval - 1)
            elif freq == "WEEKLY":
                skip = max(0, (earliest - first).days // (7 * interval) - 1)
            elif freq == "MONTHLY":
                skip = max(0, ((earliest.year - first.year) * 12 + earliest.month - first.month) // interval - 1)
            elif freq == "YEARLY":
                skip = max(0, (earliest.year - first.year) // interval - 1)
        n = skip
        while True:
            if freq == "DAILY":
                yield [first + timedelta(days=n * interval)]
            elif freq == "WEEKLY":
                monday = (first - timedelta(days=first.weekday())).date() + timedelta(weeks=n * interval)
                wanted = sorted({_WEEKDAYS[m.group(2)] for m in (_BYDAY.match(p.strip().upper()) for p in
                                 rule.get("BYDAY", "").split(",")) if m}) or [first.weekday()]
                yield [datetime.combine(monday + timedelta(days=d), clock) for d in wanted]
            elif freq == "MONTHLY":
                year, month = _add_months(first.year, first.month, n * interval)
                yield [datetime.combine(date(year, month, d), clock) for d in _month_days(year, month, rule, first.day)]
            elif freq == "YEARLY":
                year = first.year + n * interval
                months = [int(m) for m in rule.get("BYMONTH", "").split(",") if m.isdigit() and 1 <= int(m) <= 12] or [first.month]
                batch = []
                for month in months:
                    picked = _month_days(year, month, rule, first.day) if (rule.get("BYDAY") or rule.get("BYMONTHDAY")) \
                        else ([first.day] if first.day <= month_calendar.monthrange(year, month)[1] else [])
                    batch += [datetime.combine(date(year, month, d), clock) for d in picked]
                yield sorted(batch)
            else:
                return
            n += 1

    produced = 0
    for step, batch in enumerate(periods()):
        if step >= MAX_STEPS:
            return
        for start in batch:
            if start < first:
                continue
            if until is not None and start > until:
                return
            produced += 1
            if count is not None and produced > count:
                return
            if start >= window_end:
                return
            if start >= earliest:
                yield start


def expand(events: list[Event], window_start: datetime, window_end: datetime) -> list[tuple[datetime, datetime, Event]]:
    """(local start, local end, event) for everything overlapping the local-time window, repeats included."""
    moved: dict[str, list[When]] = {}
    for event in events:
        if event.recurrence_id is not None and event.uid:
            moved.setdefault(event.uid, []).append(event.recurrence_id)
    out: list[tuple[datetime, datetime, Event]] = []

    def emit(start: When, event: Event) -> None:
        begin = start.local()
        finish = begin + event.length if start.all_day or start.tz is None else \
            When(start.wall + event.length, start.tz).local()
        if finish > window_start and begin < window_end or (begin == finish and window_start <= begin < window_end):
            out.append((begin, finish, event))

    for event in events:
        if not event.rrule or event.recurrence_id is not None:
            emit(event.start, event)
            continue
        tz, all_day = event.start.tz, event.start.all_day
        skipped = {w.in_zone(tz) for w in [*event.exdates, *moved.get(event.uid, [])]}
        skipped_days = {w.wall.date() for w in [*event.exdates, *moved.get(event.uid, [])] if w.all_day}
        # The window in the event's own zone, widened by a day so no zone offset can hide an occurrence.
        lo = When(window_start - timedelta(days=1)).in_zone(tz)
        hi = When(window_end + timedelta(days=1)).in_zone(tz)
        for start in occurrences(event, lo, hi):
            if start in skipped or start.date() in skipped_days:
                continue
            emit(When(start, tz, all_day), event)
    out.sort(key=lambda item: (item[0], item[2].title))
    return out


# -- feeds --------------------------------------------------------------------------------------------

def _fetch(url: str) -> bytes:
    """Download one feed. Https and public addresses only; nothing here may put the address in an error."""
    import httpx

    from . import situation_tools

    situation_tools.check_url(url)
    with httpx.Client(timeout=15, follow_redirects=True, max_redirects=3,
                      headers={"User-Agent": "calendar-reader/1.0", "Accept": "text/calendar, */*;q=0.5"}) as client:
        with client.stream("GET", url) as response:
            response.raise_for_status()
            if response.url.scheme != "https":
                raise ToolError("The calendar address redirected away from https.")
            situation_tools.check_url(str(response.url))
            chunks, size = [], 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ToolError("The calendar is larger than 5 MB and was not read.")
                chunks.append(chunk)
    return b"".join(chunks)


fetcher: Fetcher = _fetch  # tests replace this
_cache: dict[str, tuple[float, str, list[Event]]] = {}  # vault name -> (when, fingerprint of the address, events)
_status: dict[str, Any] = {"errors": {}, "last_sync": None}
_lock = threading.Lock()


def normalise_address(url: str) -> str:
    """webcal:// is the same feed over https. Anything that is not https is refused."""
    url = url.strip()
    if url.lower().startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    if not url.lower().startswith("https://"):
        raise ToolError("A calendar address must start with https:// or webcal://.")
    return url


def _labels() -> dict[str, str]:
    try:
        data = json.loads(_LABELS.read_text("utf-8"))
        return {k: str(v)[:60] for k, v in data.items() if k in VAULT_NAMES} if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _configured() -> list[tuple[str, str]]:
    return [(name, url) for name in VAULT_NAMES if (url := secrets.get_key(name))]


def _reason(exc: Exception) -> str:
    """Why a feed failed, in words that cannot contain its address."""
    if isinstance(exc, ToolError):
        text = str(exc)
        return text if ("not allowed" in text or "5 MB" in text or "must start" in text or "https" in text) \
            else "its address could not be found"
    name = type(exc).__name__
    if "Timeout" in name:
        return "it did not answer in time"
    if "HTTPStatus" in name:
        code = getattr(getattr(exc, "response", None), "status_code", 0)
        return f"the calendar service answered with error {code}" if code else "the calendar service refused the request"
    return f"it could not be reached ({name})"


def _events_for(name: str, url: str) -> list[Event]:
    mark = str(hash(url))
    cached = _cache.get(name)
    if cached and cached[1] == mark and time.monotonic() - cached[0] < CACHE_S:
        return cached[2]
    try:
        events = parse(fetcher(normalise_address(url)))
        _status["errors"].pop(name, None)
        _status["last_sync"] = datetime.now().isoformat(timespec="seconds")
    except Exception as exc:  # noqa: BLE001 - a bad feed is reported, never raised, and never by its address
        reason = _reason(exc)
        _status["errors"][name] = reason
        log.warning("calendar feed %s failed: %s", name, reason)
        events = cached[2] if cached and cached[1] == mark else []  # yesterday's copy beats an empty calendar
        _cache[name] = (time.monotonic() - CACHE_S + 120, mark, events)  # try again in two minutes
        return events
    _cache[name] = (time.monotonic(), mark, events)
    return events


def events_between(start: datetime, end: datetime) -> list[dict[str, Any]]:
    """Events overlapping a local-time range, across every connected calendar. Blocking."""
    labels = _labels()
    out: list[dict[str, Any]] = []
    with _lock:
        for name, url in _configured():
            calendar_name = labels.get(name) or f"Calendar {name[-1]}"
            for begin, finish, event in expand(_events_for(name, url), start, end):
                all_day = event.start.all_day
                last = finish - timedelta(days=1) if all_day and finish > begin else finish
                out.append({"title": event.title,
                            "start": begin.date().isoformat() if all_day else begin.isoformat(timespec="minutes"),
                            "end": last.date().isoformat() if all_day else finish.isoformat(timespec="minutes"),
                            "all_day": all_day, "location": event.location, "calendar": calendar_name})
    out.sort(key=lambda e: (e["start"][:10], not e["all_day"], e["start"], e["title"]))
    return out


def upcoming(hours: float = 36, now: datetime | None = None) -> list[dict[str, Any]]:
    """What is on now or starts within `hours`. All-day events give dates (end = last day); others local times.

    Blocking (reads the feeds when the 15-minute copy is stale): call from a worker thread. Returns [] when no
    calendar is connected, and never raises for a feed that fails — see `status()`.
    """
    now = now or datetime.now()
    return events_between(now, now + timedelta(hours=hours))


def status() -> dict[str, Any]:
    feeds = len(_configured())
    return {"feeds": feeds, "errors": [f"{name}: {reason}" for name, reason in sorted(_status["errors"].items())],
            "last_sync": _status["last_sync"], "needs": "" if feeds else NEEDS}


def set_label(name: str, label: str) -> None:
    """Give a connected calendar a display name (stored apart from its address)."""
    if name not in VAULT_NAMES:
        raise ToolError(f"Calendars are named {VAULT_NAMES[0]} to {VAULT_NAMES[-1]}.")
    labels = _labels()
    labels[name] = _text(label, 60)
    _LABELS.parent.mkdir(parents=True, exist_ok=True)
    _LABELS.write_text(json.dumps(labels, ensure_ascii=False), "utf-8")


class CalendarEventsArgs(Args):
    days: int = Field(7, ge=1, le=60, description="How many days ahead to look")
    from_date: str = Field("", pattern=r"^(\d{4}-\d{2}-\d{2})?$", description="Start date (YYYY-MM-DD); empty means now")


@tool("calendar_events", "Events on the user's connected calendars (Google, Outlook, iCloud, Samsung via their "
      "private iCal address) for the coming days, repeats included.",
      CalendarEventsArgs, Tier.T0, taints=True, summary=lambda a: f"Calendar: next {a.days} days")
async def calendar_events(a: CalendarEventsArgs) -> dict:
    start = datetime.fromisoformat(a.from_date) if a.from_date else datetime.now()
    state = status()
    if not state["feeds"]:
        return {"events": [], "count": 0, "connected": 0, "how_to_connect": NEEDS}
    events = await asyncio.to_thread(events_between, start, start + timedelta(days=a.days))
    state = status()
    return {"events": events[:200], "count": len(events), "connected": state["feeds"], "problems": state["errors"]}


class CalendarFeedsArgs(Args):
    label_for: str = Field("", pattern=r"^(calendar_ics_[1-5])?$", description="A connected calendar to name")
    label: str = Field("", max_length=60, description="The name to show for it, e.g. Work")


@tool("calendar_feeds", "How many calendars are connected, any that are failing, and how to connect one. "
      "The calendar address is pasted into Settings → Keys by the user; never ask for it in chat.",
      CalendarFeedsArgs, Tier.T0, summary=lambda a: f"Name {a.label_for}" if a.label_for else "Calendar connections")
async def calendar_feeds(a: CalendarFeedsArgs) -> dict:
    if a.label_for and a.label:
        set_label(a.label_for, a.label)
    state = status()
    labels = _labels()
    return {"connected": [{"name": name, "label": labels.get(name, "")} for name, _ in _configured()],
            "problems": state["errors"], "last_sync": state["last_sync"], "how_to_connect": NEEDS}
