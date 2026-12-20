from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from portfolio_monitor.ohlc import compact_history
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.backup import compact_with_backup, create_key, load_key
from portfolio_monitor.storage.db import connect, migrate

NOW = datetime(2026, 12, 20, 0, 7, 30, tzinfo=timezone.utc)
CUT = datetime(2026, 9, 21, 0, 5, tzinfo=timezone.utc)


def write(conn, minute, nav, rate="1400", quality="exact"):
    totals = {"nav_krw": D(nav), "usd_krw": None if rate is None else D(rate), "nav_quality": quality,
              "completeness": "complete"}
    return repo.write_portfolio_revision(conn, minute, "timely", minute, minute, minute, totals,
                                         [("run", minute.isoformat())], {"*": {}}, "v1")


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "m.db")
    migrate(c)
    yield c
    c.close()


def rows(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM nav_history ORDER BY bucket, span_minutes")]


def test_nothing_older_than_ninety_days_deletes_nothing(conn):
    write(conn, CUT, 100)
    before = rows(conn)
    assert compact_history(conn, NOW)["minutes"] == 0 and rows(conn) == before


def test_old_minutes_become_verified_five_minute_rows_and_recent_ones_stay(conn):
    navs = {0: 100, 1: 130, 2: 80, 4: 110, 5: 90, 9: 95}
    for m, nav in navs.items():
        write(conn, CUT - timedelta(minutes=10) + timedelta(minutes=m), nav, rate=None if m == 4 else "1000",
              quality="proxy" if m == 2 else "exact")
    write(conn, CUT, 120)
    write(conn, CUT + timedelta(minutes=1), 121)
    result = compact_history(conn, NOW)
    assert result == {"cutoff": "2026-09-21T00:05:00.000000Z", "minutes": 6, "buckets": 2}
    old = [r for r in rows(conn) if r["span_minutes"] == 5]
    assert [(r["open"], r["high"], r["low"], r["close"], r["samples"], r["quality"]) for r in old] == [
        ("100", "130", "80", "110", 4, "proxy"), ("90", "95", "90", "95", 2, "exact")]
    assert old[0]["first_at"].startswith("2026-09-20T23:55") and old[0]["last_at"].startswith("2026-09-20T23:59")
    assert (D(old[0]["usd_open"]), D(old[0]["usd_high"]), D(old[0]["usd_low"]), D(old[0]["usd_close"]),
            old[0]["usd_samples"]) == (D("0.1"), D("0.13"), D("0.08"), D("0.08"), 3)
    assert [r["bucket"][11:16] for r in rows(conn) if r["span_minutes"] == 1] == ["00:05", "00:06"]
    again = rows(conn)
    assert compact_history(conn, NOW)["minutes"] == 0 and rows(conn) == again
    write(conn, CUT - timedelta(minutes=7), 1)
    assert rows(conn) == again


def test_partial_five_minute_bucket_at_the_cutoff_is_not_compacted(conn):
    write(conn, CUT - timedelta(minutes=1), 100)
    write(conn, CUT + timedelta(minutes=2), 101)
    assert compact_history(conn, NOW + timedelta(minutes=2))["minutes"] == 1
    assert [r["span_minutes"] for r in rows(conn)] == [5, 1]


def test_failed_verification_rolls_back_everything(conn, monkeypatch):
    write(conn, CUT - timedelta(minutes=10), 100)
    before = rows(conn)
    monkeypatch.setattr("portfolio_monitor.ohlc._stored", lambda bar: ("x",) * 6 + (99, "exact", None, None,
                                                                                    None, None, 0))
    with pytest.raises(ValueError):
        compact_history(conn, NOW)
    assert rows(conn) == before


def test_compaction_command_backs_up_and_test_restores_first(tmp_path):
    db = tmp_path / "monitor.db"
    c = connect(db)
    migrate(c)
    write(c, CUT - timedelta(minutes=10), 100)
    c.close()
    key_path = tmp_path / "backup.key"
    create_key(key_path)
    result = compact_with_backup(db, tmp_path / "backups", load_key(key_path), NOW)
    assert result["minutes"] == 1 and (tmp_path / "backups" / result["backup"]).exists()
    assert list((tmp_path / "backups").iterdir()) == [tmp_path / "backups" / result["backup"]]
