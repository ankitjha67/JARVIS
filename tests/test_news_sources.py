"""The news catalogue, news APIs, API feeds in the situation room, and Hindi headline rating. No network."""

from __future__ import annotations

import json
import logging
import sqlite3

import httpx
import pytest

from jarvis import news_sources
from jarvis.tools import situation_tools
from jarvis.tools.registry import ToolError


@pytest.fixture
def keys(monkeypatch):
    stored: dict[str, str] = {}
    monkeypatch.setattr(news_sources.secrets, "get_key", lambda name: stored.get(name))
    return stored


@pytest.fixture
def feeds_db(monkeypatch, tmp_path):
    monkeypatch.setattr(situation_tools, "_DB", tmp_path / "situation.db")
    monkeypatch.setattr(situation_tools, "check_url", lambda url: url)
    return situation_tools


def serve(monkeypatch, handler):
    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(news_sources, "_TRANSPORT", httpx.MockTransport(wrapped))
    return seen


# -- catalogue ----------------------------------------------------------------------------------------------

def test_catalogue_entries_are_well_formed_and_unique():
    entries = news_sources.catalogue("IN", "Delhi") + news_sources.catalogue("US") + news_sources.catalogue("JP")
    assert len({r[0] for r in news_sources._FEEDS}) == len(news_sources._FEEDS)
    assert len({r[2] for r in news_sources._FEEDS}) == len(news_sources._FEEDS)
    for e in entries:
        assert e["url"].startswith("https://") and e["name"] and e["topics"] and 5 <= e["interval_minutes"] <= 1440
    countries = {r[3] for r in news_sources._FEEDS}
    assert {"IN", "US", "GB", "CA", "AU", "DE", "FR", "JP", "SG", "AE", "BR", "ZA", "world"} <= countries


def test_india_comes_city_first_then_country_then_world():
    listed = news_sources.catalogue("IN", "New Delhi")
    kinds = ["city" if e["city"] else "country" if e["country"] == "IN" else "world" for e in listed]
    assert kinds == sorted(kinds, key=["city", "country", "world"].index)
    assert all("Delhi" in e["name"] for e in listed[:4])
    assert any(e.get("generated") and "weather and traffic" in e["name"] for e in listed if e["city"])
    assert not any(e.get("generated") and e["name"] == "New Delhi news" for e in listed)  # the city has its own papers
    names = {e["name"] for e in listed}
    assert {"The Hindu — National", "Times of India — Top stories", "NDTV — Top stories", "BBC — World"} <= names
    assert sum(e["country"] == "IN" for e in listed) >= 25
    for alias in ("Gurugram", "Bombay", "Bangalore", "Calcutta"):
        assert any(e["city"] and not e.get("generated") for e in news_sources.catalogue("IN", alias)), alias


def test_other_countries_and_unknown_places():
    us = news_sources.catalogue("US", "Austin")
    assert [e["name"] for e in us[:2]] == ["Austin news", "Austin weather and traffic"]
    assert us[2]["country"] == "US" and us[-1]["country"] == "world"
    unknown = news_sources.catalogue("", "Lagos", country_name="Nigeria")
    assert [e["name"] for e in unknown[:3]] == ["Lagos news", "Lagos weather and traffic", "Nigeria headlines"]
    assert all(e["url"].startswith("https://news.google.com/rss/search?q=") for e in unknown[:3])
    assert unknown[3]["country"] == "world"


def test_catalogue_filters_by_topic_and_language():
    cricket = news_sources.catalogue("IN", topics=["cricket"])
    assert cricket and all("cricket" in e["topics"] for e in cricket)
    hindi = news_sources.catalogue("IN", language="hi")
    assert {e["language"] for e in hindi if e["country"] == "IN"} == {"hi"}
    alerts = news_sources.catalogue("IN", topics=["alerts"])
    assert any("NDMA" in e["name"] for e in alerts) and any("USGS" in e["name"] for e in alerts)
    assert news_sources.country_code("India") == "IN" and news_sources.country_code("us") == "US"
    assert news_sources.country_code("Atlantis") == ""


