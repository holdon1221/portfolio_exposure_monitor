import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from portfolio_monitor.ohlc import build_bars, compact_history, eligible_minutes
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.backup import compact_with_backup, create_backup, create_key, load_key
from portfolio_monitor.storage.db import MIGRATIONS_DIR, connect, migrate, write_tx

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
    assert compact_history(conn, NOW, eligible_minutes(conn, NOW))["minutes"] == 0 and rows(conn) == before


def test_old_minutes_become_verified_five_minute_rows_and_recent_ones_stay(conn):
    navs = {0: 100, 1: 130, 2: 80, 4: 110, 5: 90, 9: 95}
    for m, nav in navs.items():
        write(conn, CUT - timedelta(minutes=10) + timedelta(minutes=m), nav, rate=None if m == 4 else "1000",
              quality="proxy" if m == 2 else "exact")
    write(conn, CUT, 120)
    write(conn, CUT + timedelta(minutes=1), 121)
    result = compact_history(conn, NOW, eligible_minutes(conn, NOW))
    assert result == {"cutoff": "2026-09-21T00:05:00.000000Z", "minutes": 6, "buckets": 2}
    old = [r for r in rows(conn) if r["span_minutes"] == 5]
    assert [(r["open"], r["high"], r["low"], r["close"], r["samples"], r["quality"]) for r in old] == [
        ("100", "130", "80", "110", 4, "proxy"), ("90", "95", "90", "95", 2, "exact")]
    assert old[0]["first_at"].startswith("2026-09-20T23:55") and old[0]["last_at"].startswith("2026-09-20T23:59")
    assert (D(old[0]["usd_open"]), D(old[0]["usd_high"]), D(old[0]["usd_low"]), D(old[0]["usd_close"]),
            old[0]["usd_samples"]) == (D("0.1"), D("0.13"), D("0.08"), D("0.08"), 3)
    assert [r["bucket"][11:16] for r in rows(conn) if r["span_minutes"] == 1] == ["00:05", "00:06"]
    again = rows(conn)
    assert compact_history(conn, NOW, eligible_minutes(conn, NOW))["minutes"] == 0 and rows(conn) == again
    write(conn, CUT - timedelta(minutes=7), 1)
    rebuilt = [r for r in rows(conn) if r["span_minutes"] == 5][0]
    assert (rebuilt["low"], rebuilt["samples"], rebuilt["minutes"]) == ("1", 5, 0b11111)
    assert [r for r in rows(conn) if r["span_minutes"] == 1] == [r for r in again if r["span_minutes"] == 1]


def test_partial_five_minute_bucket_at_the_cutoff_is_not_compacted(conn):
    write(conn, CUT - timedelta(minutes=1), 100)
    write(conn, CUT + timedelta(minutes=2), 101)
    later = NOW + timedelta(minutes=2)
    assert compact_history(conn, later, eligible_minutes(conn, later))["minutes"] == 1
    assert [r["span_minutes"] for r in rows(conn)] == [5, 1]


def test_failed_verification_rolls_back_everything(conn, monkeypatch):
    write(conn, CUT - timedelta(minutes=10), 100)
    before = rows(conn)
    monkeypatch.setattr("portfolio_monitor.ohlc._stored", lambda bar: ("x",) * 6 + (99, "exact", None, None,
                                                                                    None, None, 0, None, None, None, 1))
    with pytest.raises(ValueError):
        compact_history(conn, NOW, eligible_minutes(conn, NOW))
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


def test_compaction_keeps_usd_observation_times_and_quality(conn):
    base = CUT - timedelta(minutes=10)
    write(conn, base, 100, rate=None, quality="stale")
    write(conn, base + timedelta(minutes=1), 140, rate="1400")
    before = build_bars(conn.execute("SELECT * FROM nav_history").fetchall(), "1h", NOW)[0][0]
    compact_history(conn, NOW, eligible_minutes(conn, NOW))
    after = build_bars(conn.execute("SELECT * FROM nav_history").fetchall(), "1h", NOW)[0][0]
    assert after == before and after["usd"]["quality"] == "exact" and after["usd"]["first_at"] == after["usd"]["last_at"]


def test_minutes_written_after_the_backup_abort_the_compaction(conn):
    write(conn, CUT - timedelta(minutes=10), 100)
    backed_up = eligible_minutes(conn, NOW)
    write(conn, CUT - timedelta(minutes=4), 101)
    before = rows(conn)
    with pytest.raises(ValueError):
        compact_history(conn, NOW, backed_up)
    assert rows(conn) == before


