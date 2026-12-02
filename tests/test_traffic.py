"""Map and traffic providers: normalising each provider's answers, fallback order, tiles and key hygiene."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import struct
import time
import zlib

import httpx
import pytest

from jarvis import maps
from jarvis.errors import ToolError
from jarvis.tools import traffic_tools

KEYS = {"tomtom_key": "TT-SECRET-0000000001", "here_key": "HERE-SECRET-000000002", "azure_maps_key": "AZ-SECRET-0000000003",
        "mapbox_token": "MB-SECRET-0000000004", "google_maps_key": "GG-SECRET-0000000005", "mapquest_key": "MQ-SECRET-0000000006"}


def png(width: int = 256, height: int = 256) -> bytes:
    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00" * ((width + 1) * height))) + chunk(b"IEND", b""))


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Chosen keys, a recording mock transport, an empty cache and tile folder."""
    state = {"keys": {}, "routes": {}, "calls": []}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"].append(request)
        for prefix, answer in state["routes"].items():
            if str(request.url).startswith(prefix):
                if callable(answer):
                    answer = answer(request)
                if isinstance(answer, httpx.Response):
                    return answer
                if isinstance(answer, bytes):
                    return httpx.Response(200, content=answer, headers={"content-type": "image/png"})
                return httpx.Response(200, json=answer)
        return httpx.Response(404, json={})

    monkeypatch.setattr(maps.secrets, "get_key", lambda name: state["keys"].get(name))
    monkeypatch.setattr(maps, "_TRANSPORT", httpx.MockTransport(handler))
    monkeypatch.setattr(maps, "TILE_DIR", tmp_path / "tiles")
    monkeypatch.setattr(maps, "_traffic_cache", {})
    monkeypatch.setattr(maps, "_errors", {})
    monkeypatch.setattr(maps, "_road_names", {})
    monkeypatch.setattr(maps, "user_country", lambda: state.get("country"))  # None unless a test sets one
    monkeypatch.setattr(maps._PROVIDERS["mappls"], "_token", ("", 0.0))
    monkeypatch.setattr(maps._PROVIDERS["arcgis"], "_layers", ([], 0.0))
    maps.reset_clients()
    yield state
    maps.reset_clients()


TOMTOM_INCIDENTS = {"incidents": [
    {"type": "Feature", "geometry": {"type": "LineString", "coordinates": [[77.20, 28.60], [77.21, 28.61], [77.22, 28.62]]},
     "properties": {"id": "a1", "iconCategory": 8, "magnitudeOfDelay": 4, "events": [{"description": "Closed", "code": 401}],
                    "from": "Ring Road", "to": "Ashram Chowk", "length": 1800.0, "delay": None, "roadNumbers": ["NH-44"]}},
    {"type": "Feature", "geometry": {"type": "LineString", "coordinates": [[77.10, 28.50], [77.11, 28.51]]},
     "properties": {"id": "a2", "iconCategory": 6, "magnitudeOfDelay": 3, "events": [{"description": "Stationary traffic"}],
                    "from": "Dhaula Kuan", "to": "Airport", "length": 2400.0, "delay": 780, "roadNumbers": ["NH-48"]}},
    {"type": "Feature", "geometry": {"type": "Point", "coordinates": [77.3, 28.7]},
     "properties": {"id": "a3", "iconCategory": 9, "magnitudeOfDelay": 1, "events": [{"description": "Roadworks"}], "length": 300.0, "delay": 60}},
    {"type": "Feature", "geometry": {"type": "Point", "coordinates": [77.4, 28.7]},
     "properties": {"id": "a4", "iconCategory": 1, "magnitudeOfDelay": 2, "events": [{"description": "Accident"}], "delay": 240}},
]}
TOMTOM_FLOW = {"flowSegmentData": {"frc": "FRC1", "currentSpeed": 21, "freeFlowSpeed": 60, "roadClosure": False,
                                   "coordinates": {"coordinate": [{"latitude": 28.6, "longitude": 77.2}]}}}
HERE_INCIDENTS = {"results": [
    {"location": {"length": 950.0, "description": "MG Road", "shape": {"links": [{"points": [{"lat": 28.48, "lng": 77.08}, {"lat": 28.49, "lng": 77.09}]}]}},
     "incidentDetails": {"id": "h1", "type": "construction", "criticality": "minor", "roadClosed": False,
                         "description": {"value": "Lane closed for metro work"}}},
    {"location": {"length": 400.0, "shape": {"links": [{"points": [{"lat": 28.5, "lng": 77.1}]}]}},
     "incidentDetails": {"id": "h2", "type": "accident", "criticality": "critical", "roadClosed": True,
                         "summary": {"value": "Road closed after a collision"}}},
    {"location": {"length": 100.0}, "incidentDetails": {"id": "h3", "type": "weather", "criticality": "major"}},
]}
HERE_FLOW = {"results": [
    {"location": {"description": "Sohna Road", "length": 1000.0, "shape": {"links": [{"points": [{"lat": 28.4, "lng": 77.0}]}]}},
     "currentFlow": {"speed": 5.0, "speedUncapped": 5.0, "freeFlow": 16.6667, "jamFactor": 7.2, "traversability": "open"}},
    {"location": {"description": "Golf Course Road", "length": 3000.0, "shape": {"links": [{"points": [{"lat": 28.45, "lng": 77.1}]}]}},
     "currentFlow": {"speed": 13.8889, "freeFlow": 16.6667, "jamFactor": 2.0, "traversability": "open"}},
    {"location": {"description": "Old Bridge", "length": 200.0}, "currentFlow": {"speed": 8.0, "freeFlow": 10.0, "traversability": "closed"}},
    {"location": {"description": "No data"}, "currentFlow": {}},
]}
AZURE_INCIDENTS = {"type": "FeatureCollection", "features": [
    {"type": "Feature", "id": 125193835200120000, "geometry": {"type": "Point", "coordinates": [-122.20148, 47.609058]},
     "properties": {"incidentType": "Congestion", "severity": 2, "delay": 300, "isRoadClosed": False, "title": "Bellevue Way SE",
                    "description": "Stationary traffic on Bellevue Way SE", "endPoint": {"type": "Point", "coordinates": [-122.2, 47.61]}}},
    {"type": "Feature", "id": 7, "geometry": {"type": "Point", "coordinates": [-122.1, 47.5]},
     "properties": {"incidentType": "Construction", "severity": 4, "isRoadClosed": True, "description": "Closed for construction"}},
    {"type": "Feature", "id": 8, "geometry": {"type": "Point", "coordinates": [-122.0, 47.4]},
     "properties": {"incidentType": "DisabledVehicle", "severity": 1, "description": "Stalled vehicle"}},
]}
MAPQUEST_INCIDENTS = {"incidents": [
    {"id": "330627538", "type": 1, "severity": 2, "lat": 39.74, "lng": -104.98, "impacting": True, "distance": 0.5,
     "delayFromFreeFlow": 2.0, "shortDesc": "California Street E/B : Lane closed between 18th Street and 19th Street",
     "fullDesc": "One lane closed due to maintenance work on California Street Eastbound."},
    {"id": "2", "type": 4, "severity": 4, "lat": 39.7, "lng": -104.9, "shortDesc": "I-25 : Road closed", "fullDesc": "Road closed due to an accident."},
    {"id": "3", "type": 3, "severity": 3, "lat": 39.6, "lng": -104.8, "delayFromFreeFlow": 9, "shortDesc": "US-6 : Slow traffic", "fullDesc": "Slow traffic."},
]}


