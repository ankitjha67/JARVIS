"""Weather and air-quality providers: normalisers, the three AQI scales, ordering, fallback and alerts. No network."""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from jarvis import weather_providers as wp
from jarvis.tools import weather_tools
from jarvis.tools.registry import ToolError

DELHI = {"name": "Delhi, India", "city": "Delhi", "lat": 28.61, "lon": 77.21, "timezone": "Asia/Kolkata",
         "source": "search", "country_code": "IN"}
BERLIN = {**DELHI, "name": "Berlin, Germany", "city": "Berlin", "lat": 52.52, "lon": 13.4, "country_code": "DE"}
SECRET = "not-a-real-key-SECRET-123456"


@pytest.fixture
def keys(monkeypatch):
    """Which vault names hold a key for this test."""
    held: dict[str, str] = {}
    monkeypatch.setattr(wp.secrets, "get_key", lambda name: held.get(name))
    return held


@pytest.fixture
def web(monkeypatch):
    """Route outbound requests to canned answers by host; records every URL asked for."""
    routes: dict[str, object] = {}
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        answer = routes.get(request.url.host)
        if answer is None:
            return httpx.Response(404, json={})
        if isinstance(answer, int):
            return httpx.Response(answer, json={})
        if callable(answer):
            answer = answer(request)
        return httpx.Response(200, json=answer)

    monkeypatch.setattr(wp, "_TRANSPORT", httpx.MockTransport(handler))
    routes["seen"] = seen  # type: ignore[assignment]
    return routes


# -- India's National Air Quality Index -----------------------------------------------------------------------

@pytest.mark.parametrize("pollutant, concentration, index", [
    ("pm2_5", 0, 0), ("pm2_5", 30, 50), ("pm2_5", 60, 100), ("pm2_5", 90, 200), ("pm2_5", 120, 300),
    ("pm2_5", 250, 400), ("pm2_5", 380, 500), ("pm2_5", 900, 500), ("pm2_5", 45, 75),
    ("pm10", 50, 50), ("pm10", 100, 100), ("pm10", 250, 200), ("pm10", 350, 300), ("pm10", 430, 400),
    ("no2", 40, 50), ("no2", 80, 100), ("no2", 180, 200), ("no2", 280, 300), ("no2", 400, 400),
    ("o3", 50, 50), ("o3", 100, 100), ("o3", 168, 200), ("o3", 208, 300), ("o3", 748, 400),
    ("co", 1.0, 50), ("co", 2.0, 100), ("co", 10, 200), ("co", 17, 300), ("co", 34, 400),
    ("so2", 40, 50), ("so2", 80, 100), ("so2", 380, 200), ("so2", 800, 300), ("so2", 1600, 400),
    ("nh3", 200, 50), ("nh3", 400, 100), ("nh3", 800, 200), ("nh3", 1200, 300), ("nh3", 1800, 400),
    ("pb", 0.5, 50), ("pb", 1.0, 100), ("pb", 2.0, 200), ("pb", 3.0, 300), ("pb", 3.5, 400),
])
def test_indian_sub_index_breakpoints(pollutant, concentration, index):
    assert wp.in_sub_index(pollutant, concentration) == index


@pytest.mark.parametrize("index, category", [(0, "Good"), (50, "Good"), (51, "Satisfactory"), (100, "Satisfactory"),
                                             (101, "Moderate"), (200, "Moderate"), (201, "Poor"), (300, "Poor"),
                                             (301, "Very Poor"), (400, "Very Poor"), (401, "Severe"), (500, "Severe")])
def test_indian_categories(index, category):
    assert wp.in_band(index)[0] == category


def test_indian_index_is_the_worst_sub_index_and_needs_three_pollutants_with_pm():
    index, main, subs = wp.in_aqi({"pm2_5": 130, "pm10": 200, "no2": 30, "co": 0.5})
    assert (index, main) == (308, "pm2_5") and subs["pm10"] == 167 and wp.in_reportable(subs)
    assert not wp.in_reportable({"no2": 40, "o3": 20, "so2": 10}) and not wp.in_reportable({"pm2_5": 50, "no2": 10})
    assert wp.in_aqi({}) == (None, "", {}) and wp.in_sub_index("pm2_5", None) is None
    assert "Respiratory illness" in wp.in_band(350)[1]


