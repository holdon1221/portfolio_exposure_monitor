from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from portfolio_monitor.ohlc import bucket_end, bucket_start, build_bars

UTC = timezone.utc


def t(*args):
    return datetime(*args, tzinfo=UTC)


def row(bucket, o, h, low, c, n=1, span=1, quality="exact", rate=None, usd=None):
    return {"usd_krw": rate, "usd_open": usd and str(usd[0]), "usd_high": usd and str(usd[1]),
            "usd_low": usd and str(usd[2]), "usd_close": usd and str(usd[3]), "usd_samples": usd[4] if usd else 0,
            "usd_first_at": usd and bucket.isoformat(), "usd_last_at": usd and bucket.isoformat(),
            "usd_quality": usd and quality,"bucket": bucket.strftime("%Y-%m-%dT%H:%M:%S.000000Z"), "span_minutes": span, "open": str(o),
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


def test_usd_bars_use_each_minute_rate_and_skip_minutes_without_one():
    rows = [row(t(2026, 12, 2, 0, 0), 1400, 1400, 1400, 1400, rate="1400"),
            row(t(2026, 12, 2, 0, 1), 1500, 1500, 1500, 1500, rate="1500"),
            row(t(2026, 12, 2, 0, 2), 700, 700, 700, 700),
            row(t(2026, 12, 2, 0, 3), 2800, 2800, 2800, 2800, rate="1400"),
            row(t(2026, 12, 2, 0, 5), 10, 20, 5, 15, n=5, span=5, usd=(D("0.5"), D(3), D("0.25"), D(1), 4))]
    bars, _ = build_bars(rows, "1h", t(2026, 12, 3))
    usd = bars[0]["usd"]
    assert (usd["open"], usd["high"], usd["low"], usd["close"], usd["samples"]) == (D(1), D(3), D("0.25"), D(1), 7)
    only = build_bars([rows[0], row(t(2026, 12, 2, 0, 1), 9, 9, 9, 9, quality="stale")], "5m", t(2026, 12, 3))[0][0]
    assert only["usd"]["samples"] == 1 and only["usd"]["quality"] == "exact"
    assert only["usd"]["last_at"] == only["usd"]["first_at"] and only["quality"] == "stale"
    assert bars[0]["low"] == D(5) and bars[0]["samples"] == 9
    assert build_bars(rows[2:3], "1m", t(2026, 12, 3))[0][0]["usd"] is None