def test_upgrade_from_version_eight_keeps_rows_and_allows_compaction(tmp_path):
    c = connect(tmp_path / "v8.db")
    for path in sorted(MIGRATIONS_DIR.glob("*.sql"))[:9]:
        with write_tx(c):
            for statement in path.read_text().split(";\n"):
                if statement.strip():
                    c.execute(statement)
        c.execute(f"PRAGMA user_version = {int(path.name[:4])}")
    c.execute("""INSERT INTO nav_history (bucket, span_minutes, open, high, low, close, first_at, last_at, samples,
                 quality, usd_krw) VALUES ('2026-09-20T23:55:00.000000Z', 1, '100', '100', '100', '100',
                 '2026-09-20T23:55:00.000000Z', '2026-09-20T23:55:00.000000Z', 1, 'exact', '1000')""")
    c.commit()
    migrate(c)
    assert c.execute("SELECT COUNT(*) FROM nav_history").fetchone()[0] == 1
    write(c, CUT - timedelta(minutes=9), 110)
    assert compact_history(c, NOW, eligible_minutes(c, NOW))["minutes"] == 2
    c.close()


def test_upgrade_from_version_ten_clears_empty_markers_and_preserves_observations(tmp_path):
    c = connect(tmp_path / "v10.db")
    for path in sorted(MIGRATIONS_DIR.glob("*.sql"))[:10]:
        c.executescript(path.read_text())
    c.execute("PRAGMA user_version = 10")
    insert = """INSERT INTO nav_history (bucket, span_minutes, open, high, low, close, first_at, last_at, samples,
                quality, usd_krw) VALUES (?1, 1, ?2, ?2, ?2, ?2, ?1, ?1, 1, 'exact', '1400')"""
    c.execute(insert, ("2026-09-20T23:55:00.000000Z", "100"))
    compact_history(c, NOW, eligible_minutes(c, NOW))
    c.execute(insert, ("2026-09-21T00:05:00.000000Z", "110"))
    marker = "2026-09-20T23:40:00.000000Z"
    c.execute("""INSERT INTO nav_history (bucket, span_minutes, samples, high, last_at, usd_open, usd_quality)
                 VALUES (?, 5, 0, '100', ?, '0.1', 'exact')""", (marker, marker))
    observed = [row for row in rows(c) if row["samples"] > 0]
    assert migrate(c) == len(list(MIGRATIONS_DIR.glob("*.sql")))
    assert [row for row in rows(c) if row["samples"] > 0] == observed
    empty = dict(c.execute("SELECT * FROM nav_history WHERE bucket = ?", (marker,)).fetchone())
    assert {key: value for key, value in empty.items() if value is not None} == {
        "bucket": marker, "span_minutes": 5, "samples": 0, "usd_samples": 0,
    }
    for key, value in observed[0].items():
        if key in empty and empty[key] is None:
            example = value if value is not None else "exact" if key.endswith("quality") else "1"
            with pytest.raises(sqlite3.IntegrityError):
                c.execute(f"UPDATE nav_history SET {key} = ? WHERE bucket = ?", (example, marker))
    c.close()


def test_a_retry_never_overwrites_the_verified_backup(tmp_path):
    from portfolio_monitor.storage.backup import BackupError
    db = tmp_path / "monitor.db"
    c = connect(db)
    migrate(c)
    write(c, CUT - timedelta(minutes=10), 100)
    c.close()
    key_path = tmp_path / "backup.key"
    create_key(key_path)
    first = compact_with_backup(db, tmp_path / "backups", load_key(key_path), NOW)
    saved = (tmp_path / "backups" / first["backup"]).read_bytes()
    again = compact_with_backup(db, tmp_path / "backups", load_key(key_path), NOW)
    assert again["minutes"] == 0 and "backup" not in again
    with pytest.raises(BackupError):
        create_backup(db, tmp_path / "backups", load_key(key_path), NOW)
    assert list((tmp_path / "backups").iterdir()) == [tmp_path / "backups" / first["backup"]]
    assert (tmp_path / "backups" / first["backup"]).read_bytes() == saved