def test_indian_averages_use_24_and_8_hour_means_when_a_series_exists():
    hours = [f"2026-12-0{1 + h // 24}T{h % 24:02d}:00" for h in range(48)]
    air = {"current": {"pm2_5": 300.0, "ozone": 10.0},
           "hourly": {"time": hours, "pm2_5": [60.0] * 24 + [120.0] * 24, "ozone": [20.0] * 40 + [100.0] * 8}}
    averages, estimated = wp.in_averages(air, "2026-12-02T23:00")
    assert averages["pm2_5"] == 120.0 and averages["o3"] == 100.0 and not estimated  # not the 300 spike
    averages, estimated = wp.in_averages({"current": {"pm2_5": 95.0, "carbon_monoxide": 2000.0}}, "2026-12-02T10:00")
    assert averages["pm2_5"] == 95.0 and averages["co"] == 2.0 and estimated  # µg/m³ → mg/m³; one reading only


def test_us_and_european_indices_from_concentrations_and_back():
    assert wp.us_sub_index("pm2_5", 9.0) == 50 and wp.us_sub_index("pm2_5", 35.4) == 100
    assert wp.us_sub_index("pm2_5", 55.4) == 150 and wp.us_sub_index("pm10", 154) == 100
    assert wp.concentration_from_us("pm2_5", 150) == 55.4 and wp.concentration_from_us("pm10", 100) == 154
    assert wp.eu_sub_index("pm2_5", 10) == 20 and wp.eu_sub_index("pm2_5", 25) == 60 and wp.eu_sub_index("o3", 50) == 20


@pytest.mark.parametrize("code, scale", [("IN", "in"), ("US", "us"), ("CA", "us"), ("MX", "us"), ("DE", "eu"),
                                         ("FR", "eu"), ("GB", "eu"), ("JP", "us"), ("", "us")])
def test_primary_scale_by_country(code, scale):
    assert wp.primary_scale(code) == scale


def test_country_code_from_names_and_codes():
    assert [wp.country_code(v) for v in ("India", "in", "United States", "Germany", "Atlantis", None)] == \
        ["IN", "IN", "US", "DE", "", ""]


# -- the report speaks the scale used where the place is ---------------------------------------------------------

def _om_forecast():
    hours = [f"2026-12-0{2 + h // 24}T{h % 24:02d}:00" for h in range(48)]
    return {"current": {"time": "2026-12-02T10:00", "is_day": 1, "temperature_2m": 18.0, "apparent_temperature": 18.7,
                        "relative_humidity_2m": 72, "precipitation": 0.0, "weather_code": 2, "cloud_cover": 63,
                        "pressure_msl": 1024.2, "wind_speed_10m": 6.0, "wind_direction_10m": 162, "wind_gusts_10m": 9.0},
            "hourly": {"time": hours, **{k: [1.0] * 48 for k in wp.HOURLY_KEYS}},
            "daily": {"time": ["2026-12-02"], **{k: [1.0] for k in wp.DAILY_KEYS},
                      "sunrise": ["2026-12-02T06:57"], "sunset": ["2026-12-02T17:24"],
                      "temperature_2m_max": [22.0], "temperature_2m_min": [12.0]}}


def _om_air(pm25=180.0):
    hours = [f"2026-12-0{1 + h // 24}T{h % 24:02d}:00" for h in range(72)]
    return {"current": {"time": "2026-12-02T10:00", "us_aqi": 256, "european_aqi": 95, "pm2_5": pm25, "pm10": 240.0,
                        "nitrogen_dioxide": 41.0, "ozone": 20.0, "sulphur_dioxide": 9.0, "carbon_monoxide": 900.0,
                        "us_aqi_pm2_5": 256, "us_aqi_pm10": 140},
            "hourly": {"time": hours, "us_aqi": [250] * 72, "pm2_5": [pm25] * 72, "pm10": [240.0] * 72,
                       "nitrogen_dioxide": [41.0] * 72, "ozone": [20.0] * 72, "sulphur_dioxide": [9.0] * 72,
                       "carbon_monoxide": [900.0] * 72}}


def test_report_in_india_leads_with_the_indian_scale():
    report = weather_tools.build_report(DELHI, "metric", _om_forecast(), _om_air())
    air = report["air"]
    assert air["primary_scale"] == "in" and [s["id"] for s in air["scales"]] == ["in", "us", "eu"]
    india = air["scales"][0]
    assert (india["value"], india["category"], india["estimated"]) == (346, "Very Poor", False)
    assert air["us_aqi"] == 256 and air["category"] == "Very unhealthy"  # the existing fields are untouched
    assert "346 on the Indian scale, very poor, mainly PM2.5" in report["summary"]
    note = next(a for a in report["advisories"] if a["title"].startswith("Air quality"))
    assert note == {"level": "warning", "title": "Air quality: Very Poor",
                    "text": wp.in_band(346)[1]}
    assert next(p for p in air["pollutants"] if p["key"] == "pm2_5")["in_aqi"] == 346
    assert air["source"]["kind"] == "model"


