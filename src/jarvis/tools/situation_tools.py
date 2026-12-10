"""Situation room: news and data feeds read on a schedule, with alerts and briefings (data/situation.db).

A feed is an RSS or Atom address, a JSON endpoint, a news API the user has a key for, or a manual feed that
tools push items into. Ready-made feeds by country, city and topic come from `news_sources`. The core
polls each feed at its interval, stores what is new, rates each item by its words and raises an alert when a
rule's keywords turn up often enough. Feed content is outside content: tools that return it are tainted.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import ipaddress
import json
import re
import socket
import sqlite3
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import Field

from ..config import DATA_DIR
from ..policy import Tier
from .registry import Args, ToolError, tool

_DB = DATA_DIR / "situation.db"
_lock = threading.Lock()
_conn: sqlite3.Connection | None = None
_conn_path: Path | None = None
MAX_FEED_BYTES = 2_000_000
MAX_ITEMS_PER_POLL = 40
KEEP_DAYS = 14

_WARNING = re.compile(r"(?i)\b(flood\w*|cyclone|hurricane|typhoon|tornado|earthquake|tsunami|wildfire|landslide|"
                      r"evacuat\w+|emergency|explosion|outbreak|red alert|curfew|dead|killed|collapse[sd]?)\b")
_CAUTION = re.compile(r"(?i)\b(storm|heavy rain|heatwave|heat wave|smog|outage|power cut|strike|closure|closed|"
                      r"delay\w*|disrupt\w+|warning|advisory|accident|crash|jam|protest|shortage|orange alert|"
                      r"yellow alert|recall)\b")
_KINDS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("weather", re.compile(r"(?i)\b(rain|storm|flood\w*|heat|cold|snow|cyclone|weather|monsoon|smog|aqi|fog)\b")),
    ("traffic", re.compile(r"(?i)\b(traffic|road|highway|metro|train|flight|airport|jam|closure|accident)\b")),
    ("business", re.compile(r"(?i)\b(market|stock|shares|economy|bank|rupee|dollar|inflation|earnings|startup|ipo)\b")),
    ("technology", re.compile(r"(?i)\b(ai|software|chip|app|cyber|data breach|google|apple|microsoft|openai)\b")),
    ("politics", re.compile(r"(?i)\b(election|minister|parliament|government|policy|court|president|senate)\b")),
    ("sport", re.compile(r"(?i)\b(cricket|football|match|tournament|league|olympic|score|cup)\b")),
    ("health", re.compile(r"(?i)\b(hospital|virus|vaccine|outbreak|disease|health)\b")),
)
# Hindi headlines: Devanagari words are matched as plain substrings (\b does not work around their vowel signs),
# Hinglish spellings as whole words.
_WARNING_HI = ("बाढ़", "बाढ", "भूकंप", "भूकम्प", "चक्रवात", "तूफान", "तूफ़ान", "सुनामी", "भूस्खलन", "आपातकाल",
               "विस्फोट", "धमाका", "मौत", "रेड अलर्ट", "कर्फ्यू")
_CAUTION_HI = ("जाम", "बंद", "हादसा", "दुर्घटना", "हड़ताल", "चेतावनी", "भारी बारिश", "लू", "कोहरा", "प्रदर्शन",
               "बिजली कटौती", "ऑरेंज अलर्ट", "येलो अलर्ट")
_WARNING_HINGLISH = re.compile(r"(?i)\b(baadh|baarh|bhookamp|bhukamp|chakravat|toofan|tufan|bhuskhalan|dhamaka)\b")
_CAUTION_HINGLISH = re.compile(r"(?i)\b(jaam|hadsa|haadsa|durghatna|hartal|hadtal|chetavani|kohra|bandh)\b")
_WEATHER_HI = ("बाढ़", "बाढ", "बारिश", "चक्रवात", "तूफान", "तूफ़ान", "कोहरा", "लू", "मानसून", "मौसम", "प्रदूषण")
_TRAFFIC_HI = ("जाम", "ट्रैफिक", "हादसा", "दुर्घटना", "सड़क", "मेट्रो", "ट्रेन", "उड़ान")
_TAG = re.compile(r"(?s)<[^>]+>")
_TOPIC = re.compile(r"[A-Za-z][A-Za-z'-]{3,}")
_TOPIC_STOP = frozenset("""about after again against amid also been before being between could first from have here
into just last more most much news next only other over said says since some than that their them then there these
they this those through today under very were what when where which while will with would year years your live
update updates latest report reports reported india indian times express world post daily""".split())


def _db() -> sqlite3.Connection:
    global _conn, _conn_path
    if _conn is None or _conn_path != _DB:
        _DB.parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(_DB, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.executescript("""
            CREATE TABLE IF NOT EXISTS feeds (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT NOT NULL, url TEXT NOT NULL DEFAULT '',
                interval_min INTEGER NOT NULL DEFAULT 30, tags TEXT NOT NULL DEFAULT '[]',
                active INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL, last_poll REAL NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '', item_count INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS items (
                id TEXT PRIMARY KEY, feed_id TEXT NOT NULL, guid TEXT NOT NULL, title TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '',
                published REAL NOT NULL, ingested REAL NOT NULL, severity TEXT NOT NULL DEFAULT 'info',
                kind TEXT NOT NULL DEFAULT 'general', UNIQUE(feed_id, guid));
            CREATE INDEX IF NOT EXISTS items_published ON items(published DESC);
            CREATE TABLE IF NOT EXISTS alerts (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, keywords TEXT NOT NULL DEFAULT '[]',
                min_severity TEXT NOT NULL DEFAULT 'info', threshold INTEGER NOT NULL DEFAULT 1,
                window_min INTEGER NOT NULL DEFAULT 60, active INTEGER NOT NULL DEFAULT 1,
                created REAL NOT NULL, last_triggered REAL NOT NULL DEFAULT 0, triggered_count INTEGER NOT NULL DEFAULT 0);
        """)
        # Databases made before news APIs existed lack these columns.
        have = {row["name"] for row in _conn.execute("PRAGMA table_info(feeds)").fetchall()}
        for column in ("provider", "query", "topic", "country"):
            if column not in have:
                _conn.execute(f"ALTER TABLE feeds ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        _conn.commit()
        _conn_path = _DB
    return _conn


def rate(title: str, summary: str = "") -> tuple[str, str]:
    """(severity, kind) from the words of an item."""
    text = f"{title}. {summary[:400]}"
    if _WARNING.search(text) or _WARNING_HINGLISH.search(text) or any(w in text for w in _WARNING_HI):
        severity = "warning"
    elif _CAUTION.search(text) or _CAUTION_HINGLISH.search(text) or any(w in text for w in _CAUTION_HI):
        severity = "caution"
    else:
        severity = "info"
    kind = next((name for name, pattern in _KINDS if pattern.search(text)), "")
    if not kind:
        lowered = text.lower()
        kind = ("weather" if any(w in text for w in _WEATHER_HI) or re.search(r"\b(baadh|baarh|toofan|chakravat|kohra)\b", lowered)
                else "traffic" if any(w in text for w in _TRAFFIC_HI) or re.search(r"\b(jaam|hadsa|haadsa)\b", lowered)
                else "general")
    return severity, kind


def clean(text: str, limit: int = 400) -> str:
    return " ".join(html.unescape(_TAG.sub(" ", text or "")).split())[:limit]


def check_url(url: str) -> str:
    """Only public http(s) addresses: a feed must not be a way to read services on this computer or network."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ToolError("A feed address must start with http:// or https://.")
    def local(ip: Any) -> bool:
        return bool(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast
                    or ip.is_unspecified)

    refusal = "Feeds on this computer or the local network are not allowed."
    host = parsed.hostname.strip("[]").lower()
    # A literal address or an obviously local name is judged here, without asking the system: on macOS even a
    # lookup of a local address raises the "find devices on local networks" prompt.
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if local(literal):
            raise ToolError(refusal)
        return url.strip()
    if host == "localhost" or host.endswith((".localhost", ".local", ".lan", ".home", ".internal", ".home.arpa"))             or "." not in host:
        raise ToolError(refusal)
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except OSError as exc:
        raise ToolError(f"The address {parsed.hostname} could not be found.") from exc
    for info in infos:
        if local(ipaddress.ip_address(info[4][0].split("%")[0])):
            raise ToolError(refusal)
    return url.strip()


def _when(text: str | None) -> float:
    if not text:
        return time.time()
    try:
        return parsedate_to_datetime(text).timestamp()
    except (TypeError, ValueError):
        pass
    try:
        return datetime.fromisoformat(text.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return time.time()


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def parse_feed(body: bytes) -> list[dict[str, Any]]:
    """Items from RSS 2.0, Atom or a JSON feed/array. Raises ToolError when it is none of those."""
    text = body.lstrip()
    if text[:1] in (b"{", b"["):
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise ToolError("The feed is not valid JSON.") from exc
        rows = data if isinstance(data, list) else (data.get("items") or data.get("articles") or
                                                    data.get("results") or data.get("data") or [])
        out = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            title = clean(str(row.get("title") or row.get("headline") or row.get("name") or ""), 300)
            if not title:
                continue
            link = str(row.get("url") or row.get("link") or row.get("external_url") or "")
            out.append({"guid": str(row.get("id") or link or title), "title": title, "url": link,
                        "summary": clean(str(row.get("summary") or row.get("description") or
                                             row.get("content_text") or "")),
                        "source": clean(str((row.get("source") or {}).get("name", "") if isinstance(
                            row.get("source"), dict) else row.get("source") or ""), 80),
                        "published": _when(str(row.get("date_published") or row.get("publishedAt") or
                                               row.get("published") or row.get("date") or "") or None)})
        return out
    try:
        root = ET.fromstring(body)  # noqa: S314 - expat ≥ 2.4.1 bounds entity expansion; the size is capped too
    except ET.ParseError as exc:
        raise ToolError("The address did not return an RSS, Atom or JSON feed.") from exc
    out = []
    for node in root.iter():
        if _local(node.tag) not in ("item", "entry"):
            continue
        fields: dict[str, str] = {}
        link = ""
        for child in node:
            name = _local(child.tag)
            if name == "link":
                link = link or (child.get("href") or (child.text or "")).strip()
            elif name == "source":
                fields["source"] = (child.text or "").strip()
            elif name not in fields:
                fields[name] = (child.text or "").strip()
        title = clean(fields.get("title", ""), 300)
        if not title:
            continue
        out.append({"guid": fields.get("guid") or fields.get("id") or link or title, "title": title, "url": link,
                    "summary": clean(fields.get("description") or fields.get("summary") or fields.get("content") or ""),
                    "source": clean(fields.get("source", ""), 80),
                    "published": _when(fields.get("pubdate") or fields.get("published") or fields.get("updated")
                                       or fields.get("date"))})
    return out


def store_items(feed_id: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Save the rows that are new for this feed and return them (with severity and kind)."""
    fresh: list[dict[str, Any]] = []
    now = time.time()
    with _lock:
        db = _db()
        for row in rows[:MAX_ITEMS_PER_POLL]:
            guid = hashlib.sha1(str(row["guid"]).encode("utf-8", "replace")).hexdigest()  # noqa: S324 - a dedupe key
            severity, kind = rate(row["title"], row.get("summary", ""))
            severity = row.get("severity") if row.get("severity") in ("info", "caution", "warning") else severity
            item = {"id": uuid.uuid4().hex[:10], "feed_id": feed_id, "guid": guid, "title": row["title"][:300],
                    "summary": row.get("summary", "")[:400], "url": row.get("url", "")[:500],
                    "source": row.get("source", "")[:80], "published": min(float(row.get("published") or now), now),
                    "ingested": now, "severity": severity, "kind": kind}
            done = db.execute("INSERT OR IGNORE INTO items (id, feed_id, guid, title, summary, url, source, "
                              "published, ingested, severity, kind) VALUES (:id,:feed_id,:guid,:title,:summary,"
                              ":url,:source,:published,:ingested,:severity,:kind)", item).rowcount
            if done:
                fresh.append(item)
        db.execute("UPDATE feeds SET item_count=(SELECT COUNT(*) FROM items WHERE feed_id=?) WHERE id=?",
                   (feed_id, feed_id))
        db.execute("DELETE FROM items WHERE ingested < ?", (now - KEEP_DAYS * 86400,))
        db.commit()
    return fresh


def _fetch(url: str) -> bytes:
    import httpx

    check_url(url)
    with httpx.Client(timeout=12, follow_redirects=True, max_redirects=3,
                      headers={"User-Agent": "feed-reader/1.0", "Accept": "application/rss+xml, application/atom+xml, "
                               "application/json, text/xml;q=0.9, */*;q=0.5"}) as client:
        with client.stream("GET", url) as response:
            response.raise_for_status()
            check_url(str(response.url))  # a redirect must not lead somewhere private either
            chunks, size = [], 0
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > MAX_FEED_BYTES:
                    raise ToolError("The feed is larger than 2 MB and was not read.")
                chunks.append(chunk)
    return b"".join(chunks)


def poll_feed(feed: dict[str, Any]) -> dict[str, Any]:
    """Read one feed now. Blocking: run in a worker thread."""
    error, fresh = "", []
    try:
        if feed.get("type") == "api":
            from .. import news_sources

            rows = news_sources.headlines(feed.get("provider", ""), feed.get("country", ""), feed.get("topic", ""),
                                          feed.get("query", ""), MAX_ITEMS_PER_POLL)
        else:
            rows = parse_feed(_fetch(feed["url"]))
        fresh = store_items(feed["id"], rows)
    except ToolError as exc:
        error = str(exc)
    except Exception as exc:  # noqa: BLE001 - network and parser errors are recorded on the feed, not raised
        error = f"{type(exc).__name__}: {str(exc)[:120]}"
    with _lock:
        _db().execute("UPDATE feeds SET last_poll=?, last_error=? WHERE id=?", (time.time(), error, feed["id"]))
        _db().commit()
    return {"feed": feed["name"], "new": len(fresh), "error": error, "items": fresh}


def feeds(active_only: bool = True) -> list[dict[str, Any]]:
    with _lock:
        rows = _db().execute("SELECT * FROM feeds" + (" WHERE active=1" if active_only else "") +
                             " ORDER BY created").fetchall()
    return [dict(r, tags=json.loads(r["tags"])) for r in rows]


def due_feeds(now: float | None = None) -> list[dict[str, Any]]:
    now = now or time.time()
    return [f for f in feeds() if _readable(f) and now - f["last_poll"] >= f["interval_min"] * 60]


def _readable(feed: dict[str, Any]) -> bool:
    """Feeds the core can read by itself: anything with an address, and news-API feeds."""
    return bool(feed["url"]) or feed.get("type") == "api"


def refresh(only_due: bool = False, parallel: int = 0) -> dict[str, Any]:
    """Poll feeds and check the alert rules.

    *parallel* > 0 polls that many feeds concurrently via a thread pool, which
    is much faster for a full refresh of 100+ feeds.
    """
    targets = due_feeds() if only_due else [f for f in feeds() if _readable(f)]
    if parallel > 0 and len(targets) > 1:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        results: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=min(parallel, len(targets))) as pool:
            futs = {pool.submit(poll_feed, f): f for f in targets}
            for fut in as_completed(futs):
                results.append(fut.result())
    else:
        results = [poll_feed(f) for f in targets]
    fresh = [item for r in results for item in r.pop("items")]
    return {"polled": len(results), "new_items": len(fresh), "results": results,
            "alerts": check_alerts() if fresh else [], "fresh": fresh[:20]}


def recent(hours: float = 24, tags: list[str] | None = None, limit: int = 50,
           min_severity: str = "info") -> list[dict[str, Any]]:
    levels = {"info": ("info", "caution", "warning"), "caution": ("caution", "warning"), "warning": ("warning",)}
    wanted = levels.get(min_severity, levels["info"])
    with _lock:
        rows = _db().execute(
            f"SELECT items.*, feeds.name AS feed, feeds.tags AS feed_tags FROM items JOIN feeds ON feeds.id=items.feed_id "
            f"WHERE items.published >= ? AND items.severity IN ({','.join('?' * len(wanted))}) "
            "ORDER BY items.published DESC LIMIT ?", (time.time() - hours * 3600, *wanted, limit * 3)).fetchall()
    out = []
    for r in rows:
        feed_tags = json.loads(r["feed_tags"])
        if tags and not set(tags) & set(feed_tags):
            continue
        out.append({"id": r["id"], "title": r["title"], "summary": r["summary"], "url": r["url"],
                    "source": r["source"] or r["feed"], "feed": r["feed"], "severity": r["severity"],
                    "kind": r["kind"], "time": datetime.fromtimestamp(r["published"]).isoformat(timespec="minutes")})
        if len(out) >= limit:
            break
    return out


def stats(items: list[dict[str, Any]]) -> dict[str, Any]:
    by_severity: dict[str, int] = {}
    by_kind: dict[str, int] = {}
    by_hour: dict[str, int] = {}
    for item in items:
        by_severity[item["severity"]] = by_severity.get(item["severity"], 0) + 1
        by_kind[item["kind"]] = by_kind.get(item["kind"], 0) + 1
        by_hour[item["time"][:13]] = by_hour.get(item["time"][:13], 0) + 1
    now = datetime.now()
    buckets = [("<1h", 1), ("1–3h", 3), ("3–6h", 6), ("6–12h", 12), ("12–24h", 24), ("24h+", 10**6)]
    fresh = {label: 0 for label, _ in buckets}
    words: dict[str, int] = {}
    for item in items:
        try:
            age = (now - datetime.fromisoformat(item["time"])).total_seconds() / 3600
        except ValueError:
            age = 10**6
        fresh[next(label for label, limit in buckets if age < limit)] += 1
        for word in {w.lower() for w in _TOPIC.findall(item["title"])}:
            if word not in _TOPIC_STOP:
                words[word] = words.get(word, 0) + 1
    recurring = sorted(((n, w) for w, n in words.items() if n >= 2), reverse=True)[:6]
    return {"by_severity": by_severity, "by_kind": by_kind,
            "by_hour": [{"hour": h, "count": n} for h, n in sorted(by_hour.items())],
            "freshness": [{"label": label, "count": fresh[label]} for label, _ in buckets],
            "recurring": [{"topic": w, "count": n} for n, w in recurring]}


def check_alerts() -> list[dict[str, Any]]:
    """Rules whose keywords appear in enough recent items. Each fires at most once per window."""
    now = time.time()
    fired: list[dict[str, Any]] = []
    with _lock:
        rules = [dict(r) for r in _db().execute("SELECT * FROM alerts WHERE active=1").fetchall()]
    for rule in rules:
        if now - rule["last_triggered"] < rule["window_min"] * 60:
            continue
        keywords = [k.lower() for k in json.loads(rule["keywords"])]
        matches = [i for i in recent(rule["window_min"] / 60, limit=200, min_severity=rule["min_severity"])
                   if not keywords or any(k in f"{i['title']} {i['summary']}".lower() for k in keywords)]
        if len(matches) >= rule["threshold"]:
            with _lock:
                _db().execute("UPDATE alerts SET last_triggered=?, triggered_count=triggered_count+1 WHERE id=?",
                              (now, rule["id"]))
                _db().commit()
            fired.append({"alert": rule["name"], "matches": len(matches),
                          "headlines": [m["title"] for m in matches[:3]]})
    return fired


def presets(city: str = "", country: str = "") -> list[dict[str, Any]]:
    """Feeds worth offering: the user's city first, then their country, then world and technology news.

    `country` is a name as location services give it ("India"); the catalogue in `news_sources` does the rest,
    with a generated news-search feed for any city or country it has no feeds for.
    """
    from .. import news_sources

    code = news_sources.country_code(country)
    listed = news_sources.catalogue(code, city, country_name=country if not code else "")
    # Two of the city's own papers, then the city's weather-and-traffic search, then the rest.
    city_feeds = [e for e in listed if e["city"] and not e.get("generated")]
    local = city_feeds[:2] + [e for e in listed if e["city"] and e.get("generated")] + city_feeds[2:]
    national = [e for e in listed if not e["city"] and e["country"] not in ("world", "")
                and "news" in e["topics"] and e["language"] in ("en", "")]
    searched = [e for e in listed if e.get("generated") and not e["city"]]
    world = [e for e in listed if e["country"] == "world" and e["id"] in ("w-bbc", "t-bbc-tech")]
    alerts = [e for e in listed if "alerts" in e["topics"] and e["country"] not in ("world", "")][:2]
    chosen = local[:4] + national[:4] + searched + alerts + world
    return [{"name": e["name"], "url": e["url"], "tags": e["topics"], "interval_minutes": e["interval_minutes"]}
            for e in chosen]


def add_feed(name: str, feed_type: str, url: str, interval_min: int, tags: list[str], *, provider: str = "",
             query: str = "", topic: str = "", country: str = "") -> dict[str, Any]:
    """Follow a feed. An "api" feed has no address: it names a news API (or none, for the best configured one)
    with an optional search, topic and two-letter country."""
    if feed_type == "api":
        from .. import news_sources

        if provider and provider not in news_sources.PROVIDERS:
            raise ToolError(f"There is no news provider called {provider}. "
                            f"Choose from: {', '.join(news_sources.PROVIDERS)}.")
        url, country = "", country.strip().upper()[:2]
    elif feed_type != "manual":
        url = check_url(url)
    with _lock:
        db = _db()
        if url and db.execute("SELECT 1 FROM feeds WHERE url=?", (url,)).fetchone():
            raise ToolError("That feed is already being followed.")
        if feed_type == "api" and db.execute(
                "SELECT 1 FROM feeds WHERE type='api' AND provider=? AND query=? AND topic=? AND country=?",
                (provider, query.strip(), topic.strip().lower(), country)).fetchone():
            raise ToolError("That feed is already being followed.")
        feed = {"id": uuid.uuid4().hex[:8], "name": name.strip(), "type": feed_type, "url": url,
                "interval_min": interval_min, "tags": json.dumps([t.lower() for t in tags][:8]),
                "created": time.time(), "provider": provider if feed_type == "api" else "",
                "query": query.strip()[:200] if feed_type == "api" else "",
                "topic": topic.strip().lower()[:40] if feed_type == "api" else "",
                "country": country if feed_type == "api" else ""}
        db.execute("INSERT INTO feeds (id, name, type, url, interval_min, tags, created, provider, query, topic, country) "
                   "VALUES (:id,:name,:type,:url,:interval_min,:tags,:created,:provider,:query,:topic,:country)", feed)
        db.commit()
    return dict(feed, tags=json.loads(feed["tags"]))


def _notify() -> None:
    from . import context

    hub = getattr(context, "_hub", None)
    if hub is not None and hasattr(hub, "desk_changed"):
        hub.desk_changed()


class FeedAddArgs(Args):
    name: str = Field(..., min_length=1, max_length=100, description="Feed name")
    feed_type: Literal["rss", "json", "api", "manual"] = Field("rss", description="rss covers RSS and Atom; api reads a news API the user has a key for; manual feeds are filled with situation_ingest")
    url: str = Field("", max_length=500, description="Public feed address (not needed for an api or manual feed)")
    provider: str = Field("", max_length=20, pattern=r"^[a-z]*$", description="For an api feed: newsdata, gnews, currents, mediastack, newsapi, guardian or nyt. Empty uses the best configured one for the country.")
    query: str = Field("", max_length=200, description="For an api feed: words the headlines must mention")
    topic: str = Field("", max_length=40, description="For an api feed: business, technology, science, sport, health, world or politics")
    country: str = Field("", max_length=2, description="For an api feed: two-letter country code such as IN or US")
    interval_minutes: int = Field(30, ge=5, le=1440, description="How often to read it")
    tags: list[str] = Field(default_factory=list, description="Categories such as news, weather, traffic, local")


@tool("situation_feed_add", "Follow a news or data feed (RSS, Atom, JSON, or a news API with a stored key). It is "
      "read straight away and then on its interval. Call news_sources or situation_feed_presets for ready-made feeds.",
      FeedAddArgs, Tier.T1, summary=lambda a: f"Follow feed: {a.name} ({a.feed_type})")
async def situation_feed_add(a: FeedAddArgs) -> dict:
    if a.feed_type in ("rss", "json") and not a.url:
        raise ToolError("An rss or json feed needs its address.")
    feed = await asyncio.to_thread(add_feed, a.name, a.feed_type, a.url, a.interval_minutes, a.tags,
                                   provider=a.provider, query=a.query, topic=a.topic, country=a.country)
    first = await asyncio.to_thread(poll_feed, feed) if _readable(feed) else {"new": 0, "error": ""}
    _notify()
    return {"added": feed["id"], "name": feed["name"], "first_read": {"new": first["new"], "error": first["error"]},
            "total_feeds": len(feeds(False))}


class FeedPresetArgs(Args):
    pass


@tool("situation_feed_presets", "Ready-made feeds to follow: local news, weather and traffic for the user's "
      "city, and world and technology headlines.", FeedPresetArgs, Tier.T0, summary=lambda a: "Suggest feeds")
async def situation_feed_presets(a: FeedPresetArgs) -> dict:
    from .. import location

    loc = await asyncio.to_thread(location.get)
    return {"presets": presets(loc.get("city", ""), loc.get("country", ""))}


class NewsSourcesArgs(Args):
    country: str = Field("", max_length=60, description="Country name or two-letter code. Empty uses where the user is.")
    city: str = Field("", max_length=80, description="City. Empty uses where the user is.")
    topics: list[str] = Field(default_factory=list, description="Any of: news, local, business, markets, technology, science, sport, cricket, weather, traffic, alerts, government, health")
    language: str = Field("", max_length=5, description="Two-letter language code such as en or hi; empty for any")
    limit: int = Field(40, ge=1, le=150)


@tool("news_sources", "The catalogue of ready-made news feeds for a place — city first, then country, then world — "
      "by topic and language, plus which news APIs have a key stored. Follow one with situation_feed_add.",
      NewsSourcesArgs, Tier.T0, summary=lambda a: f"News sources for {a.city or a.country or 'here'}")
async def news_sources_tool(a: NewsSourcesArgs) -> dict:
    from .. import location, news_sources

    city, country = a.city, a.country
    if not city and not country:
        loc = await asyncio.to_thread(location.get)
        city, country = loc.get("city", ""), loc.get("country", "")
    code = news_sources.country_code(country)
    listed = news_sources.catalogue(code, city, a.topics, a.language or None, country_name=country if not code else "")
    followed = {f["url"] for f in feeds(False)}
    return {"country": code or country, "city": city, "count": len(listed),
            "feeds": [{**{k: e[k] for k in ("name", "url", "country", "city", "topics", "language", "interval_minutes")},
                       "followed": e["url"] in followed} for e in listed[: a.limit]],
            "apis": news_sources.status(code), "checked": news_sources.CHECKED,
            "note": "Feed addresses were live when last checked; a feed that stops answering shows its error in situation_feed_list."}


class FeedListArgs(Args):
    active_only: bool = Field(True)


@tool("situation_feed_list", "List followed feeds with when each was last read and any error.",
      FeedListArgs, Tier.T0, summary=lambda a: "List situation feeds")
async def situation_feed_list(a: FeedListArgs) -> dict:
    rows = feeds(a.active_only)
    for row in rows:
        row["last_poll"] = datetime.fromtimestamp(row["last_poll"]).isoformat(timespec="minutes") if row["last_poll"] else None
        row.pop("created", None)
    return {"feeds": rows, "count": len(rows)}


class FeedRemoveArgs(Args):
    feed_id: str = Field(..., min_length=4, max_length=40)


@tool("situation_feed_remove", "Stop following a feed and delete its stored items.",
      FeedRemoveArgs, Tier.T1, summary=lambda a: f"Remove feed {a.feed_id}")
async def situation_feed_remove(a: FeedRemoveArgs) -> dict:
    with _lock:
        db = _db()
        done = db.execute("DELETE FROM feeds WHERE id=?", (a.feed_id,)).rowcount
        db.execute("DELETE FROM items WHERE feed_id=?", (a.feed_id,))
        db.commit()
    if not done:
        raise ToolError(f"No feed has the id {a.feed_id}.")
    _notify()
    return {"removed": a.feed_id}


class RefreshArgs(Args):
    pass


@tool("situation_refresh", "Read every followed feed now and check the alert rules.",
      RefreshArgs, Tier.T0, taints=True, summary=lambda a: "Refresh feeds")
async def situation_refresh(a: RefreshArgs) -> dict:
    result = await asyncio.to_thread(refresh)
    _notify()
    result["fresh"] = [{"title": i["title"], "severity": i["severity"], "kind": i["kind"]} for i in result["fresh"]]
    return result


class SitItem(Args):
    title: str = Field(..., min_length=1, max_length=300)
    summary: str = Field("", max_length=400)
    url: str = Field("", max_length=500)
    source: str = Field("", max_length=80)
    severity: Literal["info", "caution", "warning", ""] = Field("", description="Leave empty to let Jarvis judge")


class SitIngestArgs(Args):
    feed_id: str = Field(..., description="A feed id from situation_feed_list (usually a manual feed)")
    items: list[SitItem] = Field(..., min_length=1, max_length=50)


@tool("situation_ingest", "Push items into a feed by hand, e.g. readings gathered with another tool.",
      SitIngestArgs, Tier.T1, summary=lambda a: f"Ingest {len(a.items)} items into {a.feed_id}")
async def situation_ingest(a: SitIngestArgs) -> dict:
    if not any(f["id"] == a.feed_id for f in feeds(False)):
        raise ToolError(f"No feed has the id {a.feed_id}.")
    rows = [{"guid": f"{i.title}|{i.url}", "title": i.title, "summary": i.summary, "url": i.url, "source": i.source,
             "severity": i.severity, "published": time.time()} for i in a.items]
    fresh = await asyncio.to_thread(store_items, a.feed_id, rows)
    alerts = await asyncio.to_thread(check_alerts) if fresh else []
    _notify()
    return {"ingested": len(fresh), "duplicates": len(rows) - len(fresh), "alerts": alerts}


class SitBriefingArgs(Args):
    hours: int = Field(24, ge=1, le=168, description="Look back this many hours")
    tags: list[str] = Field(default_factory=list, description="Only feeds with one of these tags")
    min_severity: Literal["info", "caution", "warning"] = "info"
    limit: int = Field(40, ge=5, le=120)


@tool("situation_briefing", "What the followed feeds have reported recently: headlines newest first, with "
      "counts by severity, by kind and by hour. Summarise it for the user.",
      SitBriefingArgs, Tier.T0, taints=True, summary=lambda a: f"Situation briefing (last {a.hours} h)")
async def situation_briefing(a: SitBriefingArgs) -> dict:
    items = await asyncio.to_thread(recent, a.hours, a.tags, a.limit, a.min_severity)
    if not items:
        followed = len(feeds())
        return {"items": [], "count": 0, "note": "Nothing in that window." if followed else
                "No feeds are followed yet. Offer the ones from situation_feed_presets."}
    return {"count": len(items), "hours": a.hours, **stats(items),
            "items": [{k: i[k] for k in ("title", "summary", "source", "severity", "kind", "time", "url")} for i in items]}


class SitAlertArgs(Args):
    name: str = Field(..., min_length=1, max_length=100)
    keywords: list[str] = Field(default_factory=list, description="Fire when an item mentions any of these (empty = any item)")
    min_severity: Literal["info", "caution", "warning"] = Field("caution")
    threshold: int = Field(1, ge=1, le=100, description="How many matching items within the window")
    window_minutes: int = Field(60, ge=5, le=1440)


@tool("situation_alert", "Create an alert rule: tell the user when enough recent feed items match keywords "
      "at or above a severity.", SitAlertArgs, Tier.T1, summary=lambda a: f"Alert rule: {a.name}")
async def situation_alert(a: SitAlertArgs) -> dict:
    rule = {"id": uuid.uuid4().hex[:8], "name": a.name, "keywords": json.dumps([k.strip() for k in a.keywords if k.strip()][:12]),
            "min_severity": a.min_severity, "threshold": a.threshold, "window_min": a.window_minutes,
            "created": time.time()}
    with _lock:
        _db().execute("INSERT INTO alerts (id, name, keywords, min_severity, threshold, window_min, created) "
                      "VALUES (:id,:name,:keywords,:min_severity,:threshold,:window_min,:created)", rule)
        _db().commit()
    return {"alert": rule["id"], "name": a.name}


class SitAlertListArgs(Args):
    remove_id: str = Field("", max_length=40, description="Give an alert id to delete that rule")


@tool("situation_alert_list", "List the alert rules (or delete one by id).",
      SitAlertListArgs, Tier.T1, summary=lambda a: f"Remove alert {a.remove_id}" if a.remove_id else "List alert rules")
async def situation_alert_list(a: SitAlertListArgs) -> dict:
    with _lock:
        db = _db()
        if a.remove_id:
            if not db.execute("DELETE FROM alerts WHERE id=?", (a.remove_id,)).rowcount:
                raise ToolError(f"No alert has the id {a.remove_id}.")
            db.commit()
        rows = [dict(r, keywords=json.loads(r["keywords"])) for r in db.execute("SELECT * FROM alerts").fetchall()]
    return {"alerts": [{k: r[k] for k in ("id", "name", "keywords", "min_severity", "threshold", "window_min",
                                          "triggered_count")} for r in rows], "count": len(rows)}
