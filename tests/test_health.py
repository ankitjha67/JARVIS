"""Health store: importers, source priority, validation, phone push, cloud connectors and estimates."""

from __future__ import annotations

import asyncio
import json
import zipfile
from datetime import date, timedelta

import httpx
import pytest

from jarvis import health
from jarvis.errors import ToolError

TODAY = date.today()
D0 = TODAY.isoformat()
D1 = (TODAY - timedelta(days=1)).isoformat()


@pytest.fixture(autouse=True)
def store(monkeypatch, tmp_path):
    monkeypatch.setattr(health, "_DB", tmp_path / "health.db")
    monkeypatch.setattr(health, "_fitness_log", lambda days: {})
    monkeypatch.setattr(health.secrets, "get_key", lambda name: None)
    yield


# -- store ----------------------------------------------------------------------------------------------

def test_best_source_wins_by_route_then_recency():
    health.put([(D0, "steps", 100)], "manual", "manual")
    health.put([(D0, "steps", 4000)], "import:samsung", "import")
    health.put([(D0, "steps", 5000)], "phone", "push")
    assert health.summary()["today"]["steps"] == {"value": 5000.0, "unit": "steps", "source": "phone", "estimated": False}
    health.put([(D0, "steps", 6000)], "oura", "live")
    health.put([(D0, "steps", 9999)], "manual", "manual")  # newer, but a weaker route
    assert health.summary()["today"]["steps"]["source"] == "oura"


def test_implausible_values_unknown_metrics_and_bad_dates_are_dropped():
    future = (TODAY + timedelta(days=30)).isoformat()
    counts = health.put([(D0, "resting_hr", 400), (D0, "steps", -5), (D0, "telepathy", 3), ("not a date", "steps", 10),
                         (future, "steps", 10), (D0, "hrv_ms", "abc"), (D0, "resting_hr", 58)], "phone", "push")
    assert counts == {"stored": 1, "rejected": 6}
    assert list(health.summary()["today"]) == ["resting_hr"]


def test_manual_log_validates_and_stores():
    assert health.log("weight_kg", 72.5)["unit"] == "kg"
    assert health.summary()["today"]["weight_kg"]["value"] == 72.5
    for bad in (("weight_kg", 900, None), ("moonbeams", 1, None), ("steps", 10, "2999-01-01")):
        with pytest.raises(ToolError):
            health.log(*bad)


# -- importers --------------------------------------------------------------------------------------------

def _samsung_folder(root):
    root.mkdir(parents=True, exist_ok=True)
    y = TODAY - timedelta(days=1)
    (root / "com.samsung.shealth.sleep.20261202.csv").write_text(
        "com.samsung.shealth.sleep,6312002,5\n"
        "com.samsung.health.sleep.start_time,com.samsung.health.sleep.end_time,com.samsung.health.sleep.time_offset,sleep_score,efficiency,sleep_duration\n"
        f"{y} 17:40:00.000,{TODAY} 00:10:00.000,UTC+0530,63,88,269\n", "utf-8")
    (root / "com.samsung.health.sleep_stage.20261202.csv").write_text(
        "com.samsung.health.sleep_stage,1,2\n"
        "start_time,end_time,stage,time_offset\n"
        f"{y} 17:40:00.000,{y} 18:36:00.000,40003,UTC+0530\n"
        f"{y} 18:36:00.000,{y} 19:37:00.000,40004,UTC+0530\n"
        f"{y} 19:37:00.000,{y} 22:09:00.000,40002,UTC+0530\n"
        f"{y} 22:09:00.000,{y} 22:39:00.000,40001,UTC+0530\n", "utf-8")
    midnight = int(__import__("datetime").datetime(TODAY.year, TODAY.month, TODAY.day, tzinfo=__import__("datetime").timezone.utc).timestamp() * 1000)
    (root / "com.samsung.shealth.step_daily_trend.20261202.csv").write_text(
        "com.samsung.shealth.step_daily_trend,1,2\n"
        "day_time,count,distance,calorie,source_type\n"
        f"{midnight},544,410.0,21.5,-2\n{midnight},300,220.0,11.0,0\n", "utf-8")
    (root / "com.samsung.shealth.stress.20261202.csv").write_text(
        "com.samsung.shealth.stress,1,2\nstart_time,score,time_offset\n"
        f"{TODAY} 03:00:00.000,30,UTC+0530\n{TODAY} 04:00:00.000,50,UTC+0530\n", "utf-8")
    (root / "com.samsung.shealth.tracker.oxygen_saturation.20261202.csv").write_text(
        "com.samsung.shealth.tracker.oxygen_saturation,1,2\n"
        "com.samsung.health.oxygen_saturation.start_time,com.samsung.health.oxygen_saturation.spo2,com.samsung.health.oxygen_saturation.time_offset\n"
        f"{TODAY} 02:00:00.000,96,UTC+0530\n", "utf-8")
    return root