def test_report_elsewhere_leads_with_the_local_scale():
    report = weather_tools.build_report(BERLIN, "metric", _om_forecast(), _om_air())
    assert report["air"]["primary_scale"] == "eu" and "95 on the European scale, very poor" in report["summary"]
    us = weather_tools.build_report({**DELHI, "country_code": "US"}, "metric", _om_forecast(), _om_air())
    assert us["air"]["primary_scale"] == "us" and "Air quality index 256, very unhealthy, mainly PM2.5." in us["summary"]
    clean = weather_tools.build_report(DELHI, "metric", _om_forecast(), {**_om_air(20.0), "current": {
        "us_aqi": 40, "european_aqi": 15, "pm2_5": 20.0, "pm10": 40.0, "nitrogen_dioxide": 10.0}})
    assert not [a for a in clean["advisories"] if a["title"].startswith("Air quality")]


def test_official_alerts_are_folded_into_advisories_as_warnings():
    alerts = [{"title": "Heat Advisory", "severity": "caution", "starts": "", "ends": "", "source": "NWS",
               "description": "Hot conditions expected."}]
    report = weather_tools.build_report(DELHI, "metric", _om_forecast(), None, alerts=alerts,
                                        providers={"forecast": "openweathermap", "air": None, "alerts": "nws"})
    assert report["alerts"] == alerts and report["providers"]["alerts"] == "nws"
    assert report["advisories"][0] == {"level": "warning", "title": "Heat Advisory", "text": "Hot conditions expected."}
    assert report["source"].startswith("Weather: OpenWeather")


# -- forecast normalisers ------------------------------------------------------------------------------------------

def test_openweather_one_call_is_normalised_to_metric_local_time():
    data = {"timezone_offset": 19800, "current": {
        "dt": 1796186400, "sunrise": 1796174000, "sunset": 1796212000, "temp": 18.2, "feels_like": 17.9,
        "pressure": 1018, "humidity": 70, "clouds": 40, "wind_speed": 2.5, "wind_deg": 120, "wind_gust": 5.0,
        "weather": [{"id": 802}], "rain": {"1h": 0.4}},
        "hourly": [{"dt": 1796186400 + 3600 * i, "temp": 18.0 + i, "feels_like": 17.0 + i, "humidity": 60, "pop": 0.35,
                    "uvi": 3.1, "visibility": 8000, "wind_speed": 3.0, "dew_point": 11.0, "weather": [{"id": 500}]}
                   for i in range(3)],
        "daily": [{"dt": 1796193000, "sunrise": 1796174000, "sunset": 1796212000, "temp": {"min": 12.0, "max": 23.0},
                   "feels_like": {"day": 22.0, "night": 11.0}, "pop": 0.6, "rain": 4.2, "uvi": 6.0, "wind_speed": 5.0,
                   "wind_gust": 9.0, "wind_deg": 200, "weather": [{"id": 501}]}],
        "alerts": [{"sender_name": "IMD", "event": "Dense fog <b>warning</b>", "start": 1796186400, "end": 1796200000,
                    "description": "Visibility below 50 m.\n\nDrive slowly."}]}
    shape = wp.normalise_openweather(data)
    cur = shape["current"]
    assert (cur["weather_code"], cur["wind_speed_10m"], cur["wind_gusts_10m"], cur["is_day"]) == (2, 9.0, 18.0, 1)
    assert cur["time"] == wp.local_iso(1796186400, 19800) and cur["precipitation"] == 0.4
    assert shape["hourly"]["precipitation_probability"] == [35, 35, 35] and shape["hourly"]["weather_code"][0] == 61
    assert shape["daily"]["temperature_2m_max"] == [23.0] and shape["daily"]["apparent_temperature_min"] == [11.0]
    assert shape["daily"]["precipitation_probability_max"] == [60] and shape["daily"]["weather_code"] == [63]
    assert shape["daily"]["daylight_duration"] == [37980.0]  # sunrise and sunset are kept to the minute
    assert shape["alerts"][0]["title"] == "Dense fog warning" and "\n" not in shape["alerts"][0]["description"]
    report = weather_tools.build_report(DELHI, "metric", shape, None)
    assert report["current"]["temperature"] == 18.2 and report["daily"][0]["high"] == 23.0 and len(report["hourly"]) == 3