# -- normalisers ---------------------------------------------------------------------------------------

def _kinds(items):
    return [(i["kind"], i["severity"]) for i in items]


def test_tomtom_incidents_are_normalised():
    items = maps.TomTom.parse_incidents(TOMTOM_INCIDENTS)
    assert _kinds(items) == [("closure", "warning"), ("jam", "warning"), ("roadworks", "info"), ("accident", "caution")]
    jam = items[1]
    assert (jam["road"], jam["from"], jam["to"], jam["delay_min"], jam["length_km"]) == ("NH-48", "Dhaula Kuan", "Airport", 13.0, 2.4)
    assert items[0]["geometry"][0] == [77.2, 28.6] and (items[0]["lat"], items[0]["lon"]) == (28.6, 77.2)
    assert items[0]["id"] == "tomtom:a1" and items[0]["description"] == "Closed"


def test_here_incidents_and_flow_are_normalised():
    items = maps.Here.parse_incidents(HERE_INCIDENTS)
    assert _kinds(items) == [("roadworks", "info"), ("closure", "warning"), ("weather", "caution")]
    assert items[0]["road"] == "MG Road" and items[0]["geometry"] == [[77.08, 28.48], [77.09, 28.49]]
    assert items[1]["description"] == "Road closed after a collision" and items[2]["geometry"] == []
    roads = maps.Here.parse_flow(HERE_FLOW)
    assert [r["name"] for r in roads] == ["Sohna Road", "Golf Course Road", "Old Bridge"]  # the row with no reading is dropped
    assert (roads[0]["speed_kmh"], roads[0]["free_flow_kmh"], roads[0]["delay_pct"]) == (18.0, 60.0, 70.0)
    assert roads[2]["closed"] and roads[2]["speed_kmh"] == 0.0 and roads[2]["delay_pct"] == 100.0


def test_azure_incidents_are_normalised():
    items = maps.Azure.parse_incidents(AZURE_INCIDENTS)
    assert _kinds(items) == [("jam", "caution"), ("closure", "warning"), ("hazard", "info")]
    assert items[0]["delay_min"] == 5.0 and items[0]["road"] == "Bellevue Way SE"
    assert items[0]["geometry"] == [[-122.20148, 47.60906], [-122.2, 47.61]]


def test_mapquest_incidents_are_normalised():
    items = maps.MapQuest.parse_incidents(MAPQUEST_INCIDENTS)
    assert _kinds(items) == [("roadworks", "info"), ("closure", "warning"), ("jam", "caution")]
    assert items[0]["road"] == "California Street E/B" and items[0]["delay_min"] == 2.0 and items[0]["length_km"] == 0.8
    assert (items[2]["lat"], items[2]["lon"]) == (39.6, -104.8)


def test_shared_flow_segment_shape():
    reading = maps._flow_segment("tomtom", TOMTOM_FLOW, "north", 28.7, 77.2)
    assert reading == {"name": "Main road, north side", "speed_kmh": 21.0, "free_flow_kmh": 60.0, "delay_pct": 65.0,
                       "closed": False, "lat": 28.7, "lon": 77.2}
    assert maps._flow_segment("azure", {"flowSegmentData": {}}, "east", 1, 2) is None


# -- sums ----------------------------------------------------------------------------------------------

def test_bbox_ring_and_simplify():
    west, south, east, north = maps.bbox_around(28.6, 77.2, 15)
    assert north - south == pytest.approx(30 / 110.574, abs=1e-4)
    assert (east - west) * 111.32 * 0.878 == pytest.approx(30, abs=0.2)  # cos(28.6°) ≈ 0.878
    assert west < 77.2 < east and south < 28.6 < north
    wide = maps.bbox_around(0, 0, 500)  # capped so the area stays within what providers accept
    assert (wide[3] - wide[1]) * 110.574 == pytest.approx(100, abs=0.5)
    ring = maps.ring_points(28.6, 77.2, 10, 4)
    assert [p[2] for p in ring] == ["north", "east", "south", "west"] and ring[0][0] > 28.6 and ring[1][1] > 77.2
    line = [[i / 100, i / 100] for i in range(500)]
    short = maps.simplify(line)
    assert len(short) == 60 and short[0] == [0.0, 0.0] and short[-1] == [4.99, 4.99]


def test_congestion_is_length_weighted_and_roads_are_ranked():
    readings = maps.Here.parse_flow(HERE_FLOW)[:2]
    # 1 km at 18 of 60 and 3 km at 50 of 60: (18 + 150) / 240 → 30% slower
    assert maps.congestion(readings) == 30.0
    assert maps.congestion([]) is None
    twice = readings + [dict(readings[1], delay_pct=40.0)]
    roads = maps.worst_roads(twice)
    assert [r["name"] for r in roads] == ["Sohna Road", "Golf Course Road"] and roads[1]["delay_pct"] == 40.0
    assert set(roads[0]) == {"name", "speed_kmh", "free_flow_kmh", "delay_pct"}