def test_samsung_export_with_its_metadata_first_line(tmp_path):
    result = health.import_path(_samsung_folder(tmp_path / "samsung"))
    assert result["format"] == "Samsung Health" and result["rejected"] == 0
    night = health.summary()["last_night"]
    assert night["date"] == D0  # the night belongs to the morning the person woke on (local time)
    assert night["sleep_minutes"]["value"] == 269.0  # deep 56 + REM 61 + light 152
    assert (night["deep_minutes"]["value"], night["rem_minutes"]["value"], night["awake_minutes"]["value"]) == (56.0, 61.0, 30.0)
    assert night["sleep_score"] == {"value": 63.0, "unit": "/100", "source": "import:samsung", "estimated": False}
    today = health.summary()["today"]
    assert today["steps"]["value"] == 544.0  # the combined row, not combined + per-device
    assert today["stress"]["value"] == 40.0 and today["spo2"]["value"] == 96.0
    assert today["distance_km"]["value"] == 0.41


def _apple_xml(path, extra=""):
    y = TODAY - timedelta(days=1)
    record = '<Record type="{t}" sourceName="{s}" unit="{u}" startDate="{a} +0530" endDate="{b} +0530" value="{v}"/>'
    rows = [
        record.format(t="HKQuantityTypeIdentifierStepCount", s="Watch", u="count", a=f"{TODAY} 08:00:00", b=f"{TODAY} 08:10:00", v="700"),
        record.format(t="HKQuantityTypeIdentifierStepCount", s="Watch", u="count", a=f"{TODAY} 09:00:00", b=f"{TODAY} 09:10:00", v="300"),
        record.format(t="HKQuantityTypeIdentifierStepCount", s="iPhone", u="count", a=f"{TODAY} 08:00:00", b=f"{TODAY} 08:10:00", v="650"),
        record.format(t="HKQuantityTypeIdentifierRestingHeartRate", s="Watch", u="count/min", a=f"{TODAY} 07:00:00", b=f"{TODAY} 07:00:00", v="59"),
        record.format(t="HKQuantityTypeIdentifierHeartRateVariabilitySDNN", s="Watch", u="ms", a=f"{TODAY} 03:00:00", b=f"{TODAY} 03:00:00", v="62"),
        record.format(t="HKQuantityTypeIdentifierOxygenSaturation", s="Watch", u="%", a=f"{TODAY} 03:00:00", b=f"{TODAY} 03:00:00", v="0.97"),
        record.format(t="HKQuantityTypeIdentifierBodyMass", s="Scale", u="lb", a=f"{TODAY} 07:30:00", b=f"{TODAY} 07:30:00", v="160"),
        record.format(t="HKQuantityTypeIdentifierDistanceWalkingRunning", s="Watch", u="mi", a=f"{TODAY} 08:00:00", b=f"{TODAY} 08:10:00", v="1"),
        record.format(t="HKCategoryTypeIdentifierSleepAnalysis", s="Watch", u="", a=f"{y} 23:00:00", b=f"{TODAY} 00:30:00", v="HKCategoryValueSleepAnalysisAsleepCore"),
        record.format(t="HKCategoryTypeIdentifierSleepAnalysis", s="Watch", u="", a=f"{TODAY} 00:30:00", b=f"{TODAY} 01:30:00", v="HKCategoryValueSleepAnalysisAsleepDeep"),
        record.format(t="HKCategoryTypeIdentifierSleepAnalysis", s="Watch", u="", a=f"{TODAY} 01:30:00", b=f"{TODAY} 02:15:00", v="HKCategoryValueSleepAnalysisAsleepREM"),
        record.format(t="HKCategoryTypeIdentifierSleepAnalysis", s="Watch", u="", a=f"{TODAY} 02:15:00", b=f"{TODAY} 02:30:00", v="HKCategoryValueSleepAnalysisAwake"),
    ]
    path.write_text('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE HealthData [\n<!ELEMENT HealthData (Record*)>\n'
                    f'{extra}]>\n<HealthData locale="en_IN">\n' + "\n".join(rows) + "\n</HealthData>\n", "utf-8")
    return path


def test_apple_export_sums_per_device_and_puts_a_night_on_its_wake_day(tmp_path):
    result = health.import_path(_apple_xml(tmp_path / "export.xml"))
    assert result["format"] == "Apple Health"
    today = health.summary()["today"]
    assert today["steps"]["value"] == 1000.0  # the watch's total; the phone's overlapping count is not added
    assert today["resting_hr"]["value"] == 59.0 and today["hrv_ms"]["value"] == 62.0 and today["spo2"]["value"] == 97.0
    assert today["weight_kg"]["value"] == 72.57 and today["distance_km"]["value"] == 1.61
    night = health.summary()["last_night"]
    assert night["date"] == D0 and night["sleep_minutes"]["value"] == 195.0
    assert night["sleep_efficiency"]["value"] == 92.86  # 195 asleep of 210 in total
    assert D1 not in [d["date"] for d in health.summary()["week"] if "sleep_minutes" in d]


def test_apple_export_with_entity_declarations_is_refused(tmp_path):
    bomb = _apple_xml(tmp_path / "export.xml", extra='<!ENTITY a "aaaaaaaaaa">\n<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">\n')
    with pytest.raises(ToolError, match="entities"):
        health.import_path(bomb)


