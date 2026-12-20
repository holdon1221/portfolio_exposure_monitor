from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from portfolio_monitor.ohlc import bucket_end, bucket_start, build_bars

UTC = timezone.utc


def t(*args):
    return datetime(*args, tzinfo=UTC)


def row(bucket, o, h, low, c, n=1, span=1, quality="exact"):
    return {"bucket": bucket.strftime("%Y-%m-%dT%H:%M:%S.000000Z"), "span_minutes": span, "open": str(o),
            "high": str(h), "low": str(low), "close": str(c), "first_at": bucket.isoformat(),
            "last_at": (bucket + timedelta(minutes=span - 1)).isoformat(), "samples": n, "quality": quality}


def test_bucket_boundaries_are_utc_calendar_aligned():
    x = t(2026, 12, 2, 5, 7, 30)
    assert bucket_start(x, "5m") == t(2026, 12, 2, 5, 5) and bucket_start(x, "15m") == t(2026, 12, 2, 5, 0)
    assert bucket_start(x, "4h") == t(2026, 12, 2, 4) and bucket_start(t(2026, 12, 2, 3, 59), "4h") == t(2026, 12, 2)
    assert bucket_start(x, "1d") == t(2026, 12, 2) and bucket_start(x, "1w") == t(2026, 11, 30)
    assert bucket_start(t(2026, 11, 30), "1w") == t(2026, 11, 30) and bucket_start(t(2026, 11, 29, 23, 59), "1w") == t(2026, 11, 23)
    assert bucket_end(bucket_start(x, "1M"), "1M") == t(2027, 1, 1) and bucket_end(t(2026, 1, 1), "1M") == t(2026, 2, 1)
    assert bucket_start(x, "1y") == t(2026, 1, 1) and bucket_end(t(2026, 1, 1), "1y") == t(2027, 1, 1)
    assert bucket_start(datetime(2026, 12, 2, 9, 30, tzinfo=timezone(timedelta(hours=9))), "1d") == t(2026, 12, 2)


def test_bars_aggregate_without_filling_gaps_and_mark_the_open_bar():
    rows = [row(t(2026, 12, 2, 0, 0), 100, 100, 100, 100), row(t(2026, 12, 2, 0, 3), 90, 90, 90, 90, quality="proxy"),
            row(t(2026, 12, 2, 0, 4), 120, 120, 120, 120), row(t(2026, 12, 2, 0, 20), 110, 110, 110, 110)]
    bars, omitted = build_bars(rows, "5m", t(2026, 12, 2, 0, 21))
    assert omitted == 0 and [b["start"][11:16] for b in bars] == ["00:00", "00:20"]
    first, last = bars
    assert (first["open"], first["high"], first["low"], first["close"]) == (D(100), D(120), D(90), D(120))
    assert first["samples"] == 3 and first["quality"] == "proxy" and first["closed"] and not last["closed"]
    assert first["end"][11:16] == "00:05"


def test_compacted_rows_feed_coarser_bars_but_not_one_minute_bars():
    rows = [row(t(2026, 9, 1, 0, 0), 100, 130, 80, 110, n=5, span=5), row(t(2026, 9, 1, 0, 5), 110, 115, 95, 100, n=4, span=5)]
    bars, omitted = build_bars(rows, "1m", t(2026, 12, 1))
    assert bars == [] and omitted == 2
    bars, omitted = build_bars(rows, "15m", t(2026, 12, 1))
    assert omitted == 0 and bars[0]["samples"] == 9 and (bars[0]["high"], bars[0]["low"], bars[0]["close"]) == (D(130), D(80), D(100))
    bars, _ = build_bars(rows, "1M", t(2026, 9, 15))
    assert bars[0]["start"][:10] == "2026-09-01" and not bars[0]["closed"]