def test_weatherapi_forecast_is_normalised():
    data = {"location": {"localtime": "2026-12-02 10:15"},
            "current": {"temp_c": 19.0, "feelslike_c": 19.5, "is_day": 1, "humidity": 55, "cloud": 25,
                        "pressure_mb": 1016.0, "precip_mm": 0.0, "wind_kph": 11.2, "wind_degree": 300, "gust_kph": 20.0,
                        "condition": {"code": 1003}},
            "forecast": {"forecastday": [{"date": "2026-12-02",
                                          "day": {"maxtemp_c": 24.0, "mintemp_c": 11.0, "maxwind_kph": 18.0,
                                                  "totalprecip_mm": 1.2, "daily_chance_of_rain": 70, "uv": 5.0,
                                                  "condition": {"code": 1189}},
                                          "astro": {"sunrise": "06:57 AM", "sunset": "05:24 PM"},
                                          "hour": [{"time": "2026-12-02 10:00", "temp_c": 19.0, "feelslike_c": 19.5,
                                                    "humidity": 55, "chance_of_rain": 20, "precip_mm": 0.0,
                                                    "wind_kph": 11.0, "uv": 4.0, "vis_km": 6.0, "dewpoint_c": 9.0,
                                                    "gust_kph": 21.0, "condition": {"code": 1000}}]}]},
            "alerts": {"alert": [{"headline": "Flood warning", "severity": "Severe", "event": "Flood",
                                  "effective": "2026-12-02T08:00:00+05:30", "expires": "2026-12-03T08:00:00+05:30",
                                  "desc": "River levels rising."}]}}
    shape = wp.normalise_weatherapi(data)
    assert shape["current"]["time"] == "2026-12-02T10:15" and shape["current"]["weather_code"] == 2
    assert shape["hourly"]["visibility"] == [6000.0] and shape["hourly"]["weather_code"] == [0]
    assert shape["daily"]["sunrise"] == ["2026-12-02T06:57"] and shape["daily"]["sunset"] == ["2026-12-02T17:24"]
    assert shape["daily"]["weather_code"] == [63] and shape["daily"]["wind_gusts_10m_max"] == [21.0]
    assert shape["alerts"][0]["severity"] == "warning" and shape["alerts"][0]["title"] == "Flood"


def test_tomorrow_and_visual_crossing_are_normalised():
    tomorrow = {"timelines": {
        "hourly": [{"time": "2026-12-02T04:30:00Z", "values": {
            "temperature": 18.0, "temperatureApparent": 17.5, "humidity": 60, "precipitationProbability": 10,
            "rainIntensity": 0.0, "weatherCode": 1101, "windSpeed": 2.0, "windGust": 4.0, "windDirection": 90,
            "uvIndex": 3, "visibility": 10.0, "dewPoint": 9.0, "cloudCover": 30, "pressureSeaLevel": 1015.0}}],
        "daily": [{"time": "2026-12-02T00:30:00Z", "values": {
            "temperatureMax": 24.0, "temperatureMin": 12.0, "sunriseTime": "2026-12-02T01:27:00Z",
            "sunsetTime": "2026-12-02T11:54:00Z", "uvIndexMax": 6, "precipitationProbabilityMax": 40,
            "rainAccumulationSum": 0.5, "windSpeedMax": 5.0, "windGustMax": 8.0, "weatherCodeMax": 4200}}]}}
    shape = wp.normalise_tomorrow(tomorrow, 19800)
    assert shape["current"]["time"] == "2026-12-02T10:00" and shape["current"]["wind_speed_10m"] == 7.2
    assert shape["current"]["is_day"] == 1 and shape["hourly"]["visibility"] == [10000.0]
    assert shape["daily"]["time"] == ["2026-12-02"] and shape["daily"]["sunrise"] == ["2026-12-02T06:57"]
    assert shape["daily"]["weather_code"] == [61] and shape["daily"]["wind_speed_10m_max"] == [18.0]

    crossing = {"currentConditions": {"datetime": "10:00:00", "temp": 18.0, "feelslike": 18.0, "humidity": 60,
                                      "precip": None, "windspeed": 9.0, "winddir": 100, "pressure": 1015.0,
                                      "cloudcover": 20, "icon": "partly-cloudy-day", "sunrise": "06:57:00",
                                      "sunset": "17:24:00"},
                "days": [{"datetime": "2026-12-02", "tempmax": 24.0, "tempmin": 12.0, "precip": 2.0, "precipprob": 55,
                          "windspeed": 14.0, "windgust": 30.0, "winddir": 110, "uvindex": 6, "sunrise": "06:57:00",
                          "sunset": "17:24:00", "icon": "showers-day",
                          "hours": [{"datetime": "10:00:00", "temp": 18.0, "humidity": 60, "precip": 0, "precipprob": 5,
                                     "windspeed": 9.0, "uvindex": 4, "visibility": 8.0, "dew": 10.0, "icon": "clear-day"}]}],
                "alerts": [{"event": "Wind Advisory", "description": "Gusts to 80 km/h.", "onset": "2026-12-02T12:00:00",
                            "ends": "2026-12-02T20:00:00"}]}
    shape = wp.normalise_visualcrossing(crossing)
    assert shape["current"]["time"] == "2026-12-02T10:00" and shape["current"]["weather_code"] == 2
    assert shape["current"]["precipitation"] == 0.0 and shape["hourly"]["apparent_temperature"] == [18.0]
    assert shape["daily"]["weather_code"] == [80] and shape["daily"]["daylight_duration"] == [37620.0]
    assert shape["alerts"][0]["title"] == "Wind Advisory"