def test_fitbit_takeout_folder(tmp_path):
    folder = tmp_path / "Takeout" / "Fitbit" / "Global Export Data"
    folder.mkdir(parents=True)
    (folder / "sleep-2026-12-01.json").write_text(json.dumps([
        {"dateOfSleep": D0, "minutesAsleep": 401, "efficiency": 91, "isMainSleep": True,
         "levels": {"summary": {"deep": {"minutes": 70}, "rem": {"minutes": 95}, "light": {"minutes": 236}, "wake": {"minutes": 40}}}},
        {"dateOfSleep": D0, "minutesAsleep": 25, "isMainSleep": False}]), "utf-8")
    stamp = TODAY.strftime("%m/%d/%y")
    (folder / "steps-2026-12-01.json").write_text(json.dumps(
        [{"dateTime": f"{stamp} 08:00:00", "value": "120"}, {"dateTime": f"{stamp} 08:01:00", "value": "80"}]), "utf-8")
    (folder / "resting_heart_rate-2026-12-01.json").write_text(json.dumps(
        [{"dateTime": f"{stamp} 00:00:00", "value": {"date": stamp, "value": 57.4, "error": 6.7}}]), "utf-8")
    (folder / "Daily Heart Rate Variability Summary - 2026-12-01.csv").write_text(
        f"timestamp,rmssd,nremhr,entropy\n{D0}T00:00:00,48.2,55.1,2.4\n", "utf-8")
    assert health.import_path(tmp_path / "Takeout")["format"] == "Fitbit / Google Takeout"
    today = health.summary()["today"]
    assert (today["sleep_minutes"]["value"], today["steps"]["value"], today["resting_hr"]["value"], today["hrv_ms"]["value"]) == (401.0, 200.0, 57.4, 48.2)
    assert today["deep_minutes"]["value"] == 70.0


def test_generic_and_garmin_style_csv(tmp_path):
    path = tmp_path / "garmin.csv"
    path.write_text(f"Date,Steps,Resting Heart Rate,Avg HRV,Duration,Sleep Score,Mystery\n{D0},\"8,421\",54,71,7h 32min,82,x\n", "utf-8")
    result = health.import_path(path)
    assert result["format"] == "CSV" and set(result["metrics"]) == {"steps", "resting_hr", "hrv_ms", "sleep_minutes", "sleep_score"}
    assert health.summary()["today"]["sleep_minutes"]["value"] == 452.0 and health.summary()["today"]["steps"]["value"] == 8421.0
    bad = tmp_path / "bad.csv"
    bad.write_text("when,what\nnow,nothing\n", "utf-8")
    with pytest.raises(ToolError, match="date"):
        health.import_path(bad)


def test_zip_import_and_its_two_refusals(tmp_path, monkeypatch):
    folder = _samsung_folder(tmp_path / "s")
    good = tmp_path / "samsung.zip"
    with zipfile.ZipFile(good, "w") as zf:
        for f in folder.iterdir():
            zf.write(f, f"samsunghealth_user/{f.name}")
    assert health.import_path(good)["format"] == "Samsung Health"
    slip = tmp_path / "slip.zip"
    with zipfile.ZipFile(slip, "w") as zf:
        zf.writestr("../../outside.csv", "date,steps\n2026-12-01,5\n")
    with pytest.raises(ToolError, match="outside its folder"):
        health.import_path(slip)
    assert not (tmp_path.parent / "outside.csv").exists()
    monkeypatch.setattr(health, "MAX_UNZIPPED_BYTES", 200)
    with pytest.raises(ToolError, match="size limit"):
        health.import_path(good)
    with pytest.raises(ToolError):
        health.import_path(tmp_path / "missing.zip")


def test_protected_locations_are_not_read(tmp_path):
    hidden = tmp_path / ".ssh" / "export.csv"
    hidden.parent.mkdir()
    hidden.write_text(f"date,steps\n{D0},5\n", "utf-8")
    with pytest.raises(ToolError, match="protected"):
        health.import_path(hidden)


# -- phone push ----------------------------------------------------------------------------------------

def test_push_daily_totals_single_and_list():
    assert health.ingest_push({"date": D0, "metrics": {"steps": 8421, "resting_hr": 58, "junk": "x", "hrv_ms": True}}) == \
        {"stored": 2, "rejected": 0, "skipped": 2}
    health.ingest_push([{"date": D1, "metrics": {"steps": 100}}, {"date": D0, "metrics": {"vo2_max": 46}}])
    today = health.summary()["today"]
    assert today["steps"]["source"] == "phone" and today["vo2_max"]["value"] == 46.0
    assert "phone" in health.summary()["connected"]


def test_push_health_connect_records():
    y = TODAY - timedelta(days=1)
    result = health.ingest_push({"records": [
        {"type": "Steps", "count": 300, "startTime": f"{D0}T08:00:00+05:30", "endTime": f"{D0}T08:30:00+05:30"},
        {"type": "StepsRecord", "count": 244, "startTime": f"{D0}T09:00:00+05:30"},
        {"type": "SleepSession", "startTime": f"{y}T23:10:00+05:30", "endTime": f"{D0}T03:39:00+05:30", "stages": [
            {"stage": "LIGHT", "startTime": f"{y}T23:10:00+05:30", "endTime": f"{D0}T01:42:00+05:30"},
            {"stage": "DEEP", "startTime": f"{D0}T01:42:00+05:30", "endTime": f"{D0}T02:38:00+05:30"},
            {"stage": 6, "startTime": f"{D0}T02:38:00+05:30", "endTime": f"{D0}T03:39:00+05:30"}]},
        {"type": "RestingHeartRate", "beatsPerMinute": 59, "time": f"{D0}T06:00:00+05:30"},
        {"type": "HeartRateVariabilityRmssd", "heartRateVariabilityMillis": 62.0, "time": f"{D0}T03:00:00+05:30"},
        {"type": "Vo2Max", "vo2MillilitersPerMinuteKilogram": 46, "time": f"{D0}T07:00:00+05:30"},
        {"type": "OxygenSaturation", "percentage": 0.96, "time": f"{D0}T03:00:00+05:30"},
        {"type": "Weight", "weight": {"inKilograms": 71.2}, "time": f"{D0}T07:00:00+05:30"},
        {"type": "ExerciseSession", "startTime": f"{D0}T18:00:00+05:30", "endTime": f"{D0}T18:45:00+05:30"},
        {"type": "Hydration", "volume": 1, "startTime": f"{D0}T08:00:00+05:30"},
        "nonsense",
    ]})
    assert result["skipped"] == 2 and result["rejected"] == 0
    today = health.summary()["today"]
    assert today["steps"]["value"] == 544.0 and today["sleep_minutes"]["value"] == 269.0
    assert (today["deep_minutes"]["value"], today["rem_minutes"]["value"], today["light_minutes"]["value"]) == (56.0, 61.0, 152.0)
    assert (today["resting_hr"]["value"], today["hrv_ms"]["value"], today["vo2_max"]["value"]) == (59.0, 62.0, 46.0)
    assert (today["spo2"]["value"], today["weight_kg"]["value"], today["active_minutes"]["value"]) == (96.0, 71.2, 45.0)


