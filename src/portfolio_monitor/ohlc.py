from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from portfolio_monitor.models import iso, parse_iso
from portfolio_monitor.storage.db import write_tx

INTERVALS = {"1m": 1, "5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440, "1w": 10080, "1M": None, "1y": None}
HISTORY_QUALITY = ("exact", "proxy", "stale")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
HISTORY_RETENTION = timedelta(days=90)
STORED = ("open", "high", "low", "close", "first_at", "last_at", "samples", "quality", "usd_open", "usd_high",
          "usd_low", "usd_close", "usd_samples", "usd_first_at", "usd_last_at", "usd_quality", "minutes")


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


def _usd(r) -> dict | None:
    if r["span_minutes"] == 1:
        try:
            rate = Decimal(r["usd_krw"]) if r["usd_krw"] is not None else None
        except ArithmeticError:
            return None
        if rate is None or not rate.is_finite() or rate <= 0:
            return None
        value = Decimal(r["close"]) / rate
        return {"open": value, "high": value, "low": value, "close": value, "samples": 1,
                "first_at": r["first_at"], "last_at": r["last_at"], "quality": r["quality"]}
    if r["usd_samples"] and r["usd_open"] is not None:
        return {"open": Decimal(r["usd_open"]), "high": Decimal(r["usd_high"]), "low": Decimal(r["usd_low"]),
                "close": Decimal(r["usd_close"]), "samples": r["usd_samples"], "first_at": r["usd_first_at"],
                "last_at": r["usd_last_at"], "quality": r["usd_quality"]}
    return None


def _merge_usd(bar: dict, r) -> None:
    usd = _usd(r)
    if usd is None:
        return
    current = bar["usd"]
    if current is None:
        bar["usd"] = usd
        return
    current["high"], current["low"] = max(current["high"], usd["high"]), min(current["low"], usd["low"])
    current["close"], current["samples"] = usd["close"], current["samples"] + usd["samples"]
    current["last_at"] = usd["last_at"]
    current["quality"] = max(current["quality"], usd["quality"], key=HISTORY_QUALITY.index)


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


def _stored(bar: dict) -> tuple:
    usd = bar["usd"] or {}
    return (str(bar["open"]), str(bar["high"]), str(bar["low"]), str(bar["close"]), bar["first_at"], bar["last_at"],
            bar["samples"], bar["quality"], *[None if k not in usd else str(usd[k]) for k in ("open", "high", "low",
                                                                                              "close")],
            usd.get("samples", 0), usd.get("first_at"), usd.get("last_at"), usd.get("quality"), bar["minutes"])


def eligible_minutes(conn, now: datetime, keep: timedelta = HISTORY_RETENTION) -> list[tuple]:
    return [tuple(r) for r in conn.execute("SELECT * FROM nav_history WHERE span_minutes = 1 AND bucket < ? ORDER BY bucket",
                                           (iso(bucket_start(now - keep, "5m")),))]


def five_minute_bars(rows, now: datetime) -> list[dict]:
    bars, _ = build_bars(rows, "5m", now)
    masks: dict[str, int] = {}
    for r in rows:
        minute = parse_iso(r["bucket"])
        start = iso(bucket_start(minute, "5m"))
        masks[start] = masks.get(start, 0) | 1 << minute.minute % 5
    for bar in bars:
        bar["minutes"] = masks[bar["start"]]
    return bars


def refresh_compacted(conn, start: datetime, now: datetime) -> None:
    rows = [{"bucket": r["minute"], "span_minutes": 1, "open": r["nav_krw"], "high": r["nav_krw"], "low": r["nav_krw"],
             "close": r["nav_krw"], "first_at": r["valuation_at"], "last_at": r["valuation_at"], "samples": 1,
             "quality": r["nav_quality"], "usd_krw": r["usd_krw"]} for r in conn.execute(
        """SELECT p.minute, p.nav_krw, p.valuation_at, p.nav_quality, p.usd_krw FROM portfolio_snapshots p
           JOIN (SELECT minute, MAX(revision) AS revision FROM portfolio_snapshots WHERE minute >= ? AND minute < ?
                 GROUP BY minute) latest USING (minute, revision) ORDER BY p.minute""",
        (iso(start), iso(start + timedelta(minutes=5))))
        if r["nav_krw"] is not None and Decimal(r["nav_krw"]) != 0 and r["nav_quality"] in HISTORY_QUALITY]
    if not rows:
        conn.execute("DELETE FROM nav_history WHERE span_minutes = 5 AND bucket = ?", (iso(start),))
        return
    conn.execute(f"""INSERT INTO nav_history (bucket, span_minutes, {', '.join(STORED)})
                     VALUES (?, 5, {', '.join('?' * len(STORED))})
                     ON CONFLICT (bucket, span_minutes) DO UPDATE SET
                     {', '.join(f'{k} = excluded.{k}' for k in STORED)}""",
                 (iso(start), *_stored(five_minute_bars(rows, now)[0])))


def compact_history(conn, now: datetime, backed_up: list, keep: timedelta = HISTORY_RETENTION) -> dict:
    cutoff = iso(bucket_start(now - keep, "5m"))
    with write_tx(conn):
        if eligible_minutes(conn, now, keep) != backed_up:
            raise ValueError("minute rows changed after the verified backup; run the compaction again")
        rows = conn.execute("SELECT * FROM nav_history WHERE span_minutes = 1 AND bucket < ? ORDER BY bucket",
                            (cutoff,)).fetchall()
        if not rows:
            return {"cutoff": cutoff, "minutes": 0, "buckets": 0}
        bars = five_minute_bars(rows, now)
        expected = {bar["start"]: _stored(bar) for bar in bars}
        first = bars[0]["start"]
        existing = {r[0] for r in conn.execute(
            "SELECT bucket FROM nav_history WHERE span_minutes = 5 AND bucket >= ? AND bucket < ?", (first, cutoff))}
        if existing & expected.keys():
            raise ValueError("a 5-minute history row already exists for a bucket with minute rows")
        conn.executemany("INSERT INTO compacted_buckets (bucket) VALUES (?)", [(start,) for start in expected])
        conn.executemany(f"INSERT INTO nav_history (bucket, span_minutes, {', '.join(STORED)}) "
                         f"VALUES (?, 5, {', '.join('?' * len(STORED))})",
                         [(start, *values) for start, values in expected.items()])
        stored = {r["bucket"]: tuple(r[k] for k in STORED) for r in conn.execute(
            "SELECT * FROM nav_history WHERE span_minutes = 5 AND bucket >= ? AND bucket < ?", (first, cutoff))
            if r["bucket"] in expected}
        if stored != expected or sum(v[6] for v in stored.values()) != len(rows):
            raise ValueError("5-minute history rows did not verify against the minute rows")
        deleted = conn.execute("DELETE FROM nav_history WHERE span_minutes = 1 AND bucket < ?", (cutoff,)).rowcount
        if deleted != len(rows):
            raise ValueError("minute row count changed during compaction")
    return {"cutoff": cutoff, "minutes": len(rows), "buckets": len(bars)}


def minutes_in(row, a: datetime, b: datetime) -> int:
    begins = parse_iso(row["bucket"])
    offsets = [o for o in range(row["span_minutes"]) if a <= begins + timedelta(minutes=o) < b]
    if row["minutes"] is None:
        return min(row["samples"], len(offsets))
    return sum(1 for o in offsets if row["minutes"] >> o & 1)