def test_summary_text():
    text = maps.summarise({"place": "Delhi", "congestion_pct": 29.0, "incidents": 60, "closures": 3, "jams": 12,
                           "slowest": {"road": "Ring Road", "speed_kmh": 10.0, "free_flow_kmh": 50.0}})
    assert text == ("Traffic around Delhi is slow: main roads are 29% slower than free flow. "
                    "There are 60 incidents, including 3 closures and 12 jams. Slowest is Ring Road at 10 km/h.")
    assert "No incidents are reported" in maps.summarise({"place": "", "congestion_pct": 2.0, "incidents": 0})
    assert "No live traffic readings" in maps.summarise({"place": "Pune", "congestion_pct": None})


# -- fetch_traffic ---------------------------------------------------------------------------------------

def test_no_key_is_an_answer_not_an_error(world):
    report = asyncio.run(maps.fetch_traffic(28.6, 77.2))
    assert report["configured"] is False and report["items"] == [] and report["congestion_pct"] is None
    assert "tomtom_key" in report["error"] and "here_key" in report["error"]
    assert world["calls"] == []
    assert [s["configured"] for s in maps.status()] == [False] * 9 + [True]  # only the keyless base map


def test_traffic_report_from_one_provider(world):
    world["keys"] = {"tomtom_key": KEYS["tomtom_key"]}
    world["routes"] = {"https://api.tomtom.com/traffic/services/5/incidentDetails": TOMTOM_INCIDENTS,
                       "https://api.tomtom.com/traffic/services/4/flowSegmentData": TOMTOM_FLOW}
    report = asyncio.run(maps.fetch_traffic(28.6, 77.2, place="Delhi"))
    assert report["configured"] and report["providers_used"] == {"incidents": "tomtom", "flow": "tomtom"}
    assert (report["incidents"], report["closures"], report["jams"]) == (4, 1, 1)
    assert [i["kind"] for i in report["items"]] == ["jam", "closure", "accident", "roadworks"]  # worst first
    assert report["congestion_pct"] == 65.0 and report["slowest"]["speed_kmh"] == 21.0
    assert "65% slower" in report["summary"] and report["error"] == ""
    assert len(world["calls"]) <= 12
    incident_call = world["calls"][0]
    assert incident_call.url.params["bbox"].count(",") == 3 and incident_call.url.params["timeValidityFilter"] == "present"
    before = len(world["calls"])
    assert asyncio.run(maps.fetch_traffic(28.6, 77.2)) is report  # served from the 5-minute cache
    assert len(world["calls"]) == before
    asyncio.run(maps.fetch_traffic(28.6, 77.2, fresh=True))
    assert len(world["calls"]) > before
    brief = traffic_tools.for_model(report, limit=2)
    assert len(brief["items"]) == 2 and brief["more_items"] == 2 and "geometry" not in brief["items"][0]


def test_the_next_provider_takes_over_when_the_first_fails(world):
    world["keys"] = {"tomtom_key": KEYS["tomtom_key"], "here_key": KEYS["here_key"]}
    world["routes"] = {"https://api.tomtom.com/": httpx.Response(403, json={"error": "forbidden"}),
                       "https://data.traffic.hereapi.com/v7/incidents": HERE_INCIDENTS,
                       "https://data.traffic.hereapi.com/v7/flow": HERE_FLOW}
    report = asyncio.run(maps.fetch_traffic(28.45, 77.05))
    assert report["providers_used"] == {"incidents": "here", "flow": "here"}
    assert report["incidents"] == 3 and report["roads"][0]["name"] == "Old Bridge"
    rows = {s["id"]: s for s in maps.status()}
    assert "rejected the key" in rows["tomtom"]["error"] and rows["here"]["error"] == ""
    assert KEYS["tomtom_key"] not in json.dumps(rows)


def test_order_can_be_chosen_and_every_failure_is_reported(world):
    world["keys"] = {"tomtom_key": KEYS["tomtom_key"], "mapquest_key": KEYS["mapquest_key"]}
    world["routes"] = {"https://www.mapquestapi.com/traffic/v2/incidents": MAPQUEST_INCIDENTS,
                       "https://api.tomtom.com/traffic/services/5/incidentDetails": TOMTOM_INCIDENTS,
                       "https://api.tomtom.com/traffic/services/4/flowSegmentData": TOMTOM_FLOW}
    report = asyncio.run(maps.fetch_traffic(39.7, -104.9, order=["mapquest", "tomtom"]))
    assert report["providers_used"] == {"incidents": "mapquest", "flow": "tomtom"}
    world["routes"] = {}
    failed = asyncio.run(maps.fetch_traffic(10.0, 10.0))
    assert failed["configured"] and failed["items"] == [] and "TomTom" in failed["error"] and "MapQuest" in failed["error"]
    assert asyncio.run(maps.fetch_traffic(10.0, 10.0))["fetched_at"]  # a failed reading is not cached as good


def test_route_only_providers_estimate_congestion_from_routes(world):
    world["keys"] = {"mapbox_token": KEYS["mapbox_token"]}
    world["routes"] = {"https://api.mapbox.com/directions/v5/mapbox/driving-traffic/":
                       {"routes": [{"duration": 1800.0, "duration_typical": 1200.0, "distance": 15000.0}]}}
    report = asyncio.run(maps.fetch_traffic(19.07, 72.87, place="Mumbai"))
    assert report["providers_used"] == {"flow": "mapbox (estimated from routes)"} and report["incidents"] == 0
    assert report["congestion_pct"] == pytest.approx(33.3, abs=0.1) and len(report["roads"]) == 4
    assert report["roads"][0]["name"].startswith("Towards the ")


# -- commute and geocoding -------------------------------------------------------------------------------

