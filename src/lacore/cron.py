"""Five-field cron expressions (minute hour day-of-month month day-of-week), stdlib only.

Supported: `*`, lists (`1,15`), ranges (`9-17`), steps (`*/5`, `10-30/5`), month and weekday names (`jan`, `mon`),
weekday 0-7 (0 and 7 are Sunday). Like classic cron, when BOTH day-of-month and day-of-week are restricted a day
matches if EITHER does. Times are wall-clock in a fixed UTC offset (no DST tables, by design: the host passes the
offset it wants). Not supported: `@daily` style aliases, `L`/`W`/`#`, seconds, years - a bad expression raises
`ValueError` instead of being guessed at.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

_MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
_DAYS = {d: i for i, d in enumerate("sun mon tue wed thu fri sat".split())}
_RANGES = (("minute", 0, 59, None), ("hour", 0, 23, None), ("day", 1, 31, None), ("month", 1, 12, _MONTHS),
           ("weekday", 0, 7, _DAYS))


@dataclass(frozen=True)
class Cron:
    minutes: frozenset
    hours: frozenset
    days: frozenset
    months: frozenset
    weekdays: frozenset          # 0 = Sunday .. 6 = Saturday
    day_star: bool
    weekday_star: bool
    text: str = ""

    def day_ok(self, d: datetime) -> bool:
        dom = d.day in self.days
        dow = ((d.weekday() + 1) % 7) in self.weekdays
        if self.day_star and self.weekday_star:
            return True
        if self.day_star:
            return dow
        if self.weekday_star:
            return dom
        return dom or dow


def _value(tok: str, names, lo: int, hi: int, field: str) -> int:
    t = tok.strip().lower()
    if names and t in names:
        return names[t]
    if not t.isdigit():
        raise ValueError(f"cron {field}: bad value {tok!r}")
    v = int(t)
    if not lo <= v <= hi:
        raise ValueError(f"cron {field}: {v} is outside {lo}-{hi}")
    return v


def _field(text: str, field: str, lo: int, hi: int, names) -> tuple[frozenset, bool]:
    out: set[int] = set()
    star = False
    for part in text.split(","):
        if not part:
            raise ValueError(f"cron {field}: empty list item")
        step = 1
        if "/" in part:
            part, _, s = part.partition("/")
            if not s.isdigit() or int(s) < 1:
                raise ValueError(f"cron {field}: bad step {s!r}")
            step = int(s)
        if part == "*":
            a, b = lo, hi
            star = star or (step == 1 and len(text.split(",")) == 1)
        elif "-" in part:
            x, _, y = part.partition("-")
            a, b = _value(x, names, lo, hi, field), _value(y, names, lo, hi, field)
            if a > b:
                raise ValueError(f"cron {field}: reversed range {part!r}")
        else:
            a = _value(part, names, lo, hi, field)
            b = hi if step > 1 else a            # "5/15" means 5-max step 15, like most crons
        out.update(range(a, b + 1, step))
    return frozenset(out), star


def parse(expr: str) -> Cron:
    parts = str(expr).split()
    if len(parts) != 5:
        raise ValueError("cron needs 5 fields: minute hour day month weekday")
    sets, stars = [], []
    for text, (name, lo, hi, names) in zip(parts, _RANGES):
        s, star = _field(text, name, lo, hi, names)
        sets.append(s)
        stars.append(star)
    weekdays = frozenset(d % 7 for d in sets[4])       # 7 -> 0
    return Cron(sets[0], sets[1], sets[2], sets[3], weekdays, stars[2], stars[4], " ".join(parts))


def next_after(cron: Cron, ts: float, utc_offset_minutes: int = 0, horizon_days: int = 366 * 5) -> float | None:
    """The first matching minute strictly after `ts` (epoch seconds), or None when nothing matches within
    `horizon_days` (for example `0 0 30 2 *`)."""
    tz = timezone(timedelta(minutes=utc_offset_minutes))
    t = datetime.fromtimestamp(ts, tz).replace(second=0, microsecond=0) + timedelta(minutes=1)
    end = t + timedelta(days=horizon_days)
    while t < end:
        if t.month not in cron.months:
            t = (t.replace(day=1, hour=0, minute=0) + timedelta(days=32)).replace(day=1)
            continue
        if not cron.day_ok(t):
            t = t.replace(hour=0, minute=0) + timedelta(days=1)
            continue
        if t.hour not in cron.hours:
            t = t.replace(minute=0) + timedelta(hours=1)
            continue
        if t.minute not in cron.minutes:
            t += timedelta(minutes=1)
            continue
        return t.timestamp()
    return None