@pytest.mark.parametrize("payload", [[], "steps", [1, 2], {"hello": "there"}, {"date": "tomorrow-ish", "metrics": {"steps": 1}},
                                     {"records": [{}] * 5001}])
def test_push_refuses_malformed_payloads(payload):
    with pytest.raises(ToolError):
        health.ingest_push(payload)


# -- cloud connectors -------------------------------------------------------------------------------------

def _serve(monkeypatch, routes, token_for):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        for fragment, body in routes.items():
            if fragment in str(request.url):
                return body if isinstance(body, httpx.Response) else httpx.Response(200, json=body)
        return httpx.Response(404, json={})

    monkeypatch.setattr(health, "TRANSPORT", httpx.MockTransport(handler))
    monkeypatch.setattr(health.secrets, "get_key", lambda name: "tok-123" if name == token_for else None)
    return seen


def test_oura_sync(monkeypatch):
    seen = _serve(monkeypatch, {
        "/daily_sleep": {"data": [{"day": D0, "score": 63}]},
        "/sleep": {"data": [{"day": D0, "type": "long_sleep", "total_sleep_duration": 16140, "deep_sleep_duration": 3360,
                             "rem_sleep_duration": 3660, "light_sleep_duration": 9120, "awake_time": 1800, "efficiency": 88,
                             "average_hrv": 62, "lowest_heart_rate": 59},
                            {"day": D0, "type": "rest", "total_sleep_duration": 600}]},
        "/daily_activity": {"data": [{"day": D0, "steps": 544, "active_calories": 120, "high_activity_time": 600, "medium_activity_time": 1200}]},
        "/daily_readiness": {"data": [{"day": D0, "score": 55, "temperature_deviation": 0.2}]},
        "/daily_spo2": {"data": [{"day": D0, "spo2_percentage": {"average": 96.5}}]},
    }, "oura_token")
    results = asyncio.run(health.sync_all())
    assert [(r["source"], r["ok"]) for r in results] == [("oura", True)]
    assert all(r.headers["authorization"] == "Bearer tok-123" for r in seen)
    data = health.summary()
    today = data["today"]
    assert (today["sleep_minutes"]["value"], today["sleep_score"]["value"], today["hrv_ms"]["value"]) == (269.0, 63.0, 62.0)
    assert today["recovery"] == {"value": 55.0, "unit": "/100", "source": "oura", "estimated": False}
    assert today["active_minutes"]["value"] == 30.0 and "oura" in data["connected"]
    assert next(s for s in data["sources"] if s["id"] == "oura")["verified"] is True


def test_fitbit_sync_tolerates_a_missing_scope(monkeypatch):
    _serve(monkeypatch, {
        "/sleep/date/": {"sleep": [{"dateOfSleep": D0, "minutesAsleep": 401, "efficiency": 91, "isMainSleep": True,
                                    "levels": {"summary": {"deep": {"minutes": 70}, "rem": {"minutes": 95}}}}]},
        "/activities/steps/": {"activities-steps": [{"dateTime": D0, "value": "8421"}]},
        "/activities/heart/": {"activities-heart": [{"dateTime": D0, "value": {"restingHeartRate": 57}}]},
        "/hrv/date/": httpx.Response(403, json={"errors": []}),
        "/cardioscore/": {"cardioScore": [{"dateTime": D0, "value": {"vo2Max": "44-48"}}]},
    }, "fitbit_token")
    assert asyncio.run(health.sync_all())[0]["ok"] is True
    today = health.summary()["today"]
    assert (today["steps"]["value"], today["resting_hr"]["value"], today["vo2_max"]["value"]) == (8421.0, 57.0, 46.0)
    assert "hrv_ms" not in today