def test_commute_uses_geocoding_and_a_traffic_route(world):
    world["keys"] = {"google_maps_key": KEYS["google_maps_key"]}
    world["routes"] = {
        "https://maps.googleapis.com/maps/api/geocode/json": lambda r: {"results": [{
            "formatted_address": r.url.params["address"].title(), "geometry": {"location": {"lat": 28.5, "lng": 77.1}}}]},
        "https://routes.googleapis.com/directions/v2:computeRoutes":
            {"routes": [{"duration": "2700s", "staticDuration": "1800s", "distanceMeters": 24000}]},
    }
    trip = asyncio.run(maps.commute("home sector 45", "connaught place"))
    assert (trip["duration_min"], trip["typical_min"], trip["delay_min"], trip["distance_km"]) == (45.0, 30.0, 15.0, 24.0)
    assert trip["provider"] == "Google Maps" and "15 minutes longer than usual" in trip["summary"]
    route_call = next(c for c in world["calls"] if "computeRoutes" in str(c.url))
    assert route_call.headers["X-Goog-Api-Key"] == KEYS["google_maps_key"] and "key" not in route_call.url.params
    assert json.loads(route_call.content)["routingPreference"] == "TRAFFIC_AWARE"


def test_geocode_falls_back_to_the_keyless_lookup_and_commute_needs_a_route_provider(world):
    world["routes"] = {"https://geocoding-api.open-meteo.com/v1/search":
                       {"results": [{"name": "Pune", "admin1": "Maharashtra", "country": "India", "latitude": 18.52, "longitude": 73.86}]}}
    assert asyncio.run(maps.geocode("pune")) == {"name": "Pune, Maharashtra, India", "lat": 18.52, "lon": 73.86, "country": ""}
    with pytest.raises(ToolError, match="No map or traffic key"):
        asyncio.run(maps.commute("pune", "mumbai"))


@pytest.mark.parametrize("provider, url, answer, expected", [
    ("tomtom", "https://api.tomtom.com/routing/1/calculateRoute/", {"routes": [{"summary": {
        "lengthInMeters": 12000, "travelTimeInSeconds": 1500, "historicTrafficTravelTimeInSeconds": 1200}}]}, (25.0, 20.0, 12.0)),
    ("here", "https://router.hereapi.com/v8/routes", {"routes": [{"sections": [
        {"summary": {"duration": 900, "baseDuration": 600, "length": 7000}}, {"summary": {"duration": 600, "baseDuration": 600, "length": 5000}}]}]},
     (25.0, 20.0, 12.0)),
    ("azure", "https://atlas.microsoft.com/route/directions/json", {"routes": [{"summary": {
        "lengthInMeters": 12000, "travelTimeInSeconds": 1500, "noTrafficTravelTimeInSeconds": 1200}}]}, (25.0, 20.0, 12.0)),
    ("mapquest", "https://www.mapquestapi.com/directions/v2/route", {"route": {"distance": 12.0, "time": 1200, "realTime": 1500}},
     (25.0, 20.0, 12.0)),
])
def test_each_route_answer_is_read(world, provider, url, answer, expected):
    world["keys"] = dict(KEYS)
    world["routes"] = {url: answer}
    route = asyncio.run(maps._PROVIDERS[provider].route((28.6, 77.2), (28.5, 77.1)))
    assert (route["duration_min"], route["typical_min"], route["distance_km"]) == expected and route["delay_min"] == 5.0


# -- tiles -----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("z, x, y", [(-1, 0, 0), (20, 0, 0), (3, 8, 0), (3, 0, 8), (3, -1, 0), (2, 1.0, 1), (True, 0, 0)])
def test_tile_coordinates_are_checked(world, z, x, y):
    with pytest.raises(ToolError):
        asyncio.run(maps.fetch_tile(z, x, y))
    assert world["calls"] == []


def test_base_tiles_fall_back_to_openstreetmap_and_are_cached(world):
    world["routes"] = {"https://tile.openstreetmap.org/": png()}
    data, kind, used = asyncio.run(maps.fetch_tile(12, 2924, 1707))
    assert (kind, used) == ("image/png", "osm") and data == png()
    request = world["calls"][0]
    assert "jarvis" in request.headers["User-Agent"] and str(request.url) == "https://tile.openstreetmap.org/12/2924/1707.png"
    asyncio.run(maps.fetch_tile(12, 2924, 1707))
    assert len(world["calls"]) == 1  # the second read came from disk
    with pytest.raises(ToolError, match="live traffic layer"):
        asyncio.run(maps.fetch_tile(12, 2924, 1707, layer="traffic"))
    with pytest.raises(ToolError):
        asyncio.run(maps.fetch_tile(12, 2924, 1707, layer="satellite"))


def test_traffic_tiles_expire_quickly_and_keyed_providers_come_first(world):
    world["keys"] = {"tomtom_key": KEYS["tomtom_key"]}
    world["routes"] = {"https://api.tomtom.com/traffic/map/4/tile/flow/": png(), "https://api.tomtom.com/map/1/tile/": png()}
    _, _, used = asyncio.run(maps.fetch_tile(10, 731, 426, layer="traffic"))
    assert used == "tomtom"
    assert asyncio.run(maps.fetch_tile(10, 731, 426))[2] == "tomtom"  # the keyed base map is preferred to the fallback
    calls = len(world["calls"])
    asyncio.run(maps.fetch_tile(10, 731, 426, layer="traffic"))
    assert len(world["calls"]) == calls
    stale = time.time() - maps.TILE_TTL["traffic"] - 5
    os.utime(maps._tile_path("tomtom", "traffic", 10, 731, 426), (stale, stale))
    asyncio.run(maps.fetch_tile(10, 731, 426, layer="traffic"))
    assert len(world["calls"]) == calls + 1
    os.utime(maps._tile_path("tomtom", "base", 10, 731, 426), (stale, stale))
    asyncio.run(maps.fetch_tile(10, 731, 426))
    assert len(world["calls"]) == calls + 1  # a base tile is still good after three minutes
    with pytest.raises(ToolError):
        asyncio.run(maps.fetch_tile(10, 731, 426, provider="mapquest"))  # it draws no tiles


@pytest.mark.parametrize("body", [b"<html>quota exceeded</html>", png(512, 512), b"\x89PNG\r\n\x1a\n" + b"0" * 1_100_000])
def test_what_is_not_a_small_map_image_is_refused_and_not_cached(world, body):
    world["routes"] = {"https://tile.openstreetmap.org/": httpx.Response(200, content=body)}
    with pytest.raises(ToolError):
        asyncio.run(maps.fetch_tile(5, 1, 1))
    assert not maps._tile_path("osm", "base", 5, 1, 1).exists()