def test_presets_delegate_to_the_catalogue_and_keep_their_shape():
    delhi = situation_tools.presets("New Delhi", "India")
    assert [p["name"] for p in delhi[:3]] == ["The Hindu — Delhi", "Times of India — Delhi", "New Delhi weather and traffic"]
    assert all(set(p) == {"name", "url", "tags", "interval_minutes"} for p in delhi)
    assert any(p["name"] == "BBC — World" for p in delhi) and any("NDMA" in p["name"] for p in delhi)
    lagos = situation_tools.presets("Lagos", "Nigeria")
    assert [p["name"] for p in lagos[:3]] == ["Lagos news", "Lagos weather and traffic", "Nigeria headlines"]
    assert [p["name"] for p in situation_tools.presets()] == ["BBC — World", "BBC — Technology"]


# -- news APIs ------------------------------------------------------------------------------------------------

CANNED = {
    "newsdata": {"status": "success", "results": [{"article_id": "a1", "title": "Monsoon reaches Kerala", "link": "https://x.example/1",
                                                     "description": "Early this year.", "source_name": "The Hindu", "pubDate": "2026-12-02 06:30:00"}]},
    "gnews": {"totalArticles": 1, "articles": [{"id": "g1", "title": "Sensex closes higher", "description": "Banks lead.", "url": "https://x.example/2",
                                                "publishedAt": "2026-12-02T10:00:00Z", "source": {"name": "Mint", "url": "https://mint.example"}}]},
    "newsapi": {"status": "ok", "articles": [{"source": {"id": None, "name": "NBC"}, "title": "Storm warning issued", "description": "Coast on alert.",
                                              "url": "https://x.example/3", "publishedAt": "2026-12-02T09:00:00Z"}]},
    "mediastack": {"pagination": {}, "data": [{"title": "Rupee steady", "description": "Little moved.", "url": "https://x.example/4",
                                              "source": "Economic Times", "published_at": "2026-12-02T08:00:00+00:00"}]},
    "guardian": {"response": {"status": "ok", "results": [{"id": "world/2026/dec/02/x", "webTitle": "Talks resume", "webUrl": "https://x.example/5",
                                                         "webPublicationDate": "2026-12-02T07:00:00Z", "fields": {"trailText": "After a pause."}}]}},
    "nyt": {"status": "OK", "results": [{"uri": "nyt://article/1", "title": "Markets rally", "abstract": "Stocks rose.", "url": "https://x.example/6",
                                         "published_date": "2026-12-02T05:00:00-05:00"}, {"title": "", "url": "https://x.example/none"}]},
    "currents": {"status": "ok", "news": [{"id": "c1", "title": "Chip plant approved", "description": "In Gujarat.", "url": "https://x.example/7",
                                           "author": "Staff", "published": "2026-12-02 04:00:00 +0000"}]},
}
EXPECT = {"newsdata": ("Monsoon reaches Kerala", "The Hindu"), "gnews": ("Sensex closes higher", "Mint"),
          "newsapi": ("Storm warning issued", "NBC"), "mediastack": ("Rupee steady", "Economic Times"),
          "guardian": ("Talks resume", "The Guardian"), "nyt": ("Markets rally", "The New York Times"),
          "currents": ("Chip plant approved", "Staff")}


@pytest.mark.parametrize("ident", sorted(CANNED))
def test_each_provider_normalises_its_answer(ident, keys, monkeypatch):
    provider = news_sources.PROVIDERS[ident]
    keys[provider.key_name] = "SECRET-KEY-VALUE"
    seen = serve(monkeypatch, lambda request: httpx.Response(200, json=CANNED[ident]))
    rows = provider.headlines("in", "business", "", 10)
    assert len(rows) == 1
    row = rows[0]
    assert (row["title"], row["source"]) == EXPECT[ident]
    assert set(row) == {"guid", "title", "url", "summary", "source", "published"}
    assert row["url"].startswith("https://x.example/") and row["guid"] and 1.7e9 < row["published"] < 2.0e9
    sent = seen[0]
    assert "SECRET-KEY-VALUE" in str(sent.url) + json.dumps(dict(sent.headers))  # the key was sent to the provider…
    assert "SECRET-KEY-VALUE" not in json.dumps(rows)  # …and is in nothing that comes back