def test_whoop_withings_and_ultrahuman_parsing(monkeypatch):
    _serve(monkeypatch, {
        "/v2/recovery": {"records": [{"created_at": f"{D0}T06:00:00.000Z", "score": {"recovery_score": 44, "resting_heart_rate": 61, "hrv_rmssd_milli": 38.5, "spo2_percentage": 95.2}}]},
        "/v2/activity/sleep": {"records": [{"end": f"{D0}T01:00:00.000Z", "nap": False, "score": {
            "stage_summary": {"total_light_sleep_time_milli": 9120000, "total_slow_wave_sleep_time_milli": 3360000,
                              "total_rem_sleep_time_milli": 3660000, "total_awake_time_milli": 1800000},
            "sleep_performance_percentage": 63, "sleep_efficiency_percentage": 88.0}}]},
    }, "whoop_token")
    assert asyncio.run(health.sync_all())[0]["ok"] is True
    today = health.summary()["today"]
    assert (today["recovery"]["value"], today["sleep_minutes"]["value"], today["hrv_ms"]["value"]) == (44.0, 269.0, 38.5)

    rows = health.Ultrahuman()._read({"data": {"metric_data": [
        {"type": "hrv", "object": {"avg": 62, "values": []}}, {"type": "night_rhr", "object": {"avg": 59}},
        {"type": "steps", "object": {"total": 544}}, {"type": "vo2_max", "object": {"value": 46}},
        {"type": "sleep", "object": {"quick_metrics": [{"type": "total_sleep", "value": 16140}, {"type": "sleep_index", "value": 63}]}}]}})
    assert dict(rows) == {"hrv_ms": 62.0, "resting_hr": 59.0, "steps": 544.0, "vo2_max": 46.0, "sleep_minutes": 269.0, "sleep_score": 63.0}

    _serve(monkeypatch, {
        "/v2/sleep": {"status": 0, "body": {"series": [{"date": D0, "data": {"total_sleep_time": 16140, "deepsleepduration": 3360, "sleep_score": 63, "hr_min": 59, "sleep_efficiency": 0.88}}]}},
        "/v2/measure": {"status": 0, "body": {"activities": [{"date": D0, "steps": 544, "distance": 410, "calories": 21, "moderate": 600, "intense": 300}]}},
        "/measure": {"status": 0, "body": {"measuregrps": [{"date": int(__import__("time").time()), "measures": [{"type": 1, "value": 71200, "unit": -3}]}]}},
    }, "withings_token")
    assert health.sync_one(health.Withings())["ok"] is True
    data = health.summary()
    assert data["today"]["weight_kg"]["value"] == 71.2
    assert {s["id"]: s["verified"] for s in data["sources"] if s["kind"] == "live"} == {
        "oura": True, "fitbit": True, "whoop": False, "withings": False, "ultrahuman": False,
        "polar": False, "strava": False, "googlefit": False}


def test_a_refused_token_becomes_a_status_not_an_exception(monkeypatch, caplog):
    _serve(monkeypatch, {"/daily_sleep": httpx.Response(401, json={"detail": "bad token"})}, "oura_token")
    result = asyncio.run(health.sync_all())[0]
    assert result["ok"] is False and "refused the token" in result["error"]
    assert next(s for s in health.summary()["sources"] if s["id"] == "oura")["error"] == result["error"]
    assert "tok-123" not in caplog.text and "tok-123" not in json.dumps(health.summary())
    monkeypatch.setattr(health.secrets, "get_key", lambda name: None)
    assert asyncio.run(health.sync_all()) == []  # nothing configured: nothing attempted


# -- estimates and summary --------------------------------------------------------------------------------

def test_estimates_are_flagged_and_never_replace_a_measured_value():
    for n in range(1, 8):
        day = (TODAY - timedelta(days=n)).isoformat()
        health.put([(day, "hrv_ms", 50), (day, "resting_hr", 60)], "phone", "push")
    health.put([(D0, "hrv_ms", 62.5), (D0, "resting_hr", 57), (D0, "sleep_minutes", 420), (D0, "sleep_efficiency", 90)], "phone", "push")
    data = health.summary()
    assert data["baseline"] == {"hrv_ms": 50.0, "resting_hr": 60.0}
    recovery, score = data["today"]["recovery"], data["today"]["sleep_score"]
    assert recovery["estimated"] is True and recovery["source"] == "estimate" and 75 <= recovery["value"] <= 100
    assert score["estimated"] is True and 80 <= score["value"] <= 100
    assert data["week"][-1]["estimated"] == ["recovery", "sleep_score"]
    health.put([(D0, "recovery", 31), (D0, "sleep_score", 40)], "oura", "live")
    measured = health.summary()["today"]
    assert measured["recovery"] == {"value": 31.0, "unit": "/100", "source": "oura", "estimated": False}
    assert measured["sleep_score"]["estimated"] is False


def test_no_estimate_without_a_baseline():
    health.put([(D0, "hrv_ms", 60), (D0, "resting_hr", 58)], "phone", "push")
    assert "recovery" not in health.summary()["today"]


def test_summary_shape_and_trend():
    empty = health.summary()
    assert set(empty) == {"connected", "last_sync", "today", "last_night", "week", "baseline", "sources"}
    assert empty["connected"] == [] and empty["last_sync"] is None and empty["today"] == {} and empty["last_night"] == {}
    assert [d["date"] for d in empty["week"]] == [(TODAY - timedelta(days=n)).isoformat() for n in range(6, -1, -1)]
    assert {s["kind"] for s in empty["sources"]} == {"live", "push", "import", "manual"}
    assert all({"id", "label", "kind", "connected", "verified", "needs", "last_sync", "error"} <= set(s) for s in empty["sources"])
    for n, steps in enumerate([9000, 8000, 7000, 3000, 2500, 2000]):
        health.put([((TODAY - timedelta(days=n)).isoformat(), "steps", steps)], "phone", "push")
    trend = health.trend("steps", 6)
    assert (trend["min"], trend["max"], trend["latest"], trend["direction"]) == (2000.0, 9000.0, 9000.0, "rising")
    assert health.trend("vo2_max")["readings"] == 0
    with pytest.raises(ToolError):
        health.trend("moonbeams")
    assert "SleepSession" in health.push_help()