def test_google_tiles_open_one_session_per_layer(world):
    world["keys"] = {"google_maps_key": KEYS["google_maps_key"]}
    world["routes"] = {"https://tile.googleapis.com/v1/createSession": {"session": "SESSION-TOKEN-1", "expiry": str(int(time.time()) + 3600)},
                       "https://tile.googleapis.com/v1/2dtiles/": png()}
    google = maps.Google()
    asyncio.run(google.tile(8, 1, 1, "traffic"))
    asyncio.run(google.tile(8, 1, 2, "traffic"))
    sessions = [c for c in world["calls"] if "createSession" in str(c.url)]
    assert len(sessions) == 1 and json.loads(sessions[0].content)["layerTypes"] == ["layerTraffic"]
    assert all("key" not in c.url.params for c in world["calls"])


def test_the_oldest_tiles_are_evicted_when_the_cache_is_full(world):
    for i in range(5):
        path = maps._tile_path("osm", "base", 3, 0, i)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 1000)
        os.utime(path, (1_000_000 + i, 1_000_000 + i))
    assert maps.evict_tiles(cap=2500) == 3
    assert sorted(p.name for p in maps.TILE_DIR.rglob("*.tile")) == ["3.tile", "4.tile"]
    assert maps.evict_tiles(cap=2500) == 0


# -- keys never leave ------------------------------------------------------------------------------------

def test_keys_are_not_in_results_logs_or_errors(world, caplog):
    world["keys"] = dict(KEYS)
    world["routes"] = {
        "https://api.tomtom.com/traffic/services/5/incidentDetails": httpx.Response(500, text="boom key=" + KEYS["tomtom_key"]),
        "https://api.tomtom.com/traffic/services/4/flowSegmentData": httpx.Response(429),
        "https://data.traffic.hereapi.com/v7/incidents": HERE_INCIDENTS,
        "https://data.traffic.hereapi.com/v7/flow": httpx.Response(200, text="not json"),
        "https://atlas.microsoft.com/traffic/flow/segment/json": TOMTOM_FLOW,
        "https://api.mapbox.com/styles/v1/mapbox/": png(),
    }
    with caplog.at_level(logging.DEBUG):
        report = asyncio.run(maps.fetch_traffic(28.6, 77.2, place="Delhi"))
        asyncio.run(maps.fetch_tile(4, 1, 1, provider="mapbox"))
        with pytest.raises(ToolError) as refused:
            asyncio.run(maps._PROVIDERS["tomtom"].geocode("anywhere"))
    assert report["providers_used"] == {"incidents": "here", "flow": "azure"}
    everything = json.dumps([report, maps.status(), traffic_tools.for_model(report)]) + caplog.text + str(refused.value)
    for secret in KEYS.values():
        assert secret not in everything
    assert "key=***" in caplog.text or "apiKey=***" in caplog.text  # requests were logged, with the credential masked
    azure_call = next(c for c in world["calls"] if "atlas.microsoft.com" in str(c.url))
    assert azure_call.headers["subscription-key"] == KEYS["azure_maps_key"] and KEYS["azure_maps_key"] not in str(azure_call.url)


def test_status_lists_every_provider_with_how_to_get_a_key(world):
    world["keys"] = {"here_key": KEYS["here_key"]}
    rows = maps.status()
    assert [r["id"] for r in rows] == ["tomtom", "here", "azure", "mapbox", "google", "mapquest", "arcgis", "mappls", "olamaps", "osm"]
    assert [r["id"] for r in rows if r["configured"]] == ["here", "osm"]
    assert all(r["key_help"] and isinstance(r["verified"], bool) for r in rows)
    assert {r["id"]: r["key_name"] for r in rows}["mapbox"] == "mapbox_token"
    assert "incidents" not in {r["id"]: r for r in rows}["google"]["capabilities"]
    assert [p.id for p in maps.providers(["google", "nonsense", "here"])][:3] == ["google", "here", "tomtom"]


# -- tools -----------------------------------------------------------------------------------------------

def test_tools_are_registered_and_answer(world):
    from jarvis import tools

    assert {"traffic_now", "traffic_commute", "map_providers"} <= set(tools.REGISTRY)
    assert tools.REGISTRY["traffic_now"].taints and int(tools.REGISTRY["traffic_now"].tier) == 0
    listing = asyncio.run(tools.REGISTRY["map_providers"].handler(traffic_tools.MapProvidersArgs()))
    assert listing["ready"] == [] and "Settings" in listing["note"]
    world["keys"] = {"tomtom_key": KEYS["tomtom_key"]}
    world["routes"] = {"https://api.tomtom.com/search/2/geocode/": {"results": [{"position": {"lat": 28.46, "lon": 77.03},
                                                                                 "address": {"freeformAddress": "Gurugram, Haryana"}}]},
                       "https://api.tomtom.com/traffic/services/5/incidentDetails": TOMTOM_INCIDENTS,
                       "https://api.tomtom.com/traffic/services/4/flowSegmentData": TOMTOM_FLOW}
    answer = asyncio.run(tools.REGISTRY["traffic_now"].handler(traffic_tools.TrafficNowArgs(place="Gurugram")))
    assert answer["place"] == "Gurugram, Haryana" and answer["incidents"] == 4 and "center" not in answer


# -- India-first providers and region-aware order ---------------------------------------------------------

IN_KEYS = {"mappls_key": "MP-SECRET-0000000007", "olamaps_key": "OLA-SECRET-000000008", "arcgis_key": "ARC-SECRET-000000009"}
MAPPLS_ADV = {"code": "Ok", "routes": [{"duration": 1200.0, "distance": 12000.0, "legs": []}]}
MAPPLS_ETA = {"code": "Ok", "routes": [{"duration": 1800.0, "distance": 12000.0, "legs": []}]}


