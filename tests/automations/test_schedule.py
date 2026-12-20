"""Schedule math: RRULE via dateutil, orca's cron dialect, presets, zones and DST."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from pepo.automations import schedule as sch
from pepo.automations.schedule import Schedule, ScheduleError

NY = ZoneInfo("America/New_York")
SEOUL = ZoneInfo("Asia/Seoul")


def ms(*a, tz=NY) -> int:
    return int(datetime(*a, tzinfo=tz).timestamp() * 1000)


def wall(x: int, tz=NY) -> str:
    return datetime.fromtimestamp(x / 1000, tz).isoformat()


def nexts(s: Schedule, after: int, n: int, tz=NY) -> list[str]:
    out = []
    for _ in range(n):
        after = s.next_after(after)
        out.append(wall(after, tz))
    return out


START = ms(2026, 3, 1, 0, 0)


def test_daily_rrule_keeps_wall_time_in_its_zone():
    s = Schedule("rrule", "FREQ=DAILY;BYHOUR=9;BYMINUTE=0", ms(2026, 1, 1, tz=SEOUL), "Asia/Seoul")
    assert nexts(s, ms(2026, 12, 11, 9, 0, tz=SEOUL), 2, SEOUL) == [
        "2026-12-12T09:00:00+09:00",
        "2026-12-13T09:00:00+09:00",
    ]


@pytest.mark.parametrize(
    "kind,expr", [("rrule", "FREQ=DAILY;BYHOUR=2;BYMINUTE=30"), ("cron", "30 2 * * *")]
)
def test_spring_forward_gap_fires_the_gap_later(kind, expr):
    # 2026-03-08 02:30 does not exist in New York: it fires at 03:30 EDT, then 02:30 again.
    s = Schedule(kind, expr, START, "America/New_York")
    assert nexts(s, ms(2026, 3, 7, 3, 0), 2) == [
        "2026-03-08T03:30:00-04:00",
        "2026-03-09T02:30:00-04:00",
    ]


def test_fall_back_fixed_time_fires_once_on_the_first_pass():
    s = Schedule("cron", "30 1 * * *", START, "America/New_York")
    assert nexts(s, ms(2026, 10, 31, 3, 0), 2) == [
        "2026-11-01T01:30:00-04:00",
        "2026-11-02T01:30:00-05:00",
    ]


def test_fall_back_every_hour_cron_walks_both_passes():
    s = Schedule("cron", "30 * * * *", START, "America/New_York")
    assert nexts(s, ms(2026, 11, 1, 0, 0), 3) == [
        "2026-11-01T00:30:00-04:00",
        "2026-11-01T01:30:00-04:00",
        "2026-11-01T01:30:00-05:00",
    ]


@pytest.mark.parametrize(
    "expr,want,latest",
    [
        ("FREQ=HOURLY;BYMINUTE=30", "2026-11-01T02:30:00-05:00", "2026-11-01T01:30:00-04:00"),
        (
            "FREQ=DAILY;BYHOUR=1;BYMINUTE=30",
            "2026-11-02T01:30:00-05:00",
            "2026-11-01T01:30:00-04:00",
        ),
        # dateutil walks wall time: the repeated hour fires on its first pass only
        ("FREQ=MINUTELY;INTERVAL=15", "2026-11-01T02:00:00-05:00", "2026-11-01T01:45:00-04:00"),
    ],
)
def test_rrule_from_the_second_pass_of_a_fall_back_hour(expr, want, latest):
    # 01:20 EST is the second 01:20 of 2026-11-01 in New York (fold=1). dateutil compares
    # wall times there, so the first-pass 01:30 EDT (an earlier instant) came back and the
    # schedule ended with next_run_at None.
    s = Schedule("rrule", expr, START, "America/New_York")
    second_pass = int(datetime(2026, 11, 1, 6, 20, tzinfo=ZoneInfo("UTC")).timestamp() * 1000)
    assert wall(s.next_after(second_pass)) == want
    assert wall(s.latest_at_or_before(second_pass)) == latest


def test_cron_dialect_rules():
    # N/step is N-max/step; a bare N is only itself
    assert sorted(sch.parse_cron("50/5 * * * *").minutes) == [50, 55]
    assert sch.parse_cron("5 * * * *").minutes == frozenset({5})
    # weekday 7 and names are Sunday; ranges by name
    assert sch.parse_cron("0 9 * * 7").days_of_week == frozenset({0})
    assert sch.parse_cron("0 9 * JAN-MAR MON-FRI").months == frozenset({1, 2, 3})
    # both day fields restricted: either matches; */2 is not a restriction
    both = sch.parse_cron("0 9 1 * MON")
    assert both.dom_restricted and both.dow_restricted
    assert not sch.parse_cron("0 9 */2 * MON").dom_restricted
    s = Schedule("cron", "0 9 1 * MON", ms(2026, 6, 1), "America/New_York")
    got = nexts(s, ms(2026, 6, 1, 10, 0), 3)
    assert got == [
        "2026-06-08T09:00:00-04:00",
        "2026-06-15T09:00:00-04:00",
        "2026-06-22T09:00:00-04:00",
    ]
    # strict input refuses oversized steps and non-decimal numbers; stored rows keep reading
    with pytest.raises(ScheduleError, match="step must be between 1 and 60"):
        sch.parse_cron("*/90 * * * *", strict=True)
    assert sch.parse_cron("*/90 * * * *").minutes == frozenset({0})
    with pytest.raises(ScheduleError, match="five fields"):
        sch.parse_cron("* * * *")
    with pytest.raises(ScheduleError):
        sch.parse_cron("61 * * * *")


def test_every_ten_minutes_and_rare_dates():
    s = Schedule("cron", "*/10 * * * *", START, "UTC")
    a = ms(2026, 5, 5, 12, 3, tz=ZoneInfo("UTC"))
    assert s.next_after(a) == ms(2026, 5, 5, 12, 10, tz=ZoneInfo("UTC"))
    leap = Schedule("cron", "0 0 29 2 *", START, "UTC")
    assert wall(leap.next_after(START), ZoneInfo("UTC")) == "2028-02-29T00:00:00+00:00"


def test_latest_and_slot_counting():
    s = Schedule("rrule", "FREQ=HOURLY;BYMINUTE=0", START, "America/New_York")
    lo, hi = ms(2026, 4, 1, 3, 0), ms(2026, 4, 1, 7, 30)
    assert wall(s.latest_at_or_before(hi)) == "2026-04-01T07:00:00-04:00"
    count, oldest, newest = s.slots(lo, hi)
    assert count == 5 and oldest == lo and newest == ms(2026, 4, 1, 7, 0)
    c = Schedule("cron", "0 * * * *", START, "America/New_York")
    assert c.slots(lo, hi) == (count, oldest, newest)
    assert s.latest_at_or_before(START - 1) is None


def test_presets_and_words():
    now = ms(2026, 12, 11, 8, 0)
    assert sch.parse_trigger(
        "weekdays", time="08:30", day=None, timezone="Asia/Seoul", now=now
    ) == (
        "rrule",
        "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=8;BYMINUTE=30",
    )
    assert sch.parse_trigger("weekly", time=None, day=3, timezone="UTC", now=now)[1] == (
        "FREQ=WEEKLY;BYDAY=WE;BYHOUR=9;BYMINUTE=0"
    )
    assert sch.parse_trigger("hourly", time="10:15", day=None, timezone="UTC", now=now)[1] == (
        "FREQ=HOURLY;BYMINUTE=15"
    )
    assert sch.parse_trigger("0 9 * * 1-5", time=None, day=None, timezone="UTC", now=now) == (
        "cron",
        "0 9 * * 1-5",
    )
    assert sch.parse_trigger(
        "RRULE:FREQ=DAILY;INTERVAL=2", time=None, day=None, timezone="UTC", now=now
    ) == (
        "rrule",
        "FREQ=DAILY;INTERVAL=2",
    )
    assert sch.describe(
        "rrule", "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=9;BYMINUTE=0", "Asia/Seoul"
    ) == ("Weekdays at 09:00 (Asia/Seoul)")
    assert sch.describe("rrule", "FREQ=HOURLY;BYMINUTE=15", "UTC") == "Every hour at :15 (UTC)"
    assert (
        sch.describe("rrule", "FREQ=WEEKLY;BYDAY=MO;BYHOUR=7;BYMINUTE=5", "UTC")
        == "Mondays at 07:05 (UTC)"
    )
    assert sch.describe("cron", "0 9 * * *", "UTC") == "cron 0 9 * * * (UTC)"


@pytest.mark.parametrize(
    "trigger,kw,msg",
    [
        ("0 0 30 2 *", {}, "never runs"),
        ("*/90 * * * *", {}, "step"),
        ("FREQ=DAILY;COUNT=1", {}, "no run after now"),
        ("FREQ=SOMETIMES", {}, "Invalid RRULE"),
        ("daily", {"time": "25:00"}, "HH:MM"),
        ("weekly", {"day": 9}, "0-6"),
        ("daily", {"timezone": "Mars/Base"}, "Unknown time zone"),
    ],
)
def test_bad_triggers_say_why(trigger, kw, msg):
    args = {"time": None, "day": None, "timezone": "UTC", "now": ms(2026, 12, 11)} | kw
    with pytest.raises(ScheduleError, match=msg):
        sch.parse_trigger(trigger, **args)


def test_local_zone_follows_tz(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Seoul")
    assert sch.local_zone_name() == "Asia/Seoul"
    monkeypatch.setenv("TZ", "Nowhere/Land")
    assert sch.local_zone_name()  # falls back to /etc/localtime or UTC