def test_the_old_fitness_log_fills_gaps_as_a_manual_source(monkeypatch):
    monkeypatch.setattr(health, "_fitness_log", lambda days: {D0: {"steps": 3500.0, "sleep_minutes": 420.0}})
    today = health.summary()["today"]
    assert today["steps"] == {"value": 3500.0, "unit": "steps", "source": "manual", "estimated": False}
    health.put([(D0, "steps", 8000)], "phone", "push")
    assert health.summary()["today"]["steps"]["value"] == 8000.0


def test_health_tools_are_registered_and_answer():
    from jarvis import tools
    from jarvis.tools import health_tools

    assert {"health_summary", "health_sync", "health_import", "health_log", "health_sources", "health_trend"} <= set(tools.REGISTRY)
    empty = asyncio.run(tools.REGISTRY["health_summary"].handler(health_tools.HealthSummaryArgs()))
    assert empty["readings"] is False
    asyncio.run(tools.REGISTRY["health_log"].handler(health_tools.HealthLogArgs(metric="sleep_minutes", value=420)))
    shown = asyncio.run(tools.REGISTRY["health_summary"].handler(health_tools.HealthSummaryArgs()))
    assert shown["readings"] is True and shown["last_night"]["sleep_minutes"] == "420 min"
    assert "(estimate)" in shown["last_night"]["sleep_score"]
    sources = asyncio.run(tools.REGISTRY["health_sources"].handler(health_tools.HealthSourcesArgs()))
    assert "Samsung Galaxy Watch" in sources["how_to_connect"] and "Health Connect" in sources["phone_push"]
    assert asyncio.run(tools.REGISTRY["health_sync"].handler(health_tools.HealthSyncArgs()))["synced"] == []


# -- more connectors, importers and device routes ---------------------------------------------------------

def test_polar_strava_and_google_fit_parsing(monkeypatch):
    import time as _time

    _serve(monkeypatch, {
        "/nightly-recharge": {"recharges": [{"date": D0, "heart_rate_avg": 52, "heart_rate_variability_avg": 71}]},
        "/sleep": {"nights": [{"date": D0, "sleep_score": 81, "light_sleep": 14400, "deep_sleep": 5400, "rem_sleep": 6000,
                               "total_interruption_duration": 1200}]},
        "/activities": [{"start_time": f"{D0}T00:00:00", "steps": 9100, "active_calories": 480, "active_duration": "PT1H5M"}],
    }, "polar_token")
    assert health.sync_one(health.Polar())["ok"] is True
    today = health.summary()["today"]
    assert (today["hrv_ms"]["value"], today["resting_hr"]["value"], today["sleep_minutes"]["value"]) == (71.0, 52.0, 430.0)
    assert (today["steps"]["value"], today["active_minutes"]["value"], today["awake_minutes"]["value"]) == (9100.0, 65.0, 20.0)

    seen = _serve(monkeypatch, {"/athlete/activities": [
        {"start_date_local": f"{D1}T06:30:00Z", "moving_time": 1800, "distance": 5000.0, "kilojoules": 300},
        {"start_date_local": f"{D1}T18:00:00Z", "moving_time": 1200, "distance": 2500.0, "calories": 150}]}, "strava_token")
    assert health.sync_one(health.Strava())["ok"] is True and "after=" in str(seen[0].url)
    week = {d["date"]: d for d in health.summary()["week"]}
    assert (week[D1]["active_minutes"], week[D1]["distance_km"], week[D1]["calories"]) == (50.0, 7.5, 450.0)

    midnight = int(_time.mktime(TODAY.timetuple()) * 1000)
    _serve(monkeypatch, {
        "dataset:aggregate": {"bucket": [{"startTimeMillis": str(midnight), "dataset": [
            {"point": [{"dataTypeName": "com.google.step_count.delta", "value": [{"intVal": 4321}]}]},
            {"point": [{"dataTypeName": "com.google.distance.delta", "value": [{"fpVal": 3100.0}]}]},
            {"point": [{"dataTypeName": "com.google.calories.expended", "value": [{"fpVal": 2100.0}]}]}]}]},
        "/sessions": {"session": [{"startTimeMillis": str(midnight - 7 * 3600_000), "endTimeMillis": str(midnight + 3600_000)}]},
    }, "googlefit_token")
    rows = {(d, m): v for d, m, v in health.GoogleFit().fetch(2)}
    assert rows[(D0, "steps")] == 4321 and round(rows[(D0, "distance_km")], 2) == 3.1 and rows[(D0, "sleep_minutes")] == 480
    assert not any(m.startswith("_") for _, m in rows)  # whole-day energy is not passed off as active calories
    assert "retiring" in health.GoogleFit.needs