def test_order_puts_a_countrys_own_providers_first():
    assert maps.order_for("IN") == ["mappls", "olamaps", "tomtom", "here", "google", "azure", "mapbox", "arcgis", "mapquest"]
    assert maps.order_for("in")[:2] == ["mappls", "olamaps"]
    us = maps.order_for("US")
    assert us[:3] == ["tomtom", "here", "mapquest"] and us[-2:] == ["mappls", "olamaps"]  # India-only providers last
    assert maps.order_for(None) == ["tomtom", "here", "azure", "mapbox", "google", "mapquest", "arcgis", "mappls", "olamaps"]
    assert maps.order_for("NP")[0] == "mappls" and "olamaps" == maps.order_for("NP")[-1]
    assert sorted(maps.order_for("FR")) == sorted(maps.DEFAULT_ORDER)  # nobody is ever dropped


def test_countries_are_recognised_by_name_code_and_position():
    assert [maps.country_code(n) for n in ("India", "IN", "in", "United States", "Atlantis", None, "")] == ["IN", "IN", "IN", "US", None, None, None]
    assert maps.country_at(28.6, 77.2) == "IN" and maps.country_at(12.97, 77.59) == "IN"
    assert maps.country_at(27.7, 85.3) == "NP" and maps.country_at(7.0, 80.0) == "LK"
    assert maps.country_at(40.7, -74.0) is None and maps.country_at(51.5, -0.1) is None
    assert maps.iso_from_alpha3("IND") == "IN" and maps.iso_from_alpha3("XYZ") == ""


def test_indian_road_names_keep_their_highway_numbers():
    assert maps.road_label("Aurobindo Marg", "nh-148a") == "Aurobindo Marg (NH 148A)"
    assert maps.road_label("NH48 Delhi Jaipur Expressway") == "NH 48 Delhi Jaipur Expressway"
    assert maps.road_label("", "SH13") == "SH 13" and maps.road_label("  Mahatma   Gandhi Road ") == "Mahatma Gandhi Road"
    assert maps.road_label("NH 44 bypass", "NH-44") == "NH 44 bypass"  # the number is not repeated


def test_mappls_route_uses_live_traffic_over_the_usual_time(world):
    world["keys"] = {"mappls_key": IN_KEYS["mappls_key"]}
    world["routes"] = {"https://route.mappls.com/route/direction/route_adv/driving/": MAPPLS_ADV,
                       "https://route.mappls.com/route/direction/route_eta/driving/": MAPPLS_ETA}
    route = asyncio.run(maps._PROVIDERS["mappls"].route((28.61, 77.20), (28.55, 77.10)))
    assert (route["duration_min"], route["typical_min"], route["delay_min"], route["distance_km"]) == (30.0, 20.0, 10.0, 12.0)
    first = world["calls"][0]
    assert "/driving/77.2,28.61;77.1,28.55" in str(first.url)  # longitude first
    assert first.url.params["access_token"] == IN_KEYS["mappls_key"] and first.url.params["region"] == "ind"
    # Outside India the live-traffic resource is refused; the usual time is used for both.
    world["routes"]["https://route.mappls.com/route/direction/route_eta/driving/"] = httpx.Response(400, json={})
    assert asyncio.run(maps._PROVIDERS["mappls"].route((28.61, 77.20), (28.55, 77.10)))["delay_min"] == 0.0
    with pytest.raises(ToolError, match="no route"):
        maps.Mappls.parse_route({"routes": []})


def test_mappls_geocode_and_road_names_are_read():
    place = maps.Mappls.parse_geocode({"copResults": {"formattedAddress": "Connaught Place, New Delhi", "latitude": "28.6315", "longitude": "77.2167"}}, "cp")
    assert place == {"name": "Connaught Place, New Delhi", "lat": 28.6315, "lon": 77.2167, "country": "IN"}
    assert maps.Mappls.parse_geocode({"results": [{"formatted_address": "Pune", "lat": 18.52, "lng": 73.86}]}, "pune")["lon"] == 73.86
    with pytest.raises(ToolError):
        maps.Mappls.parse_geocode({"copResults": []}, "nowhere")
    assert maps.Mappls.parse_reverse({"results": [{"street": "nh48 service road", "subLocality": "Mahipalpur"}]}) == "NH 48 service road"
    assert maps.Mappls.parse_reverse({"results": [{"street": "", "subLocality": "Mahipalpur"}]}) == "Mahipalpur"


def test_mappls_client_credentials_fetch_one_token_and_reuse_it(world, caplog):
    world["keys"] = {"mappls_client_id": "CLIENT-ID-000000000010", "mappls_client_secret": "CLIENT-SECRET-0000000011"}
    issued = {"access_token": "BEARER-TOKEN-000000000012", "token_type": "bearer", "expires_in": 86399}
    world["routes"] = {"https://outpost.mappls.com/api/security/oauth/token": issued,
                       "https://atlas.mappls.com/api/places/geocode": {"copResults": {"formattedAddress": "Jaipur", "latitude": 26.9, "longitude": 75.8}}}
    mappls = maps._PROVIDERS["mappls"]
    assert mappls.configured()
    with caplog.at_level(logging.DEBUG):
        first = asyncio.run(mappls.geocode("jaipur"))
        maps.reset_clients()
        second = asyncio.run(mappls.geocode("jaipur"))
    assert first == second and first["name"] == "Jaipur"
    token_calls = [c for c in world["calls"] if "oauth/token" in str(c.url)]
    assert len(token_calls) == 1  # fetched once, then reused from memory
    assert b"client_secret=CLIENT-SECRET-0000000011" in token_calls[0].content and "client_secret" not in str(token_calls[0].url)
    search = [c for c in world["calls"] if "places/geocode" in str(c.url)]
    assert all(c.headers["authorization"] == "Bearer BEARER-TOKEN-000000000012" for c in search)
    assert "access_token" not in str(search[0].url)
    everything = caplog.text + json.dumps(first) + json.dumps(maps.status())
    for secret in ("BEARER-TOKEN-000000000012", "CLIENT-SECRET-0000000011", "CLIENT-ID-000000000010"):
        assert secret not in everything
    world["routes"]["https://outpost.mappls.com/api/security/oauth/token"] = {"error": "invalid_client"}
    mappls._token = ("", 0.0)
    with pytest.raises(ToolError, match="did not issue"):
        asyncio.run(mappls.geocode("jaipur"))


