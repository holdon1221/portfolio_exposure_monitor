from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from portfolio_monitor.models import iso, parse_iso

INTERVALS = {"1m": 1, "5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440, "1w": 10080, "1M": None, "1y": None}
HISTORY_QUALITY = ("exact", "proxy", "stale")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def bucket_start(t: datetime, interval: str) -> datetime:
    t = t.astimezone(timezone.utc)
    day = t.replace(hour=0, minute=0, second=0, microsecond=0)
    if interval == "1w":
        return day - timedelta(days=day.weekday())
    if interval == "1M":
        return day.replace(day=1)
    if interval == "1y":
        return day.replace(month=1, day=1)
    minutes = int((t - EPOCH).total_seconds() // 60)
    return EPOCH + timedelta(minutes=minutes - minutes % INTERVALS[interval])


def bucket_end(start: datetime, interval: str) -> datetime:
    if interval == "1M":
        return start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    if interval == "1y":
        return start.replace(year=start.year + 1)
    return start + timedelta(minutes=INTERVALS[interval])


def _usd(r) -> tuple[Decimal, Decimal, Decimal, Decimal, int] | None:
    if r["span_minutes"] == 1:
        try:
            rate = Decimal(r["usd_krw"]) if r["usd_krw"] is not None else None
        except ArithmeticError:
            return None
        if rate is None or not rate.is_finite() or rate <= 0:
            return None
        value = Decimal(r["close"]) / rate
        return value, value, value, value, 1
    if r["usd_samples"] and r["usd_open"] is not None:
        return (Decimal(r["usd_open"]), Decimal(r["usd_high"]), Decimal(r["usd_low"]), Decimal(r["usd_close"]),
                r["usd_samples"])
    return None


def _merge_usd(bar: dict, r) -> None:
    usd = _usd(r)
    if usd is None:
        return
    current = bar["usd"]
    if current is None:
        bar["usd"] = {"open": usd[0], "high": usd[1], "low": usd[2], "close": usd[3], "samples": usd[4],
                      "first_at": r["first_at"], "last_at": r["last_at"], "quality": r["quality"]}
        return
    current["high"], current["low"] = max(current["high"], usd[1]), min(current["low"], usd[2])
    current["close"], current["samples"] = usd[3], current["samples"] + usd[4]
    current["last_at"] = r["last_at"]
    current["quality"] = max(current["quality"], r["quality"], key=HISTORY_QUALITY.index)


def build_bars(rows, interval: str, now: datetime) -> tuple[list[dict], int]:
    bars: dict[datetime, dict] = {}
    omitted = 0
    for r in rows:
        if r["span_minutes"] > (INTERVALS[interval] or r["span_minutes"]):
            omitted += 1
            continue
        start = bucket_start(parse_iso(r["bucket"]), interval)
        high, low = Decimal(r["high"]), Decimal(r["low"])
        bar = bars.get(start)
        if bar is None:
            end = bucket_end(start, interval)
            bars[start] = {"start": iso(start), "end": iso(end), "open": Decimal(r["open"]), "high": high,
                           "low": low, "close": Decimal(r["close"]), "first_at": r["first_at"],
                           "last_at": r["last_at"], "samples": r["samples"], "quality": r["quality"],
                           "closed": now >= end, "usd": None}
            _merge_usd(bars[start], r)
            continue
        bar["high"], bar["low"] = max(bar["high"], high), min(bar["low"], low)
        bar["close"], bar["last_at"] = Decimal(r["close"]), r["last_at"]
        bar["samples"] += r["samples"]
        bar["quality"] = max(bar["quality"], r["quality"], key=HISTORY_QUALITY.index)
        _merge_usd(bar, r)
    return list(bars.values()), omitted