def _garmin(root):
    wellness = root / "DI_CONNECT" / "DI-Connect-Wellness"
    wellness.mkdir(parents=True)
    (wellness / "2026-11-01_2026-12-10_1234_sleepData.json").write_text(json.dumps([
        {"calendarDate": D0, "deepSleepSeconds": 3600, "lightSleepSeconds": 14400, "remSleepSeconds": 5400,
         "awakeSleepSeconds": 1800, "sleepScores": {"overallScore": 77}, "averageSpO2": 95.0}]), "utf-8")
    agg = root / "DI_CONNECT" / "DI-Connect-Aggregator"
    agg.mkdir(parents=True)
    (agg / "UDSFile_2026-11-01_2026-12-10.json").write_text(json.dumps([
        {"calendarDate": D0, "totalSteps": 8123, "restingHeartRate": 54, "activeKilocalories": 510, "totalDistanceMeters": 6400,
         "moderateIntensityMinutes": 20, "vigorousIntensityMinutes": 12,
         "allDayStress": {"aggregatorList": [{"type": "AWAKE", "averageStressLevel": 40}, {"type": "TOTAL", "averageStressLevel": 31}]}}]), "utf-8")
    return root


def test_garmin_account_export(tmp_path):
    result = health.import_path(_garmin(tmp_path / "garmin"))
    assert result["format"] == "Garmin Connect"
    today = health.summary()["today"]
    assert (today["sleep_minutes"]["value"], today["sleep_score"]["value"], today["steps"]["value"]) == (390.0, 77.0, 8123.0)
    assert (today["resting_hr"]["value"], today["active_minutes"]["value"], today["stress"]["value"]) == (54.0, 32.0, 31.0)
    assert today["distance_km"]["value"] == 6.4 and today["steps"]["source"] == "import:garmin"
    assert next(s for s in health.summary()["sources"] if s["id"] == "garmin")["connected"] is True


def test_google_fit_zepp_whoop_strava_and_oura_exports(tmp_path):
    fit = tmp_path / "fit" / "Takeout" / "Fit" / "Daily activity metrics"
    fit.mkdir(parents=True)
    (fit / "Daily activity metrics.csv").write_text(
        "Date,Move Minutes count,Calories (kcal),Distance (m),Heart Points,Step count,Sleep duration (ms),Deep sleeping duration (ms)\n"
        f"{D0},41,2100,3500,12,5200,25200000,5400000\n", "utf-8")
    assert health.import_path(tmp_path / "fit")["format"] == "Google Fit Takeout"
    today = health.summary()["today"]
    assert (today["steps"]["value"], today["active_minutes"]["value"], today["sleep_minutes"]["value"], today["deep_minutes"]["value"]) == (5200.0, 41.0, 420.0, 90.0)
    assert "calories" not in today  # that column is the whole day's burn, not active energy

    zepp = tmp_path / "zepp"
    (zepp / "ACTIVITY").mkdir(parents=True)
    (zepp / "SLEEP").mkdir()
    (zepp / "ACTIVITY" / "ACTIVITY_1700000000.csv").write_text(f"date,steps,distance,runDistance,calories\n{D1},7400,5100,0,260\n", "utf-8")
    (zepp / "SLEEP" / "SLEEP_1700000000.csv").write_text(
        f"date,deepSleepTime,shallowSleepTime,wakeTime,start,stop,REMTime\n{D1},95,250,12,2026-01-01 00:00:00+0000,2026-01-01 06:00:00+0000,70\n", "utf-8")
    assert health.import_path(zepp)["format"] == "Zepp Life / Mi Fitness"
    week = {d["date"]: d for d in health.summary()["week"]}
    assert (week[D1]["steps"], week[D1]["distance_km"], week[D1]["sleep_minutes"], week[D1]["rem_minutes"]) == (7400.0, 5.1, 415.0, 70.0)

    whoop = tmp_path / "whoop"
    whoop.mkdir()
    (whoop / "sleeps.csv").write_text(
        "Cycle start time,Wake onset,Sleep performance %,Asleep duration (min),Deep (SWS) duration (min),REM duration (min),Sleep efficiency %,Nap\n"
        f"{D1} 23:10:00,{D0} 06:40:00,88,402,84,96,93,false\n{D0} 14:00:00,{D0} 14:30:00,10,25,0,0,90,true\n", "utf-8")
    (whoop / "physiological_cycles.csv").write_text(
        "Cycle start time,Recovery score %,Resting heart rate (bpm),Heart rate variability (ms),Energy burned (cal)\n"
        f"{D0} 06:40:00,67,51,74,2400\n", "utf-8")
    rows = {(d, m): v for d, m, v in health.import_whoop(whoop)}
    assert health.detect_format(whoop) == "whoop"
    assert (rows[(D0, "sleep_minutes")], rows[(D0, "sleep_score")], rows[(D0, "recovery")], rows[(D0, "hrv_ms")]) == (402, 88, 67, 74)
    assert not any(m.startswith("_") for _, m in rows)

    strava = tmp_path / "strava"
    strava.mkdir()
    when = f"{TODAY.strftime('%b')} {TODAY.day}, {TODAY.year}, 6:30:00 AM"
    (strava / "activities.csv").write_text(
        "Activity ID,Activity Date,Activity Name,Activity Type,Elapsed Time,Distance,Moving Time,Distance,Calories\n"
        f'1,"{when}",Morning Run,Run,1900,5.02,1800,5020,410\n', "utf-8")
    assert health.detect_format(strava) == "strava" and health.detect_format(strava / "activities.csv") == "strava"
    rows = {(d, m): v for d, m, v in health.import_strava(strava)}
    assert (rows[(D0, "active_minutes")], rows[(D0, "distance_km")], rows[(D0, "calories")]) == (30.0, 5.02, 410.0)

    oura = tmp_path / "oura.csv"
    oura.write_text("date,Sleep Score,Total Sleep Duration,Deep Sleep Duration,Average HRV,Lowest Resting Heart Rate,Readiness Score,Steps\n"
                    f"{D1},84,27000,5400,66,49,79,10432\n", "utf-8")
    assert health.detect_format(oura) == "oura"
    rows = {(d, m): v for d, m, v in health.import_oura(oura)}
    assert (rows[(D1, "sleep_minutes")], rows[(D1, "deep_minutes")], rows[(D1, "recovery")], rows[(D1, "steps")]) == (450.0, 90.0, 79.0, 10432.0)