def test_met_norway_builds_days_from_hours_and_a_report_still_forms():
    series = [{"time": f"2026-12-02T{h:02d}:00:00Z", "data": {
        "instant": {"details": {"air_temperature": 2.0 + h, "relative_humidity": 80.0, "wind_speed": 5.0,
                                "wind_from_direction": 270.0, "air_pressure_at_sea_level": 1002.0,
                                "cloud_area_fraction": 90.0, "dew_point_temperature": 0.5,
                                "ultraviolet_index_clear_sky": 0.3}},
        "next_1_hours": {"summary": {"symbol_code": "lightrainshowers_day"},
                         "details": {"precipitation_amount": 0.4, "probability_of_precipitation": 55.0}}}}
        for h in range(6)]
    shape = wp.normalise_metno({"properties": {"timeseries": series}}, 3600)
    assert shape["hourly"]["time"][0] == "2026-12-02T01:00" and shape["hourly"]["weather_code"][0] == 80
    assert shape["hourly"]["wind_speed_10m"][0] == 18.0
    assert shape["daily"]["temperature_2m_max"] == [7.0] and shape["daily"]["precipitation_sum"] == [2.4]
    report = weather_tools.build_report(BERLIN, "metric", shape, None)
    assert report["current"]["feels_like"] == 2.0 and report["daily"][0]["sunrise"] is None and report["summary"]


def test_imperial_conversion_of_a_normalised_shape():
    shape = wp.empty_shape()
    shape["current"] = {"temperature_2m": 20.0, "wind_speed_10m": 16.09344, "precipitation": 25.4, "pressure_msl": 1000}
    wp.add_hour(shape, "2026-12-02T10:00", temperature_2m=0.0, precipitation=2.54, wind_speed_10m=None)
    out = wp.to_imperial(shape)
    assert out["current"] == {"temperature_2m": 68.0, "wind_speed_10m": 10.0, "precipitation": 1.0, "pressure_msl": 1000}
    assert out["hourly"]["temperature_2m"] == [32.0] and out["hourly"]["precipitation"] == [0.1]


# -- air-quality normalisers -------------------------------------------------------------------------------------------

def test_waqi_station_reading_is_normalised_and_marked_derived():
    payload = {"status": "ok", "data": {"aqi": 312, "city": {"name": "Anand Vihar, Delhi", "geo": [28.6469, 77.3152]},
                                        "time": {"s": "2026-12-02 10:00:00"},
                                        "iaqi": {"pm25": {"v": 312}, "pm10": {"v": 180}, "no2": {"v": 30}, "t": {"v": 18}}}}
    air = wp.normalise_waqi(payload, DELHI)
    assert air["current"]["us_aqi"] == 312.0 and air["current"]["us_aqi_pm2_5"] == 312.0
    assert air["current"]["pm2_5"] == wp.concentration_from_us("pm2_5", 312)
    assert air["_source"]["kind"] == "station" and air["_source"]["station"] == "Anand Vihar, Delhi"
    assert 9 < air["_source"]["distance_km"] < 13 and air["_source"]["observed_at"] == "2026-12-02T10:00"
    block = weather_tools._air_block(air, "2026-12-02T10:00", "IN")
    india = block["scales"][0]
    assert india["id"] == "in" and india["estimated"] is True and block["source"]["provider"] == "waqi"
    with pytest.raises(ToolError):
        wp.normalise_waqi({"status": "error", "data": "Invalid key"}, DELHI)