def test_ola_maps_answers_are_read(world):
    assert maps.OlaMaps.parse_route({"routes": [{"legs": [{"duration": 900, "distance": 7000}, {"duration": {"value": 600}, "distance": {"value": 5000}}]}]}) == (1500.0, 12000.0)
    with pytest.raises(ToolError):
        maps.OlaMaps.parse_route({"routes": [{"legs": []}]})
    place = maps.OlaMaps.parse_geocode({"geocodingResults": [{"formatted_address": "Koramangala, Bengaluru", "geometry": {"location": {"lat": 12.93, "lng": 77.62}}}]}, "x")
    assert place == {"name": "Koramangala, Bengaluru", "lat": 12.93, "lon": 77.62, "country": "IN"}
    with pytest.raises(ToolError):
        maps.OlaMaps.parse_geocode({"geocodingResults": []}, "nowhere")
    world["keys"] = {"olamaps_key": IN_KEYS["olamaps_key"]}
    world["routes"] = {"https://api.olamaps.io/routing/v1/directions": {"routes": [{"legs": [{"duration": 1500, "distance": 12000}]}]},
                       "https://api.olamaps.io/tiles/v1/styles/": png()}
    route = asyncio.run(maps._PROVIDERS["olamaps"].route((12.93, 77.62), (12.97, 77.59)))
    assert (route["duration_min"], route["typical_min"], route["distance_km"]) == (25.0, 25.0, 12.0)
    call = world["calls"][-1]
    assert call.method == "POST" and call.url.params["origin"] == "12.93,77.62" and call.url.params["api_key"] == IN_KEYS["olamaps_key"]
    data, kind, used = asyncio.run(maps.fetch_tile(12, 2931, 1899, "base", provider="olamaps"))
    assert (kind, used) == ("image/png", "olamaps")
    assert "/static/77." in str(world["calls"][-1].url) and ",11/256x256.png" in str(world["calls"][-1].url)  # one level out


ARCGIS_FEATURES = {"features": [
    {"attributes": {"OBJECTID": 11, "IncidentType": "ROAD_CLOSURE", "Severity": "critical", "Location": "nh-48 near Rajokri", "Description": "Road closed"},
     "geometry": {"paths": [[[77.10, 28.50], [77.11, 28.51]]]}},
    {"attributes": {"OBJECTID": 12, "IncidentType": "ACCIDENT", "Severity": "major", "Location": "Ring Road", "Description": "Two lanes blocked"},
     "geometry": {"x": 77.25, "y": 28.57}},
    {"attributes": {"OBJECTID": 13, "IncidentType": "CONSTRUCTION", "Severity": "low impact", "Description": "Night works"},
     "geometry": {"x": 77.3, "y": 28.6}},
    {"attributes": {"OBJECTID": 14, "IncidentType": "SOMETHING NEW", "Severity": "minor"}, "geometry": {"x": 77.31, "y": 28.61}}]}


def test_arcgis_incidents_are_normalised():
    items = maps.ArcGIS.parse_incidents(ARCGIS_FEATURES)
    assert [(i["kind"], i["severity"]) for i in items] == [("closure", "warning"), ("accident", "caution"), ("roadworks", "info"), ("other", "info")]
    assert items[0]["road"] == "NH 48 near Rajokri" and items[0]["geometry"] == [[77.1, 28.5], [77.11, 28.51]]
    assert (items[1]["lat"], items[1]["lon"]) == (28.57, 77.25) and items[0]["id"] == "arcgis:11"


def test_arcgis_finds_its_incident_layers_routes_and_draws_tiles(world):
    world["keys"] = {"arcgis_key": IN_KEYS["arcgis_key"]}
    service = "https://traffic.arcgis.com/arcgis/rest/services/World/Traffic/MapServer"
    world["routes"] = {
        f"{service}/export": png(),
        f"{service}/7/query": {"error": {"code": 400}}, f"{service}/9/query": ARCGIS_FEATURES,
        service: {"layers": [{"id": 6, "name": "Traffic Incidents Overview"}, {"id": 7, "name": "Traffic Incidents Detailed"},
                             {"id": 8, "name": "Asia", "subLayerIds": [9]}, {"id": 9, "name": "Traffic Incidents Detailed"},
                             {"id": 10, "name": "Live Traffic"}]},
        "https://route-api.arcgis.com/": {"routes": {"features": [{"attributes": {"Total_TravelTime": 25.0, "Total_Kilometers": 12.0}}]}},
        "https://geocode-api.arcgis.com/": {"candidates": [{"address": "Delhi, India", "location": {"x": 77.2, "y": 28.6}, "attributes": {"Country": "IND"}}]},
    }
    arcgis = maps._PROVIDERS["arcgis"]
    items = asyncio.run(arcgis.incidents(maps.bbox_around(28.6, 77.2, 15)))
    assert len(items) == 4  # layer 7 belongs to another region and is skipped; layer 9 answers
    query = next(c for c in world["calls"] if "/9/query" in str(c.url))
    assert query.url.params["geometryType"] == "esriGeometryEnvelope" and query.url.params["token"] == IN_KEYS["arcgis_key"]
    assert asyncio.run(arcgis.route((28.6, 77.2), (28.5, 77.1)))["duration_min"] == 25.0
    assert asyncio.run(arcgis.geocode("delhi")) == {"name": "Delhi, India", "lat": 28.6, "lon": 77.2, "country": "IN"}
    asyncio.run(maps.fetch_tile(11, 1463, 857, "traffic", provider="arcgis"))
    export = world["calls"][-1]
    west, south, east, north = map(float, export.url.params["bbox"].split(","))
    assert west < east and south < north and round(east - west) == round(north - south) and export.url.params["bboxSR"] == "3857"
    assert maps.mercator_bounds(0, 0, 0) == pytest.approx((-20037508.34, -20037508.34, 20037508.34, 20037508.34), abs=0.01)
    lat, lon = maps.tile_centre(11, 1463, 857)
    assert 28 < lat < 29 and 77 < lon < 77.5