def test_ohlc_uses_compacted_rows_only_inside_the_range_and_counts_what_it_leaves_out(tmp_path):
    from fastapi.testclient import TestClient

    from portfolio_monitor.api import create_app
    from portfolio_monitor.auth import hash_password
    db = tmp_path / "m.db"
    c = connect(db)
    migrate(c)
    start = CUT - timedelta(minutes=10)
    for i, nav in enumerate((100, 110, 90)):
        write(c, start + timedelta(minutes=i), nav)
    compact_history(c, NOW, eligible_minutes(c, NOW))
    c.close()
    client = TestClient(create_app(db, hash_password("pw-for-test"), "k" * 48), base_url="https://testserver",
                        client=("127.0.0.1", 50000))
    assert client.post("/v1/login", json={"password": "pw-for-test"}).status_code == 200

    def get(a, b, interval):
        return client.get("/v1/portfolio/ohlc", params={"from": (start + timedelta(minutes=a)).isoformat(),
                                                         "to": (start + timedelta(minutes=b)).isoformat(),
                                                         "interval": interval}).json()

    whole = get(0, 5, "5m")
    assert [b["samples"] for b in whole["bars"]] == [3] and whole["excluded_minutes"] == 0
    edge = get(1, 2, "5m")
    assert edge["bars"] == [] and edge["excluded_minutes"] == 1 and edge["compacted_minutes_omitted"] == 1
    minute = get(0, 5, "1m")
    assert minute["bars"] == [] and minute["excluded_minutes"] == 3 and minute["compacted_minutes_omitted"] == 3
    c = connect(db)
    write(c, start + timedelta(minutes=3), 95, quality="partial")
    c.close()
    partial = get(3, 4, "5m")
    assert partial["excluded_minutes"] == 1 and partial["compacted_minutes_omitted"] == 0


def test_compaction_never_writes_without_a_matching_verified_backup(conn, tmp_path):
    write(conn, CUT - timedelta(minutes=10), 100)
    with pytest.raises(ValueError):
        compact_history(conn, NOW, [])
    assert [r["span_minutes"] for r in rows(conn)] == [1]
    empty = tmp_path / "empty.db"
    c = connect(empty)
    migrate(c)
    c.close()
    key_path = tmp_path / "backup.key"
    create_key(key_path)
    assert compact_with_backup(empty, tmp_path / "backups", load_key(key_path), NOW) == {"minutes": 0, "buckets": 0}
    assert not (tmp_path / "backups").exists()


def test_any_changed_column_after_the_backup_aborts_the_compaction(conn):
    write(conn, CUT - timedelta(minutes=10), 100)
    backed_up = eligible_minutes(conn, NOW)
    conn.execute("UPDATE nav_history SET usd_first_at = first_at")
    with pytest.raises(ValueError):
        compact_history(conn, NOW, backed_up)
    assert [r["span_minutes"] for r in rows(conn)] == [1]


def test_upgraded_five_minute_rows_keep_usd_metadata_and_merge(tmp_path):
    c = connect(tmp_path / "v9.db")
    for path in sorted(MIGRATIONS_DIR.glob("*.sql"))[:9]:
        with write_tx(c):
            for statement in path.read_text().split(";\n"):
                if statement.strip():
                    c.execute(statement)
        c.execute(f"PRAGMA user_version = {int(path.name[:4])}")
    for bucket in ("2026-09-20T23:00:00.000000Z", "2026-09-20T23:05:00.000000Z"):
        c.execute("""INSERT INTO nav_history (bucket, span_minutes, open, high, low, close, first_at, last_at, samples,
                     quality, usd_open, usd_high, usd_low, usd_close, usd_samples)
                     VALUES (?, 5, '100', '120', '90', '110', ?, ?, 5, 'proxy', '0.1', '0.12', '0.09', '0.11', 5)""",
                  (bucket, bucket, bucket))
    c.commit()
    migrate(c)
    stored = c.execute("SELECT * FROM nav_history ORDER BY bucket").fetchall()
    bars, _ = build_bars(stored, "1h", NOW)
    assert bars[0]["usd"]["samples"] == 10 and bars[0]["usd"]["quality"] == "proxy"
    assert bars[0]["usd"]["first_at"] == "2026-09-20T23:00:00.000000Z"
    c.close()