def test_provider_errors_never_show_the_key(keys, monkeypatch, caplog):
    keys["gnews_key"] = "SECRET-KEY-VALUE"
    serve(monkeypatch, lambda request: httpx.Response(403, json={"errors": ["bad key"]}))
    with caplog.at_level(logging.DEBUG), pytest.raises(ToolError) as exc:
        news_sources.PROVIDERS["gnews"].headlines("in")
    assert "refused the key" in str(exc.value) and "SECRET-KEY-VALUE" not in str(exc.value)
    assert "SECRET-KEY-VALUE" not in caplog.text
    serve(monkeypatch, lambda request: (_ for _ in ()).throw(httpx.ConnectError("no route", request=request)))
    with pytest.raises(ToolError) as exc:
        news_sources.PROVIDERS["gnews"].headlines("in")
    assert "could not be reached" in str(exc.value) and "SECRET-KEY-VALUE" not in str(exc.value)
    serve(monkeypatch, lambda request: httpx.Response(429))
    with pytest.raises(ToolError, match="request limit"):
        news_sources.PROVIDERS["gnews"].headlines("in")


def test_order_status_and_first_configured_provider(keys, monkeypatch):
    assert news_sources.order_for("IN")[0] == "newsdata" and news_sources.order_for("us")[0] == "nyt"
    assert news_sources.order_for("GB")[0] == "guardian" and news_sources.order_for("ZZ")[0] == "gnews"
    assert sorted(news_sources.order_for("IN")) == sorted(news_sources.PROVIDERS)
    rows = news_sources.status("IN")
    assert [r["id"] for r in rows] == news_sources.order_for("IN")
    assert all(set(r) >= {"id", "label", "configured", "verified", "regions", "key_name", "key_help", "error"} for r in rows)
    assert not any(r["configured"] for r in rows)
    with pytest.raises(ToolError, match="No news API key is stored"):
        news_sources.headlines(country="IN")
    with pytest.raises(ToolError, match="no news provider called"):
        news_sources.headlines("nope")
    keys["currents_key"] = "k"
    serve(monkeypatch, lambda request: httpx.Response(200, json=CANNED["currents"]))
    assert news_sources.headlines(country="IN")[0]["title"] == "Chip plant approved"
    assert next(r for r in news_sources.status("IN") if r["id"] == "currents")["configured"]


def test_currents_uses_search_only_when_there_are_keywords(keys, monkeypatch):
    keys["currents_key"] = "k"
    seen = serve(monkeypatch, lambda request: httpx.Response(200, json=CANNED["currents"]))
    news_sources.PROVIDERS["currents"].headlines("in", "", "", 5)
    news_sources.PROVIDERS["currents"].headlines("in", "", "flood", 5)
    assert seen[0].url.path.endswith("/latest-news") and "keywords" not in seen[0].url.params
    assert seen[1].url.path.endswith("/search") and seen[1].url.params["keywords"] == "flood"
    assert seen[0].headers["authorization"] == "Bearer k" and "k" not in str(seen[0].url.query)


# -- API feeds in the situation room ----------------------------------------------------------------------------

