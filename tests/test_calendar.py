"""Calendar feeds: ICS parsing, repeating events, time zones, and keeping the feed address out of sight."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

import pytest

from jarvis import tools
from jarvis.tools import calendar_tools as cal
from jarvis.tools.registry import ToolError

SECRET = "https://calendar.example.com/private-7f3a9c2e/basic.ics"


def ics(*events: str) -> bytes:
    body = "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", *events, "END:VCALENDAR", ""])
    return body.encode()


def vevent(*lines: str) -> str:
    return "\r\n".join(["BEGIN:VEVENT", *lines, "END:VEVENT"])


def starts(data: bytes, start: datetime, end: datetime) -> list[datetime]:
    return [begin for begin, _finish, _event in cal.expand(cal.parse(data), start, end)]


def as_local(year, month, day, hour, minute, offset_minutes) -> datetime:
    """A wall-clock time at a fixed offset from UTC, as this computer's local time."""
    zone = timezone(timedelta(minutes=offset_minutes))
    return datetime(year, month, day, hour, minute, tzinfo=zone).astimezone().replace(tzinfo=None)


# How Google Calendar and Outlook describe New York inside a feed. Python on Windows has no zone database,
# so this is what places such events correctly.
NEW_YORK = "\r\n".join([
    "BEGIN:VTIMEZONE", "TZID:America/New_York",
    "BEGIN:DAYLIGHT", "TZOFFSETFROM:-0500", "TZOFFSETTO:-0400", "TZNAME:EDT", "DTSTART:19700308T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU", "END:DAYLIGHT",
    "BEGIN:STANDARD", "TZOFFSETFROM:-0400", "TZOFFSETTO:-0500", "TZNAME:EST", "DTSTART:19701101T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU", "END:STANDARD", "END:VTIMEZONE"])


@pytest.fixture
def feed(monkeypatch, tmp_path):
    """One connected calendar whose content the test sets; nothing touches the network or the key store."""
    box = {"data": ics(), "calls": 0, "keys": {"calendar_ics_1": SECRET}}

    def fetch(url):
        box["calls"] += 1
        assert url == SECRET
        if isinstance(box["data"], Exception):
            raise box["data"]
        return box["data"]

    monkeypatch.setattr(cal, "fetcher", fetch)
    monkeypatch.setattr(cal.secrets, "get_key", lambda name: box["keys"].get(name))
    monkeypatch.setattr(cal, "_cache", {})
    monkeypatch.setattr(cal, "_status", {"errors": {}, "last_sync": None})
    monkeypatch.setattr(cal, "_LABELS", tmp_path / "labels.json")
    return box


def test_folded_lines_are_joined_and_text_is_cleaned():
    data = ics(vevent("UID:1", "DTSTART:20261202T090000", "DTEND:20261202T100000",
                      "SUMMARY:Quarterly plan", " ning\\, with finance", "\tand ops",
                      "LOCATION;LANGUAGE=en:Room \"A\"\\nSecond floor\x07"))
    event = cal.parse(data)[0]
    assert event.title == "Quarterly planning, with financeand ops"
    assert event.location == 'Room "A" Second floor'
    assert event.length == timedelta(hours=1)