def test_cpcb_records_pick_the_nearest_station_and_give_an_exact_indian_index():
    rows = [{"station": "ITO, Delhi - CPCB", "latitude": "28.6286", "longitude": "77.2410", "pollutant_id": p,
             "pollutant_avg": v, "last_update": "02-12-2026 10:00:00"}
            for p, v in (("PM2.5", "190"), ("PM10", "300"), ("NO2", "60"), ("CO", "1.5"), ("OZONE", "NA"))]
    rows += [{"station": "Far Station", "latitude": "28.95", "longitude": "77.70", "pollutant_id": "PM2.5",
              "pollutant_avg": "400", "last_update": "02-12-2026 10:00:00"}]
    air = wp.normalise_cpcb({"records": rows}, DELHI)
    assert air["_source"]["station"] == "ITO, Delhi - CPCB" and air["_source"]["observed_at"] == "2026-12-02T10:00"
    assert air["in_averages"] == {"pm2_5": 190.0, "pm10": 300.0, "no2": 60.0, "co": 1.5}
    assert air["current"]["carbon_monoxide"] == 1500.0
    block = weather_tools._air_block(air, "2026-12-02T10:00", "IN")
    assert block["scales"][0] == {"id": "in", "label": "India NAQI", "value": 354, "category": "Very Poor", "estimated": False}
    with pytest.raises(ToolError):
        wp.normalise_cpcb({"records": []}, DELHI)


def test_openaq_iqair_openweather_and_airnow_are_normalised():
    location = {"id": 8118, "name": "US Embassy, New Delhi", "coordinates": {"latitude": 28.5977, "longitude": 77.1891},
                "sensors": [{"id": 1, "parameter": {"name": "pm25", "units": "µg/m³"}},
                            {"id": 2, "parameter": {"name": "o3", "units": "ppm"}},
                            {"id": 3, "parameter": {"name": "temperature", "units": "c"}}]}
    latest = {"results": [{"sensorsId": 1, "value": 150.0, "datetime": {"local": "2026-12-02T10:00:00+05:30"}},
                          {"sensorsId": 2, "value": 0.05, "datetime": {"local": "2026-12-02T09:00:00+05:30"}},
                          {"sensorsId": 3, "value": 18.0, "datetime": {"local": "2026-12-02T10:00:00+05:30"}}]}
    air = wp.normalise_openaq(location, latest, DELHI)
    assert air["current"]["pm2_5"] == 150.0 and air["current"]["ozone"] == 98.0
    assert air["current"]["us_aqi"] == wp.us_sub_index("pm2_5", 150.0) and air["_source"]["observed_at"] == "2026-12-02T10:00"

    iqair = wp.normalise_iqair({"status": "success", "data": {"city": "New Delhi", "state": "Delhi", "location": {
        "coordinates": [77.21, 28.61]}, "current": {"pollution": {"ts": "2026-12-02T04:00:00.000Z", "aqius": 201,
                                                               "mainus": "p2"}}}}, DELHI)
    assert iqair["current"]["us_aqi"] == 201.0 and iqair["_source"]["distance_km"] == 0.0 and iqair["_derived"]

    owm = wp.normalise_openweather_air({"list": [{"main": {"aqi": 5}, "components": {
        "co": 1200.0, "no2": 50.0, "o3": 30.0, "so2": 12.0, "pm2_5": 160.0, "pm10": 220.0, "nh3": 8.0}}]})
    assert owm["_source"]["kind"] == "model" and owm["current"]["ammonia"] == 8.0 and owm["current"]["european_aqi"] > 100

    airnow = wp.normalise_airnow([{"DateObserved": "2026-12-02 ", "HourObserved": 9, "ReportingArea": "Sacramento",
                                   "ParameterName": "PM2.5", "AQI": 61, "Latitude": 38.56, "Longitude": -121.49},
                                  {"ParameterName": "O3", "AQI": 30, "ReportingArea": "Sacramento"}],
                                 {"lat": 38.58, "lon": -121.49})
    assert airnow["current"]["us_aqi"] == 61.0 and airnow["_source"]["observed_at"] == "2026-12-02T09:00"