def test_old_database_gains_the_new_columns_and_keeps_its_feeds(monkeypatch, tmp_path):
    path = tmp_path / "situation.db"
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE feeds (id TEXT PRIMARY KEY, name TEXT NOT NULL, type TEXT NOT NULL, url TEXT NOT NULL DEFAULT '',
            interval_min INTEGER NOT NULL DEFAULT 30, tags TEXT NOT NULL DEFAULT '[]', active INTEGER NOT NULL DEFAULT 1,
            created REAL NOT NULL, last_poll REAL NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '',
            item_count INTEGER NOT NULL DEFAULT 0);
        INSERT INTO feeds (id, name, type, url, created) VALUES ('old1', 'Old feed', 'rss', 'https://old.example/rss', 1.0);
    """)
    old.commit()
    old.close()
    monkeypatch.setattr(situation_tools, "_DB", path)
    monkeypatch.setattr(situation_tools, "check_url", lambda url: url)
    listed = situation_tools.feeds()
    assert listed[0]["id"] == "old1" and listed[0]["provider"] == "" and listed[0]["country"] == ""
    situation_tools.add_feed("India business", "api", "", 30, ["business"], provider="gnews", topic="Business", country="in")
    situation_tools._db()  # opening again must not try to add the columns twice
    assert [f["name"] for f in situation_tools.feeds()] == ["Old feed", "India business"]


def test_api_feed_is_polled_through_its_provider(feeds_db, keys, monkeypatch):
    keys["gnews_key"] = "k"
    seen = serve(monkeypatch, lambda request: httpx.Response(200, json={"articles": [
        {"id": "1", "title": "Heavy rain floods low-lying roads", "url": "https://x.example/a", "publishedAt": "2026-12-01T10:00:00Z",
         "source": {"name": "Mint"}}]}))
    feed = feeds_db.add_feed("India weather", "api", "", 30, ["Weather"], provider="gnews", query="rain", country="IN")
    assert (feed["type"], feed["url"], feed["provider"], feed["query"], feed["country"]) == ("api", "", "gnews", "rain", "IN")
    assert [f["id"] for f in feeds_db.due_feeds()] == [feed["id"]]
    result = feeds_db.refresh()
    assert (result["polled"], result["new_items"]) == (1, 1)
    assert seen[0].url.params["q"] == "rain" and seen[0].url.params["country"] == "in"
    assert feeds_db.feeds()[0]["item_count"] == 1 and feeds_db.feeds()[0]["last_error"] == ""
    assert feeds_db.refresh()["new_items"] == 0  # the same story again
    with pytest.raises(ToolError, match="already being followed"):
        feeds_db.add_feed("Again", "api", "", 30, [], provider="gnews", query="rain", country="in")
    with pytest.raises(ToolError, match="no news provider"):
        feeds_db.add_feed("Bad", "api", "", 30, [], provider="nope")


def test_api_feed_records_a_missing_key_as_its_error(feeds_db, keys):
    feed = feeds_db.add_feed("Any news", "api", "", 30, [])
    result = feeds_db.poll_feed(feed)
    assert result["new"] == 0 and "No news API key is stored" in result["error"]
    assert feeds_db.feeds()[0]["last_error"]


async def test_feed_add_tool_accepts_api_feeds_and_news_sources_lists_them(feeds_db, keys, monkeypatch):
    from jarvis import location
    from jarvis.tools import REGISTRY

    keys["newsdata_key"] = "k"
    serve(monkeypatch, lambda request: httpx.Response(200, json=CANNED["newsdata"]))
    added = await REGISTRY["situation_feed_add"].handler(situation_tools.FeedAddArgs(
        name="India top", feed_type="api", provider="newsdata", country="IN"))
    assert added["first_read"] == {"new": 1, "error": ""}
    with pytest.raises(ToolError, match="needs its address"):
        await REGISTRY["situation_feed_add"].handler(situation_tools.FeedAddArgs(name="No address"))
    monkeypatch.setattr(location, "get", lambda: {"city": "Mumbai", "country": "India"})
    listed = await REGISTRY["news_sources"].handler(situation_tools.NewsSourcesArgs(limit=8))
    assert listed["country"] == "IN" and listed["city"] == "Mumbai"
    assert "Mumbai" in listed["feeds"][0]["name"] and listed["feeds"][0]["followed"] is False
    assert next(a for a in listed["apis"] if a["id"] == "newsdata")["configured"] is True
    assert all("key" not in a or a["key"] is None for a in listed["apis"])  # status carries key names, never values
    presets = await REGISTRY["situation_feed_presets"].handler(situation_tools.FeedPresetArgs())
    assert "Mumbai" in presets["presets"][0]["name"]


# -- Hindi and Hinglish headlines ---------------------------------------------------------------------------------

@pytest.mark.parametrize("title, expected", [
    ("असम में बाढ़ से हालात बिगड़े", ("warning", "weather")),
    ("नेपाल में भूकंप के झटके", ("warning", "general")),
    ("ओडिशा तट पर चक्रवात का खतरा", ("warning", "weather")),
    ("मुंबई में तूफान की चेतावनी", ("warning", "weather")),
    ("दिल्ली-गुरुग्राम एक्सप्रेसवे पर लंबा जाम", ("caution", "traffic")),
    ("आज बाजार बंद रहेंगे", ("caution", "general")),
    ("हाईवे पर बड़ा हादसा", ("caution", "traffic")),
    ("Bihar mein baadh se kai gaon doobe", ("warning", "weather")),
    ("Bhookamp ke jhatke mehsoos kiye gaye", ("warning", "general")),
    ("Noida mein bhari jaam, log pareshan", ("caution", "traffic")),
    ("भारत ने सीरीज जीती", ("info", "general")),
    ("Jaamun season begins in the hills", ("info", "general")),
])
def test_hindi_and_hinglish_headlines_are_rated(title, expected):
    assert situation_tools.rate(title) == expected