def test_a_single_export_file_is_read_without_its_neighbours(tmp_path):
    folder = tmp_path / "downloads"
    folder.mkdir()
    (folder / "private.csv").write_text(f"date,steps\n{D0},99999\n", "utf-8")
    (folder / "2026_sleepData.json").write_text(json.dumps([{"calendarDate": D0, "deepSleepSeconds": 3600, "lightSleepSeconds": 7200}]), "utf-8")
    assert health.detect_format(folder / "2026_sleepData.json") == "garmin"
    health.import_path(folder / "2026_sleepData.json")
    today = health.summary()["today"]
    assert today["sleep_minutes"]["value"] == 180.0 and "steps" not in today


def test_every_format_is_recognised(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "plain.csv").write_text(f"date,steps\n{D0},1\n", "utf-8")
    assert health.detect_format(plain / "plain.csv") == "csv" and health.detect_format(plain) == "csv"
    assert health.detect_format(_garmin(tmp_path / "g")) == "garmin"
    assert set(health._FORMAT_LABEL) == {"samsung", "apple", "fitbit", "csv", "garmin", "googlefit", "zepp", "whoop", "strava", "oura"}
    (tmp_path / "notes.txt").write_text("x", "utf-8")
    with pytest.raises(ToolError):
        health.detect_format(tmp_path / "notes.txt")


def test_sources_are_ordered_and_cover_watches_without_an_account(monkeypatch):
    sources = health.summary()["sources"]
    by_id = {s["id"]: s for s in sources}
    assert sources[-1]["id"] == "manual"
    kinds = [s["kind"] for s in sources[:-1]]
    assert kinds == sorted(kinds, key=["live", "push", "import"].index)  # nothing is connected yet
    galaxy = by_id["galaxy_watch"]
    assert galaxy["kind"] == "push" and "Download personal data" in galaxy["needs"] and "Health Connect" in galaxy["needs"]
    assert "Noise" in by_id["healthconnect_watches"]["label"] and by_id["healthconnect_watches"]["region_note"] == "popular in India"
    assert "region_note" not in by_id["oura"] and by_id["ultrahuman"]["region_note"] == "made in India"
    assert "companies" in by_id["garmin"]["needs"] and not by_id["garmin"]["connected"]
    assert {"polar", "strava", "googlefit", "zepp", "suunto", "coros"} <= set(by_id)
    health.put([(D0, "steps", 5000)], "phone", "push")
    health._mark_sync("phone", 1)
    monkeypatch.setattr(health.secrets, "get_key", lambda name: "t" if name == "strava_token" else None)
    after = health.summary()["sources"]
    assert [s["id"] for s in after[:2]] == ["strava", "phone"] and after[-1]["id"] == "manual"


@pytest.mark.parametrize("device, expected", [
    ("galaxy watch 4", "Samsung Galaxy Watch"), ("my Noise ColorFit", "Health Connect"), ("garmin fenix 7", "Export Your Data"),
    ("boAt Wave", "Health Connect"), ("Mi Band 8", "Zepp Life"), ("apple watch", "Export All Health Data"),
    ("huawei band", "not documented"), ("Polar Vantage", "polar_token"), ("some unknown gizmo", "no specific route"),
])
def test_sources_help_finds_the_device(device, expected):
    assert expected in health.sources_help(device)


def test_sources_help_lists_everything_and_the_tool_takes_a_device():
    from jarvis import tools
    from jarvis.tools import health_tools

    everything = health.sources_help()
    assert all(name in everything for name in ("Oura", "Garmin", "Samsung Galaxy Watch", "Apple Watch", "Strava"))
    answer = asyncio.run(tools.REGISTRY["health_sources"].handler(health_tools.HealthSourcesArgs(device="Galaxy Watch 4")))
    assert "Download personal data" in answer["steps"] and "Health Connect" in answer["phone_push"]


def test_tokens_never_reach_results_or_logs(monkeypatch, caplog):
    secret = "polar-secret-token-abcdef123456"
    monkeypatch.setattr(health, "TRANSPORT", httpx.MockTransport(lambda request: httpx.Response(500, text=f"boom {secret}")))
    monkeypatch.setattr(health.secrets, "get_key", lambda name: secret)
    with caplog.at_level("DEBUG"):
        results = asyncio.run(health.sync_all())
    assert {r["source"] for r in results} >= {"polar", "strava", "googlefit"} and not any(r["ok"] for r in results)
    assert secret not in json.dumps(results) and secret not in caplog.text
    assert secret not in json.dumps(health.summary()["sources"])