def test_nws_alerts_are_shortened_and_stripped():
    alerts = wp.normalise_nws({"features": [{"properties": {
        "event": "Winter Storm Warning", "severity": "Severe", "onset": "2026-12-02T18:00:00-06:00",
        "ends": "2026-12-03T06:00:00-06:00", "senderName": "NWS Chicago IL", "headline": "x" * 600}},
        {"properties": {"event": ""}}]})
    assert len(alerts) == 1 and alerts[0]["severity"] == "warning" and len(alerts[0]["description"]) <= 240
    assert wp.clean_text("<script>alert(1)</script>Ice\x00 \n on roads") == "alert(1) Ice on roads"


# -- ordering, station preference, fallback ---------------------------------------------------------------------------------

def test_order_puts_the_countrys_own_providers_first():
    india = [p.id for p in wp.order_for("IN", "air")]
    assert india[:2] == ["waqi", "cpcb"] and india[-1] == "open-meteo-air" and "airnow" not in india
    usa = [p.id for p in wp.order_for("US", "air")]
    assert usa[0] == "airnow" and "cpcb" not in usa and usa[-1] == "open-meteo-air"
    germany = [p.id for p in wp.order_for("DE", "air")]
    assert germany[0] == "waqi" and "cpcb" not in germany and "airnow" not in germany
    assert [p.id for p in wp.order_for("IN", "forecast")][:2] == ["imd", "open-meteo"]
    assert [p.id for p in wp.order_for("DE", "forecast")][0] == "open-meteo" and "imd" not in [
        p.id for p in wp.order_for("DE", "forecast")]
    assert [p.id for p in wp.order_for("IN", "forecast", ["weatherapi", "nope"])][0] == "weatherapi"
    assert [p.id for p in wp.order_for("US", "alerts")] == ["nws"]


def _candidate(kind, distance):
    return {"current": {"us_aqi": 100}, "_source": {"provider": "x", "kind": kind, "station": "S", "distance_km": distance,
                                                    "observed_at": ""}}


def test_a_station_in_range_beats_the_model_and_a_far_one_does_not():
    model = _candidate("model", None)
    near, far = _candidate("station", 6.0), _candidate("station", 60.0)
    assert wp.choose_air([("far", far), ("near", near), ("model", model)])[1] == "near"
    assert wp.choose_air([("far", far), ("model", model)])[1] == "model"
    assert wp.choose_air([("far", far)])[1] == "far"  # better than nothing
    assert wp.choose_air([]) is None


def test_status_lists_every_provider_and_never_a_key(keys):
    keys["waqi_token"] = SECRET
    rows = wp.status()
    kinds = {r["kind"] for r in rows}
    assert kinds == {"forecast", "air", "alerts"} and SECRET not in json.dumps(rows)
    by_id = {r["id"]: r for r in rows}
    assert by_id["waqi"]["configured"] and not by_id["cpcb"]["configured"] and by_id["open-meteo"]["configured"]
    assert by_id["cpcb"]["regions"] == ["IN"] and by_id["cpcb"]["key_name"] == "datagovin_key"
    assert not by_id["imd"]["configured"] and "no stable public API" in by_id["imd"]["note"]
    assert set(rows[0]) >= {"id", "label", "kind", "configured", "verified", "regions", "key_name", "key_help", "error"}


async def test_forecast_falls_back_when_the_first_provider_fails(keys, web):
    keys["openweathermap_key"] = SECRET
    web["api.openweathermap.org"] = 401
    web["api.open-meteo.com"] = _om_forecast()
    shape, used = await wp.fetch_forecast(DELHI, "metric", ["openweathermap"])
    assert used == "open-meteo" and shape["current"]["temperature_2m"] == 18.0
    assert "rejected the key" in next(p for p in wp.FORECAST if p.id == "openweathermap").error
    web["api.open-meteo.com"] = 500
    web["api.met.no"] = 503
    with pytest.raises(ToolError) as failure:
        await wp.fetch_forecast(DELHI, "metric")
    assert SECRET not in str(failure.value) and "://" not in str(failure.value)


