"""When an automation runs: an RFC 5545 RRULE (python-dateutil), a 5-field cron, or a preset.

Times are read on the automation's own wall clock (`timezone`, an IANA name), so a run at 09:00 in
Asia/Seoul stays at 09:00 there whatever the host's zone is
(tmp/orca/src/shared/automations/scheduling/automation-schedule-calendar.ts:1-2).

DST, as orca resolves it (automation-schedule-occurrences.ts:56-57, automation-schedule-calendar.ts
:89): a wall time that does not exist (spring forward) fires the gap's length later; a wall time
that happens twice (fall back) fires once, on its first pass. zoneinfo gives exactly that with
fold=0, which is what dateutil and `_instant` build.

Cron dialect (vixie/POSIX, ported from tmp/orca/src/shared/automations/scheduling/
automation-cron-field-parsing.ts:1-7,65-147 and automation-cron-occurrence.ts:38-52):
- `N/step` is `N-max/step`; a bare `N` is only itself;
- a day field is restricted iff no term of it starts with `*`; when both day fields are
  restricted a day matches on either, otherwise on both;
- new input refuses a step larger than the field's distinct values and non-decimal numbers;
- weekday 7 is Sunday; names JAN..DEC and SUN..SAT (and SU..SA) are accepted.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dateutil import rrule as du_rrule

MINUTE_MS = 60_000
# Valid crons like Feb 29 can wait 8 years across a non-leap century.
# tmp/orca/src/shared/automations/scheduling/automation-schedule-occurrences.ts:13-15
CRON_SCAN_DAYS = 9 * 366
CRON_EXPRESSION_MAX_BYTES = 2 * 1024  # automation-schedule-parsing.ts:18
SLOT_COUNT_CAP = 100_000  # counting missed slots stops here (a minutely cron down for months)

PRESETS = ("hourly", "daily", "weekdays", "weekly")
DAY_CODES = ("SU", "MO", "TU", "WE", "TH", "FR", "SA")
DAY_WORDS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")

MONTH_NAMES = {
    m: i + 1
    for i, m in enumerate(
        ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
    )
}
DAY_NAMES = {
    **{c: i for i, c in enumerate(DAY_CODES)},
    **{n: i for i, n in enumerate(["SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"])},
}


class ScheduleError(ValueError):
    """Input that names no schedule pepo can run; the message says what is accepted."""


# ------------------------------------------------------------------ zones


def local_zone_name() -> str:
    """The host's IANA zone: $TZ when it names one, else /etc/localtime's link, else UTC."""
    tz = os.environ.get("TZ", "").lstrip(":")
    if tz and _known_zone(tz):
        return tz
    try:
        target = str(Path("/etc/localtime").resolve())
    except OSError:
        target = ""
    if "zoneinfo/" in target:
        name = target.split("zoneinfo/", 1)[1]
        if _known_zone(name):
            return name
    return "UTC"


def _known_zone(name: str) -> bool:
    try:
        ZoneInfo(name)
        return True
    except (ZoneInfoNotFoundError, ValueError):
        return False


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        # tmp/orca/src/shared/automations/scheduling/automation-schedule-calendar.ts:134-136
        raise ScheduleError(
            f'Unknown time zone "{name}"; use an IANA name like America/New_York.'
        ) from None


def _wall(ts: int, tz: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(ts / 1000, tz)


def _instant(d: date, hour: int, minute: int, tz: ZoneInfo) -> int:
    """Wall time -> ms. fold=0: a skipped time moves forward, a repeated one takes the first."""
    dt = datetime(d.year, d.month, d.day, hour, minute, tzinfo=tz)
    return int(dt.timestamp() * 1000)


def floor_minute(ts: int) -> int:
    return ts - ts % MINUTE_MS


# ------------------------------------------------------------------ cron


@dataclass(frozen=True)
class Cron:
    minutes: frozenset[int]
    hours: frozenset[int]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week: frozenset[int]  # 0 = Sunday
    dom_restricted: bool
    dow_restricted: bool
    fixed_time: bool  # no `*` in minute or hour: each time is one wall-clock moment

    def date_matches(self, d: date) -> bool:
        # tmp/orca/src/shared/automations/scheduling/automation-cron-occurrence.ts:38-52
        if d.month not in self.months:
            return False
        dom = d.day in self.days_of_month
        dow = (d.weekday() + 1) % 7 in self.days_of_week
        if self.dom_restricted and self.dow_restricted:
            return dom or dow
        return dom and dow


def _cron_int(value: str, strict: bool) -> int:
    if strict and not re.fullmatch(r"\d+", value):
        raise ValueError
    return int(value)


def _cron_number(value: str, names: dict[str, int] | None, field: str, strict: bool) -> int:
    upper = value.upper()
    if names and upper in names:
        return names[upper]
    try:
        return _cron_int(upper, strict)
    except ValueError:
        raise ScheduleError(f"Invalid cron {field}.") from None


def _cron_field(
    value: str,
    lo: int,
    hi: int,
    field: str,
    *,
    strict: bool,
    names: dict[str, int] | None = None,
    sunday7: bool = False,
    distinct: int | None = None,
) -> frozenset[int]:
    """tmp/orca/src/shared/automations/scheduling/automation-cron-field-parsing.ts:65-142"""
    out: set[int] = set()
    norm = (lambda v: 0 if v == 7 else v) if sunday7 else (lambda v: v)
    for raw in value.split(","):
        part = raw.strip()
        if not part:
            raise ScheduleError(f"Invalid cron {field}.")
        pieces = part.split("/")
        if len(pieces) > 2 or not pieces[0]:
            raise ScheduleError(f"Invalid cron {field}.")
        rng, step_s = pieces[0], (pieces[1] if len(pieces) == 2 else None)
        try:
            step = 1 if step_s is None else _cron_int(step_s, strict)
        except ValueError:
            raise ScheduleError(f"Invalid cron {field}.") from None
        if step < 1:
            raise ScheduleError(f"Invalid cron {field}.")
        size = distinct if distinct is not None else hi - lo + 1
        if strict and step > size:
            raise ScheduleError(f"Cron {field} step must be between 1 and {size}.")
        if rng == "*":
            start, end = lo, hi
        elif "-" in rng:
            ends = rng.split("-")
            if len(ends) != 2 or not ends[0] or not ends[1]:
                raise ScheduleError(f"Invalid cron {field}.")
            start = _cron_number(ends[0], names, field, strict)
            end = _cron_number(ends[1], names, field, strict)
        else:
            start = _cron_number(rng, names, field, strict)
            # `N/step` is the open-ended `N-max/step` sequence; a bare `N` is only itself.
            end = start if step_s is None else hi
        if not (lo <= start <= hi and lo <= end <= hi and start <= end):
            raise ScheduleError(f"Invalid cron {field}.")
        out.update(norm(v) for v in range(start, end + 1, step))
    if not out:
        raise ScheduleError(f"Invalid cron {field}.")
    return frozenset(out)


def _restricted(field: str) -> bool:
    # tmp/orca/src/shared/automations/scheduling/automation-cron-field-parsing.ts:144-147
    return not any(term.split("/")[0].strip() == "*" for term in field.split(","))


@lru_cache(maxsize=256)
def parse_cron(expr: str, strict: bool = False) -> Cron:
    """tmp/orca/src/shared/automations/scheduling/automation-schedule-parsing.ts:112-161"""
    if len(expr.encode()) > CRON_EXPRESSION_MAX_BYTES:
        raise ScheduleError("Cron schedule is too long.")
    parts = expr.split()
    if len(parts) != 5:
        raise ScheduleError("Cron schedule must have five fields.")
    minute, hour, dom, month, dow = parts
    return Cron(
        minutes=_cron_field(minute, 0, 59, "minute", strict=strict),
        hours=_cron_field(hour, 0, 23, "hour", strict=strict),
        days_of_month=_cron_field(dom, 1, 31, "day of month", strict=strict),
        months=_cron_field(month, 1, 12, "month", strict=strict, names=MONTH_NAMES),
        days_of_week=_cron_field(
            dow, 0, 7, "day of week", strict=strict, names=DAY_NAMES, sunday7=True, distinct=7
        ),
        dom_restricted=_restricted(dom),
        dow_restricted=_restricted(dow),
        fixed_time=_restricted(minute) and _restricted(hour),
    )


def cron_has_occurrence(rule: Cron, anchor: int, tz: ZoneInfo) -> bool:
    """tmp/orca/src/shared/automations/scheduling/automation-cron-occurrence.ts:54-63"""
    d = _wall(anchor, tz).date()
    for i in range(CRON_SCAN_DAYS):
        if rule.date_matches(d + timedelta(days=i)):
            return True
    return False


def _cron_times_on(rule: Cron, d: date, tz: ZoneInfo) -> list[int]:
    if not rule.date_matches(d):
        return []
    return sorted({_instant(d, h, m, tz) for h in rule.hours for m in rule.minutes})


def _cron_next(rule: Cron, dtstart: int, after: int, tz: ZoneInfo) -> int | None:
    if rule.fixed_time:
        # Fixed times resolve like RRULE times (automation-schedule-occurrences.ts:56-69).
        anchor = max(dtstart - 1, after)
        d = _wall(anchor, tz).date()
        for i in range(CRON_SCAN_DAYS):
            for c in _cron_times_on(rule, d + timedelta(days=i), tz):
                if c > anchor:
                    return c
        return None
    # Walk absolute minutes (a fall-back hour has two passes); skip whole days and hours that
    # cannot match. automation-schedule-occurrences.ts:81-98
    c = floor_minute(max(dtstart, after))
    if c <= after or c < dtstart:
        c += MINUTE_MS
    end = c + CRON_SCAN_DAYS * 24 * 60 * MINUTE_MS
    while c < end:
        w = _wall(c, tz)
        if not rule.date_matches(w.date()):
            nxt = w.date() + timedelta(days=1)
            c = max(c + MINUTE_MS, _instant(nxt, 0, 0, tz))
            continue
        if w.hour not in rule.hours:
            c += (60 - w.minute) * MINUTE_MS
            continue
        if w.minute in rule.minutes:
            return c
        c += MINUTE_MS
    return None


def _cron_latest(rule: Cron, dtstart: int, now: int, tz: ZoneInfo) -> int | None:
    if now < dtstart:
        return None
    if rule.fixed_time:
        d = _wall(now, tz).date()
        start_day = _wall(dtstart, tz).date() - timedelta(days=1)
        while d >= start_day:
            times = [c for c in _cron_times_on(rule, d, tz) if dtstart <= c <= now]
            if times:
                return times[-1]
            d -= timedelta(days=1)
        return None
    c = floor_minute(now)
    while c >= dtstart:
        w = _wall(c, tz)
        if not rule.date_matches(w.date()):
            c = min(c - MINUTE_MS, _instant(w.date(), 0, 0, tz) - MINUTE_MS)
            continue
        if w.hour not in rule.hours:
            c -= (w.minute + 1) * MINUTE_MS
            continue
        if w.minute in rule.minutes:
            return c
        c -= MINUTE_MS
    return None


# ------------------------------------------------------------------ rrule


def normalize_rrule(body: str) -> str:
    s = body.strip()
    if s.upper().startswith("RRULE:"):
        s = s[6:]
    return s.strip().rstrip(";")


@lru_cache(maxsize=256)
def _rrule(body: str, dtstart: int, tz_name: str) -> du_rrule.rrule:
    tz = zone(tz_name)
    if "\n" in body or "DTSTART" in body.upper():
        raise ScheduleError("Give the RRULE body only (FREQ=...;...), without DTSTART lines.")
    try:
        rule = du_rrule.rrulestr(body, dtstart=_wall(dtstart, tz), cache=True)
    except (ValueError, TypeError) as e:
        raise ScheduleError(f"Invalid RRULE: {e}") from None
    if not isinstance(rule, du_rrule.rrule):
        raise ScheduleError("Invalid RRULE.")
    return rule


def _ms(dt: datetime | None) -> int | None:
    return None if dt is None else int(dt.timestamp() * 1000)


# ------------------------------------------------------------------ one API


@dataclass(frozen=True)
class Schedule:
    kind: Literal["rrule", "cron"]
    expr: str
    dtstart: int
    tz_name: str

    @property
    def tz(self) -> ZoneInfo:
        return zone(self.tz_name)

    def next_after(self, after: int) -> int | None:
        """The first slot strictly after `after` (and at or after dtstart)."""
        if self.kind == "cron":
            return _cron_next(parse_cron(self.expr), self.dtstart, after, self.tz)
        rule = _rrule(self.expr, self.dtstart, self.tz_name)
        # dateutil compares datetimes of one tzinfo by wall time and ignores `fold`. So when
        # `after` is in the second pass of a fall-back hour, the occurrences it returns first
        # (later wall time, but on the first pass) are earlier instants: walk on in wall order
        # until one is really after. A spring-forward gap can also map two wall times to one
        # instant; the same walk steps past the repeat.
        for dt in rule.xafter(_wall(after, self.tz), inc=False):
            got = _ms(dt)
            if got is not None and got > after and got >= self.dtstart:
                return got
        return None

    def latest_at_or_before(self, now: int) -> int | None:
        if now < self.dtstart:
            return None
        if self.kind == "cron":
            return _cron_latest(parse_cron(self.expr), self.dtstart, now, self.tz)
        rule = _rrule(self.expr, self.dtstart, self.tz_name)
        w = _wall(now, self.tz)
        start = rule.before(w, inc=True)
        best = _ms(start)
        if best is not None and not self.dtstart <= best <= now:
            best = None
        # In a fall-back hour's second pass, first-pass occurrences with a later wall time are
        # still at or before `now` (see next_after).
        for dt in rule.xafter(start or w, inc=False):
            got = _ms(dt)
            if got is None or got > now:
                break
            if got >= self.dtstart and (best is None or got > best):
                best = got
        return best

    def slots(
        self, lo: int, hi: int, cap: int = SLOT_COUNT_CAP
    ) -> tuple[int, int | None, int | None]:
        """(count, oldest, newest) of the slots s with lo <= s <= hi (count stops at cap)."""
        count, oldest, newest = 0, None, None
        cur = lo - 1
        while count < cap:
            nxt = self.next_after(cur)
            if nxt is None or nxt > hi:
                break
            count += 1
            oldest = nxt if oldest is None else oldest
            newest = nxt
            cur = nxt
        if count >= cap:
            newest = self.latest_at_or_before(hi)
        return count, oldest, newest


def schedule_of(
    *, rrule: str | None, cron: str | None, dtstart: int, timezone: str
) -> Schedule | None:
    if rrule:
        return Schedule("rrule", rrule, dtstart, timezone)
    if cron:
        return Schedule("cron", cron, dtstart, timezone)
    return None


# ------------------------------------------------------------------ input


def parse_time(value: str | None) -> tuple[int, int]:
    """`--time HH:MM`, default 09:00 (tmp/orca/src/cli/specs/automations.ts:64)."""
    if value is None or value == "":
        return 9, 0
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", value.strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ScheduleError(f"--time takes HH:MM (24 hour), not {value!r}.")
    return int(m.group(1)), int(m.group(2))


def build_preset_rrule(preset: str, hour: int, minute: int, day: int | None = None) -> str:
    """tmp/orca/src/shared/automations/scheduling/automation-schedule-occurrences.ts:115-134"""
    if preset == "hourly":
        return f"FREQ=HOURLY;BYMINUTE={minute}"
    if preset == "weekdays":
        return f"FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR={hour};BYMINUTE={minute}"
    if preset == "weekly":
        d = DAY_CODES[max(0, min(6, 1 if day is None else day))]
        return f"FREQ=WEEKLY;BYDAY={d};BYHOUR={hour};BYMINUTE={minute}"
    return f"FREQ=DAILY;BYHOUR={hour};BYMINUTE={minute}"


TRIGGER_HELP = (
    "Use a preset (hourly, daily, weekdays, weekly with --time HH:MM and --day 0-6), a 5-field "
    'cron like "0 9 * * 1-5", or an RRULE body like "FREQ=WEEKLY;BYDAY=MO;BYHOUR=9;BYMINUTE=0".'
)


def parse_trigger(
    trigger: str, *, time: str | None, day: int | None, timezone: str, now: int
) -> tuple[Literal["rrule", "cron"], str]:
    """A `--trigger` value -> ("rrule", body) or ("cron", expr), checked to run at least once.
    tmp/orca/src/cli/specs/automations.ts:64 and automation-schedule-parsing.ts:204-250."""
    t = trigger.strip()
    if not t:
        raise ScheduleError(f"Empty trigger. {TRIGGER_HELP}")
    if day is not None and not 0 <= day <= 6:
        raise ScheduleError("--day takes 0-6 (0 = Sunday, 1 = Monday).")
    tz = zone(timezone)
    if t.lower() in PRESETS:
        hour, minute = parse_time(time)
        return "rrule", build_preset_rrule(t.lower(), hour, minute, day)
    if "=" in t:
        body = normalize_rrule(t)
        rule = _rrule(body, floor_minute(now), timezone)
        if rule.after(_wall(now, tz), inc=False) is None:
            raise ScheduleError("That RRULE has no run after now.")
        return "rrule", body
    try:
        rule_c = parse_cron(" ".join(t.split()), strict=True)
    except ScheduleError as e:
        raise ScheduleError(f"{e} {TRIGGER_HELP}") from None
    if not cron_has_occurrence(rule_c, now, tz):
        raise ScheduleError(f"That cron never runs. {TRIGGER_HELP}")
    return "cron", " ".join(t.split())


# ------------------------------------------------------------------ words


def _hhmm(h: int, m: int) -> str:
    return f"{h:02d}:{m:02d}"


def _rrule_parts(body: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in body.split(";"):
        k, _, v = part.partition("=")
        if k and v:
            out[k.strip().upper()] = v.strip().upper()
    return out


def describe(kind: str | None, expr: str | None, timezone: str) -> str | None:
    """ "Weekdays at 09:00 (Asia/Seoul)". Presets read like orca's parseAutomationRrule
    (automation-schedule-parsing.ts:288-318); anything else is shown as written."""
    if not kind or not expr:
        return None
    if kind == "cron":
        return f"cron {expr} ({timezone})"
    p = _rrule_parts(expr)
    freq = p.get("FREQ")
    known = {"FREQ", "BYDAY", "BYHOUR", "BYMINUTE"}
    if set(p) <= known and p.get("BYMINUTE", "0").isdigit() and p.get("BYHOUR", "9").isdigit():
        h, m = int(p.get("BYHOUR", "9")), int(p.get("BYMINUTE", "0"))
        days = [d for d in p.get("BYDAY", "").split(",") if d]
        if freq == "HOURLY" and "BYHOUR" not in p and not days:
            return f"Every hour at :{m:02d} ({timezone})"
        if freq == "DAILY" and not days:
            return f"Daily at {_hhmm(h, m)} ({timezone})"
        if freq == "WEEKLY" and days == ["MO", "TU", "WE", "TH", "FR"]:
            return f"Weekdays at {_hhmm(h, m)} ({timezone})"
        if freq == "WEEKLY" and len(days) == 1 and days[0] in DAY_CODES:
            return f"{DAY_WORDS[DAY_CODES.index(days[0])]}s at {_hhmm(h, m)} ({timezone})"
    return f"RRULE {expr} ({timezone})"