def test_late_revisions_rebuild_the_compacted_row_from_snapshots(tmp_path):
    from fastapi.testclient import TestClient

    from portfolio_monitor.api import create_app
    from portfolio_monitor.auth import hash_password
    db = tmp_path / "m.db"
    c = connect(db)
    migrate(c)
    start = CUT - timedelta(minutes=10)
    write(c, start, 100)
    write(c, start + timedelta(minutes=2), 105)
    compact_history(c, NOW, eligible_minutes(c, NOW))
    assert c.execute("SELECT minutes FROM nav_history").fetchone()[0] == 0b101
    totals = {"nav_krw": D(1), "usd_krw": None, "nav_quality": "partial", "completeness": "partial"}
    repo.write_portfolio_revision(c, start, "late", start, start + timedelta(hours=1), start + timedelta(hours=1),
                                  totals, [("run", "late")], {"*": {}}, "v1")
    c.close()
    client = TestClient(create_app(db, hash_password("pw-for-test"), "k" * 48), base_url="https://testserver",
                        client=("127.0.0.1", 50000))
    assert client.post("/v1/login", json={"password": "pw-for-test"}).status_code == 200

    def get(a, b, interval):
        return client.get("/v1/portfolio/ohlc", params={"from": (start + timedelta(minutes=a)).isoformat(),
                                                         "to": (start + timedelta(minutes=b)).isoformat(),
                                                         "interval": interval}).json()

    five = get(0, 5, "5m")
    assert [b["samples"] for b in five["bars"]] == [1] and five["excluded_minutes"] == 1
    assert five["compacted_minutes_omitted"] == 0
    minute = get(0, 5, "1m")
    assert minute["excluded_minutes"] == 2 and minute["compacted_minutes_omitted"] == 1
    edge = get(1, 3, "5m")
    assert edge["excluded_minutes"] == 1 and edge["compacted_minutes_omitted"] == 1
    c = connect(db)
    totals = {"nav_krw": D(100), "usd_krw": None, "nav_quality": "exact", "completeness": "complete"}
    repo.write_portfolio_revision(c, start, "restatement", start, start + timedelta(hours=2),
                                  start + timedelta(hours=2), totals, [("run", "restated")], {"*": {}}, "v1")
    assert tuple(c.execute("SELECT minutes, samples FROM nav_history").fetchone()) == (0b101, 2)
    c.close()
    restated = get(0, 5, "5m")
    assert [b["samples"] for b in restated["bars"]] == [2] and restated["excluded_minutes"] == 0
    c = connect(db)
    for minute, hours in ((start, 3), (start + timedelta(minutes=2), 4)):
        later = minute + timedelta(hours=hours)
        repo.write_portfolio_revision(c, minute, "late", minute, later, later,
                                      {"nav_krw": D(1), "usd_krw": None, "nav_quality": "partial",
                                       "completeness": "partial"}, [("run", str(hours))], {"*": {}}, "v1")
    c.close()
    empty = get(0, 5, "5m")
    assert empty["bars"] == [] and empty["earliest"] is None and empty["excluded_minutes"] == 2


def test_a_compacted_bucket_stays_compacted_without_usable_minutes(conn):
    start = CUT - timedelta(minutes=10)
    write(conn, start, 100)
    compact_history(conn, NOW, eligible_minutes(conn, NOW))

    def revise(nav, quality, kind, hours):
        totals = {"nav_krw": D(nav), "usd_krw": None, "nav_quality": quality,
                  "completeness": "partial" if quality == "partial" else "complete"}
        later = start + timedelta(hours=hours)
        repo.write_portfolio_revision(conn, start, kind, start, later, later, totals, [("run", str(hours))], {"*": {}},
                                      "v1")

    revise(1, "partial", "late", 1)
    assert [(r["span_minutes"], r["samples"], r["open"], r["minutes"]) for r in rows(conn)] == [(5, 0, None, None)]
    revise(100, "exact", "restatement", 2)
    assert [(r["span_minutes"], r["samples"], r["minutes"]) for r in rows(conn)] == [(5, 1, 1)]


def test_rebuild_uses_the_exact_decimal_usability_rule(conn):
    start = CUT - timedelta(minutes=10)
    write(conn, start, "1E-400")
    write(conn, start + timedelta(minutes=1), 100)
    compact_history(conn, NOW, eligible_minutes(conn, NOW))
    write(conn, start + timedelta(minutes=2), 90)
    row = [r for r in rows(conn) if r["span_minutes"] == 5][0]
    assert (row["samples"], row["minutes"], D(row["low"])) == (3, 0b111, D("1E-400"))