def test_in_india_the_indian_provider_is_asked_first_and_tomtom_takes_over(world):
    world["keys"] = {"mappls_key": IN_KEYS["mappls_key"], "tomtom_key": KEYS["tomtom_key"]}
    world["routes"] = {"https://route.mappls.com/route/direction/route_adv/driving/": MAPPLS_ADV,
                       "https://route.mappls.com/route/direction/route_eta/driving/": MAPPLS_ETA,
                       "https://search.mappls.com/search/address/geocode": {"copResults": {"formattedAddress": "Delhi", "latitude": 28.61, "longitude": 77.2}},
                       "https://api.tomtom.com/search/2/geocode/": {"results": [{"address": {"freeformAddress": "Gurugram", "countryCode": "IN"}, "position": {"lat": 28.46, "lon": 77.03}}]},
                       "https://api.tomtom.com/traffic/services/5/incidentDetails": TOMTOM_INCIDENTS,
                       "https://api.tomtom.com/routing/1/calculateRoute/": {"routes": [{"summary": {
                           "lengthInMeters": 30000, "travelTimeInSeconds": 3000, "historicTrafficTravelTimeInSeconds": 2400}}]}}
    world["country"] = "IN"
    trip = asyncio.run(maps.commute("delhi", "gurugram"))
    assert trip["provider"] == "Mappls (MapmyIndia)" and trip["delay_min"] == 10.0
    assert str(world["calls"][0].url).startswith("https://search.mappls.com/")  # asked before any worldwide provider
    # Mappls has no incident feed, so incidents still come from TomTom in the same report.
    report = asyncio.run(maps.fetch_traffic(28.6, 77.2, place="Delhi"))
    assert report["providers_used"]["incidents"] == "tomtom" and report["incidents"] == 4
    # When Mappls fails, the next provider in the Indian order answers and the failure is shown in status.
    world["routes"]["https://route.mappls.com/route/direction/route_adv/driving/"] = httpx.Response(500, json={})
    world["routes"]["https://search.mappls.com/search/address/geocode"] = httpx.Response(500, json={})
    trip = asyncio.run(maps.commute("delhi", "gurugram"))
    assert trip["provider"] == "TomTom" and trip["duration_min"] == 50.0
    assert "error" in {r["id"]: r for r in maps.status()}["mappls"]["error"]
    # An explicit order is still obeyed.
    world["routes"]["https://route.mappls.com/route/direction/route_adv/driving/"] = MAPPLS_ADV
    assert asyncio.run(maps._first("route", lambda p: p.route((28.6, 77.2), (28.5, 77.1)), ["tomtom"]))[1] == "tomtom"


def test_route_only_indian_keys_estimate_congestion_from_live_routes(world):
    world["keys"] = {"mappls_key": IN_KEYS["mappls_key"]}
    world["routes"] = {"https://route.mappls.com/route/direction/route_adv/driving/": MAPPLS_ADV,
                       "https://route.mappls.com/route/direction/route_eta/driving/": MAPPLS_ETA,
                       "https://search.mappls.com/search/address/rev-geocode": {"results": [{"street": "nh 44"}]}}
    report = asyncio.run(maps.fetch_traffic(28.6, 77.2, place="Delhi"))
    assert report["configured"] and report["providers_used"] == {"flow": "mappls (estimated from routes)"}
    assert report["congestion_pct"] == pytest.approx(33.3, abs=0.1) and report["incidents"] == 0
    assert "NH 44" in [r["name"] for r in report["roads"]]  # two readings were given the road's real name
    assert sum("rev-geocode" in str(c.url) for c in world["calls"]) == maps.MAX_NAME_LOOKUPS
    before = len(world["calls"])
    asyncio.run(maps.fetch_traffic(28.6, 77.2, place="Delhi", fresh=True))
    assert sum("rev-geocode" in str(c.url) for c in world["calls"][before:]) <= maps.MAX_NAME_LOOKUPS


def test_status_marks_what_suits_the_users_country(world):
    world["country"] = "IN"
    rows = maps.status()
    assert [r["id"] for r in rows][:3] == ["mappls", "olamaps", "tomtom"] and rows[-1]["id"] == "osm"
    assert [r["id"] for r in rows if r["recommended"]] == ["mappls", "olamaps", "tomtom"]
    by_id = {r["id"]: r for r in rows}
    assert by_id["mappls"]["regions"] == ["BD", "BT", "IN", "LK", "MM", "NP"] and by_id["tomtom"]["regions"] == ["global"]
    assert by_id["mappls"]["key_names"] == ["mappls_key", "mappls_client_id", "mappls_client_secret"]
    assert by_id["olamaps"]["verified"] is False and "route" not in by_id["mappls"]["unverified_capabilities"]
    message = maps.needs_key_message()
    assert message.index("mappls_key") < message.index("tomtom_key") < message.index("mapquest_key")
    world["country"] = None
    assert [r["id"] for r in maps.status() if r["recommended"]] == ["tomtom", "here", "azure"]
    assert "Bing" in maps.Azure.key_help
    names = [n["name"] for n in maps.not_supported()]
    assert "Waze" in names and "Bing Maps" in names and all(n["why"] for n in maps.not_supported())
    out = asyncio.run(traffic_tools.map_providers(traffic_tools.MapProvidersArgs()))
    assert out["not_supported"] and out["recommended"] == ["TomTom", "HERE", "Azure Maps"]


def test_new_keys_never_reach_results_logs_or_errors(world, caplog):
    world["keys"] = dict(IN_KEYS)
    world["routes"] = {"https://route.mappls.com/": httpx.Response(403, json={}), "https://api.olamaps.io/": httpx.Response(401, json={}),
                       "https://traffic.arcgis.com/": httpx.Response(403, json={}), "https://route-api.arcgis.com/": httpx.Response(403, json={})}
    world["country"] = "IN"
    with caplog.at_level(logging.DEBUG):
        report = asyncio.run(maps.fetch_traffic(28.6, 77.2, place="Delhi"))
        with pytest.raises(ToolError):
            asyncio.run(maps.commute("delhi", "agra"))
    everything = json.dumps(report) + json.dumps(maps.status()) + caplog.text
    for secret in IN_KEYS.values():
        assert secret not in everything
    assert "rejected the key" in report["error"]