def test_all_day_and_timed_events(feed):
    feed["data"] = ics(
        vevent("UID:a", "DTSTART;VALUE=DATE:20261203", "DTEND;VALUE=DATE:20261205", "SUMMARY:Conference"),
        vevent("UID:b", "DTSTART:20261202T150000", "DURATION:PT45M", "SUMMARY:Dentist", "LOCATION:Clinic"),
        vevent("UID:c", "DTSTART:20261202T170000Z", "DTEND:20261202T173000Z", "SUMMARY:Call"))
    events = cal.upcoming(48, now=datetime(2026, 12, 2, 8, 0))
    by_title = {e["title"]: e for e in events}
    assert by_title["Conference"] == {"title": "Conference", "start": "2026-12-03", "end": "2026-12-04",
                                      "all_day": True, "location": "", "calendar": "Calendar 1"}
    assert (by_title["Dentist"]["start"], by_title["Dentist"]["end"]) == ("2026-12-02T15:00", "2026-12-02T15:45")
    call = datetime(2026, 12, 2, 17, 0, tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
    assert by_title["Call"]["start"] == call.isoformat(timespec="minutes")
    assert [e["title"] for e in events][0] == "Dentist"  # sorted by day, then time


def test_events_already_under_way_are_included_and_past_ones_are_not(feed):
    feed["data"] = ics(vevent("UID:a", "DTSTART:20261202T090000", "DTEND:20261202T110000", "SUMMARY:Workshop"),
                       vevent("UID:b", "DTSTART:20261202T070000", "DTEND:20261202T080000", "SUMMARY:Gym"))
    assert [e["title"] for e in cal.upcoming(4, now=datetime(2026, 12, 2, 10, 0))] == ["Workshop"]


def test_time_zones_by_iana_and_windows_names():
    data = ics(NEW_YORK,
               vevent("UID:a", "DTSTART;TZID=America/New_York:20261202T090000", "DTEND;TZID=America/New_York:20261202T100000", "SUMMARY:NY"),
               vevent("UID:b", 'DTSTART;TZID="India Standard Time":20261202T183000', "SUMMARY:Outlook"),
               vevent("UID:c", "DTSTART;TZID=America/New_York:20260702T090000", "SUMMARY:NY summer"),
               vevent("UID:d", "DTSTART;TZID=Mars/Olympus_Mons:20261202T120000", "SUMMARY:Unknown zone"))
    found = {e.title: (begin, finish) for begin, finish, e in cal.expand(cal.parse(data), datetime(2026, 6, 1), datetime(2026, 12, 4))}
    assert found["NY"] == (as_local(2026, 12, 2, 9, 0, -300), as_local(2026, 12, 2, 10, 0, -300))  # winter: UTC-5
    assert found["NY summer"][0] == as_local(2026, 7, 2, 9, 0, -240)  # summer: UTC-4
    assert found["Outlook"][0] == as_local(2026, 12, 2, 18, 30, 330)
    assert found["Unknown zone"][0] == datetime(2026, 12, 2, 12, 0)  # nothing describes it: taken as local time


def test_cancelled_events_and_alarms_are_skipped():
    data = ics(vevent("UID:a", "DTSTART:20261202T090000", "SUMMARY:Off", "STATUS:CANCELLED"),
               vevent("UID:b", "DTSTART:20261202T100000", "SUMMARY:On", "BEGIN:VALARM", "SUMMARY:Reminder text",
                      "TRIGGER:-PT10M", "END:VALARM"),
               vevent("UID:c", "SUMMARY:No start"))
    assert [e.title for e in cal.parse(data)] == ["On"]


WINDOW = (datetime(2026, 12, 1), datetime(2027, 1, 1))


def test_daily_with_interval_and_count():
    data = ics(vevent("UID:a", "DTSTART:20261201T080000", "RRULE:FREQ=DAILY;INTERVAL=2;COUNT=4", "SUMMARY:Run"))
    assert [d.day for d in starts(data, *WINDOW)] == [1, 3, 5, 7]


def test_weekly_on_several_days_until_a_date():
    data = ics(vevent("UID:a", "DTSTART:20261201T180000", "RRULE:FREQ=WEEKLY;BYDAY=TU,TH;UNTIL=20261215", "SUMMARY:Class"))
    assert [(d.day, d.hour) for d in starts(data, *WINDOW)] == [(1, 18), (3, 18), (8, 18), (10, 18), (15, 18)]


def test_weekly_every_other_week_started_long_ago_is_found_without_walking_from_the_start():
    data = ics(vevent("UID:a", "DTSTART:20100104T093000", "RRULE:FREQ=WEEKLY;INTERVAL=2", "SUMMARY:Sync"))
    found = starts(data, datetime(2026, 12, 1), datetime(2026, 12, 31))
    assert found and all(d.weekday() == 0 and (d - datetime(2010, 1, 4, 9, 30)).days % 14 == 0 for d in found)
    assert len(found) in (2, 3)


def test_monthly_by_position_and_by_month_day():
    second_tuesday = ics(vevent("UID:a", "DTSTART:20260908T100000", "RRULE:FREQ=MONTHLY;BYDAY=2TU", "SUMMARY:Board"))
    assert [(d.month, d.day) for d in starts(second_tuesday, datetime(2026, 12, 1), datetime(2027, 3, 1))] == [(12, 8), (1, 12), (2, 9)]
    last_friday = ics(vevent("UID:b", "DTSTART:20260925T160000", "RRULE:FREQ=MONTHLY;BYDAY=-1FR", "SUMMARY:Demo"))
    assert [(d.month, d.day) for d in starts(last_friday, datetime(2026, 12, 1), datetime(2027, 2, 1))] == [(12, 25), (1, 29)]
    month_days = ics(vevent("UID:c", "DTSTART:20261101T090000", "RRULE:FREQ=MONTHLY;BYMONTHDAY=1,-1", "SUMMARY:Rent"))
    assert [(d.month, d.day) for d in starts(month_days, datetime(2026, 12, 1), datetime(2027, 1, 2))] == [(12, 1), (12, 31), (1, 1)]
    thirty_first = ics(vevent("UID:d", "DTSTART:20261031T090000", "RRULE:FREQ=MONTHLY", "SUMMARY:Report"))
    assert [(d.month, d.day) for d in starts(thirty_first, datetime(2026, 11, 1), datetime(2027, 2, 1))] == [(12, 31), (1, 31)]


def test_yearly_birthday_all_day(feed):
    feed["data"] = ics(vevent("UID:a", "DTSTART;VALUE=DATE:19900612", "RRULE:FREQ=YEARLY", "SUMMARY:Birthday"))
    events = cal.events_between(datetime(2027, 6, 1), datetime(2027, 6, 30))
    assert [(e["start"], e["end"], e["all_day"]) for e in events] == [("2027-06-12", "2027-06-12", True)]


def test_excluded_dates_and_a_moved_occurrence():
    data = ics(
        vevent("UID:s", "DTSTART;TZID=Asia/Kolkata:20261201T100000", "DTEND;TZID=Asia/Kolkata:20261201T103000",
               "RRULE:FREQ=DAILY;COUNT=5", "EXDATE;TZID=Asia/Kolkata:20261202T100000", "EXDATE:20261204T043000Z",
               "SUMMARY:Standup"),
        vevent("UID:s", "RECURRENCE-ID;TZID=Asia/Kolkata:20261203T100000", "DTSTART;TZID=Asia/Kolkata:20261203T150000",
               "DTEND;TZID=Asia/Kolkata:20261203T153000", "SUMMARY:Standup (moved)"))
    found = [(e.title, begin) for begin, _f, e in cal.expand(cal.parse(data), datetime(2026, 11, 30), datetime(2026, 12, 10))]
    assert found == [("Standup", as_local(2026, 12, 1, 10, 0, 330)),
                     ("Standup (moved)", as_local(2026, 12, 3, 15, 0, 330)),
                     ("Standup", as_local(2026, 12, 5, 10, 0, 330))]


def test_a_weekly_meeting_keeps_its_clock_time_across_a_daylight_saving_change():
    # US clocks go forward on 14 March 2027: 09:00 New York is 14:00 UTC before and 13:00 UTC after.
    data = ics(NEW_YORK, vevent("UID:a", "DTSTART;TZID=America/New_York:20270308T090000", "RRULE:FREQ=WEEKLY;COUNT=2", "SUMMARY:Review"))
    found = starts(data, datetime(2027, 3, 1), datetime(2027, 3, 31))
    as_utc = [d.astimezone(timezone.utc) for d in found]
    assert [(d.day, d.hour) for d in as_utc] == [(8, 14), (15, 13)]


def test_an_endless_rule_stops_at_the_step_ceiling(monkeypatch):
    monkeypatch.setattr(cal, "MAX_STEPS", 50)
    never = ics(vevent("UID:a", "DTSTART:20200101T090000", "RRULE:FREQ=MONTHLY;BYMONTHDAY=31;BYDAY=MO;COUNT=100000", "SUMMARY:X"))
    assert len(starts(never, datetime(2020, 1, 1), datetime(2099, 1, 1))) <= 50
    nonsense = ics(vevent("UID:b", "DTSTART:20200101T090000", "RRULE:FREQ=HOURLY;INTERVAL=abc", "SUMMARY:Y"))
    assert starts(nonsense, datetime(2020, 1, 1), datetime(2020, 2, 1)) == []


def test_webcal_is_read_as_https_and_other_schemes_are_refused():
    assert cal.normalise_address("webcal://cal.example.com/a.ics") == "https://cal.example.com/a.ics"
    with pytest.raises(ToolError):
        cal.normalise_address("http://cal.example.com/a.ics")


@pytest.mark.parametrize("url", ["https://127.0.0.1/cal.ics", "https://localhost/cal.ics", "https://192.168.1.10/cal.ics"])
def test_private_addresses_are_refused_and_reported_without_the_address(feed, monkeypatch, caplog, url):
    feed["keys"] = {"calendar_ics_2": url}
    monkeypatch.setattr(cal, "fetcher", cal._fetch)
    with caplog.at_level(logging.DEBUG):
        assert cal.upcoming(24) == []
    state = cal.status()
    assert state["feeds"] == 1 and state["errors"] == ["calendar_ics_2: Feeds on this computer or the local network are not allowed."]
    assert url not in caplog.text and url not in str(state)


def test_a_failing_feed_never_raises_and_never_shows_its_address(feed, caplog):
    import httpx

    feed["data"] = httpx.ConnectError(f"All connection attempts failed for {SECRET}")
    with caplog.at_level(logging.DEBUG):
        assert cal.upcoming(24) == []
        result = asyncio.run(tools.REGISTRY["calendar_events"].handler(cal.CalendarEventsArgs(days=3)))
        feeds = asyncio.run(tools.REGISTRY["calendar_feeds"].handler(cal.CalendarFeedsArgs()))
    everything = f"{caplog.text} {cal.status()} {result} {feeds}"
    assert "private-7f3a9c2e" not in everything and "calendar.example.com" not in everything
    assert cal.status()["errors"] == ["calendar_ics_1: it could not be reached (ConnectError)"]
    assert result["problems"] and feeds["connected"] == [{"name": "calendar_ics_1", "label": ""}]


def test_feeds_are_cached_and_the_last_good_copy_survives_an_outage(feed):
    feed["data"] = ics(vevent("UID:a", "DTSTART:20261202T150000", "SUMMARY:Dentist"))
    now = datetime(2026, 12, 2, 8, 0)
    assert len(cal.upcoming(24, now=now)) == 1 and len(cal.upcoming(24, now=now)) == 1
    assert feed["calls"] == 1
    name, (_at, mark, events) = next(iter(cal._cache.items()))
    cal._cache[name] = (time.monotonic() - cal.CACHE_S - 1, mark, events)  # the copy has gone stale
    feed["data"] = TimeoutError("slow")
    assert [e["title"] for e in cal.upcoming(24, now=now)] == ["Dentist"]
    assert cal.status()["errors"]


def test_nothing_connected_is_an_empty_calendar_with_instructions(feed):
    feed["keys"] = {}
    assert cal.upcoming() == []
    state = cal.status()
    assert state["feeds"] == 0 and "calendar_ics_1" in state["needs"] and "Settings" in state["needs"]
    result = asyncio.run(tools.REGISTRY["calendar_events"].handler(cal.CalendarEventsArgs()))
    assert result["connected"] == 0 and "never paste" in result["how_to_connect"].lower()
    assert feed["calls"] == 0


def test_a_calendar_can_be_named_and_the_name_is_stored_without_the_address(feed, tmp_path):
    feed["data"] = ics(vevent("UID:a", "DTSTART:20261202T150000", "SUMMARY:Dentist"))
    asyncio.run(tools.REGISTRY["calendar_feeds"].handler(cal.CalendarFeedsArgs(label_for="calendar_ics_1", label="Work")))
    assert cal.upcoming(24, now=datetime(2026, 12, 2, 8, 0))[0]["calendar"] == "Work"
    assert "example.com" not in (tmp_path / "labels.json").read_text("utf-8")


def test_calendar_tools_are_registered_and_event_text_is_tainted():
    assert tools.REGISTRY["calendar_events"].taints is True
    assert "calendar_feeds" in tools.REGISTRY