async def test_air_prefers_a_near_station_and_keeps_the_models_hourly_series(keys, web):
    keys["waqi_token"] = SECRET
    web["air-quality-api.open-meteo.com"] = _om_air()
    web["api.waqi.info"] = {"status": "ok", "data": {"aqi": 301, "city": {"name": "ITO, Delhi", "geo": [28.63, 77.24]},
                                                     "time": {"s": "2026-12-02 10:00:00"}, "iaqi": {"pm25": {"v": 301}}}}
    air, used = await wp.fetch_air(DELHI)
    assert used == "waqi" and air["current"]["us_aqi"] == 301.0 and air["_source"]["kind"] == "station"
    assert len(air["hourly"]["time"]) == 72 and air["current"]["pm10"] == 240.0  # the model fills what the station lacks
    web["api.waqi.info"] = {"status": "ok", "data": {"aqi": 90, "city": {"name": "Agra", "geo": [27.18, 78.01]},
                                                     "time": {"s": "2026-12-02 10:00:00"}, "iaqi": {"pm25": {"v": 90}}}}
    air, used = await wp.fetch_air(DELHI)
    assert used == "open-meteo-air" and air["current"]["us_aqi"] == 256  # a station 180 km away is not this place
    web["api.waqi.info"] = 500
    web["air-quality-api.open-meteo.com"] = 500
    assert await wp.fetch_air(DELHI) == (None, "")


async def test_full_report_names_its_providers_and_leaks_no_key(keys, web, monkeypatch, caplog):
    keys["waqi_token"] = SECRET
    keys["openweathermap_key"] = SECRET
    web["geocoding-api.open-meteo.com"] = {"results": [{"name": "Delhi", "admin1": "Delhi", "country": "India",
                                                        "country_code": "IN", "latitude": 28.61, "longitude": 77.21,
                                                        "timezone": "Asia/Kolkata"}]}
    web["api.open-meteo.com"] = _om_forecast()
    web["air-quality-api.open-meteo.com"] = _om_air()
    web["api.openweathermap.org"] = {"list": [{"components": {"pm2_5": 150.0, "pm10": 200.0}}]}
    web["api.waqi.info"] = {"status": "ok", "data": {"aqi": 301, "city": {"name": "ITO, Delhi", "geo": [28.63, 77.24]},
                                                     "time": {"s": "2026-12-02 10:00:00"}, "iaqi": {"pm25": {"v": 301}}}}
    monkeypatch.setattr(weather_tools, "_cache", {})
    with caplog.at_level(logging.DEBUG):
        report = await weather_tools.fetch_report("Delhi", fresh=True)
    assert report["place"]["country_code"] == "IN" and report["place"]["city"] == "Delhi"
    assert report["providers"] == {"forecast": "open-meteo", "air": "waqi", "alerts": None}
    assert report["air"]["primary_scale"] == "in" and report["air"]["source"]["station"] == "ITO, Delhi"
    assert "measured at ITO, Delhi" in report["source"] and report["alerts"] == []
    assert any(SECRET in url for url in web["seen"])  # the key did go out on the request…
    assert SECRET not in json.dumps(report, default=str)  # …and nowhere else
    assert SECRET not in caplog.text
    assert await weather_tools.fetch_report("Delhi") is report  # cached
    brief = weather_tools.for_model(report, "standard")
    assert brief["air_quality"]["scales"][0]["id"] == "in" and "today" not in brief


async def test_us_place_gets_national_weather_service_alerts(keys, web, monkeypatch):
    web["api.open-meteo.com"] = _om_forecast()
    web["api.weather.gov"] = {"features": [{"properties": {"event": "Heat Advisory", "severity": "Moderate",
                                                           "headline": "Heat Advisory until 8 PM"}}]}
    alerts, used = await wp.fetch_alerts({"lat": 41.88, "lon": -87.63, "country_code": "US"}, [], "open-meteo")
    assert used == "nws" and alerts[0]["title"] == "Heat Advisory" and alerts[0]["severity"] == "caution"
    assert await wp.fetch_alerts(DELHI, [], "open-meteo") == ([], None)
    carried = [{"title": "Fog", "severity": "warning", "starts": "", "ends": "", "source": "x", "description": ""}]
    assert await wp.fetch_alerts(DELHI, carried, "openweathermap") == (carried, "openweathermap")


def test_the_log_filter_masks_keys_in_request_lines():
    record = logging.LogRecord("httpx", logging.INFO, "", 0, "HTTP Request: GET %s", (
        f"https://api.openweathermap.org/data/3.0/onecall?lat=1&appid={SECRET}&units=metric",), None)
    assert wp._MaskCredentials().filter(record) and SECRET not in record.getMessage() and "appid=***" in record.getMessage()


def test_new_tools_are_registered():
    from jarvis import tools

    assert {"weather_get", "air_quality", "weather_providers"} <= set(tools.REGISTRY)
    rows = asyncio.run(tools.REGISTRY["weather_providers"].handler(weather_tools.WeatherProvidersArgs()))
    assert "open-meteo" in rows["connected"] and "Settings → Keys" in rows["how_to_add"]
