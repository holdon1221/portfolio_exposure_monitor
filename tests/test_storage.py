import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from portfolio_monitor.config import AccountConfig
from portfolio_monitor.models import (
    AccountFetch,
    CashQuality,
    FetchStatus,
    InstrumentKey,
    NavQuality,
    Position,
    RawResponse,
    iso,
    parse_iso,
)
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import MIGRATIONS_DIR, connect, migrate

T0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
ACC = "11111111-1111-4111-8111-111111111111"
ACC2 = "22222222-2222-4222-8222-222222222222"
HASH_KEY = "k" * 40


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    migrate(c)
    repo.register_account(c, AccountConfig(id=ACC, provider="okx", type="main", label="Main", secret="okx_main"), T0)
    repo.register_account(c, AccountConfig(id=ACC2, provider="toss", type="brokerage", label="T", secret="toss"), T0)
    yield c
    c.close()


def ok_fetch(positions=None, account=ACC, received=T0 + timedelta(seconds=3)):
    return AccountFetch(
        account_id=account,
        status=FetchStatus.OK,
        requested_at=T0,
        received_at=received,
        cash={"USDT": Decimal("100.5")},
        cash_quality=CashQuality.EXACT,
        nav_quality=NavQuality.EXACT,
        positions=positions if positions is not None else [
            Position("pos-1", InstrumentKey("swap", "OKX", "BTC-USDT-SWAP"), Decimal("-3"), "USDT", Decimal("100000")),
        ],
        raw=[RawResponse("/api/v5/account/balance", {"data": [{"totalEq": "1"}]})],
    )


def totals(**over):
    base = {"nav_krw": Decimal("1000"), "nav_quality": "exact", "completeness": "complete"}
    base.update(over)
    return base


def test_migration_is_idempotent(tmp_path):
    c = connect(tmp_path / "m.db")
    latest = len(list(MIGRATIONS_DIR.glob("*.sql")))
    assert migrate(c) == latest
    assert migrate(c) == latest
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_readonly_connection_rejects_writes(tmp_path, conn):
    ro = connect(tmp_path / "t.db", readonly=True)
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("INSERT INTO heartbeats (component, at) VALUES ('x', 'y')")


APPEND_ONLY = [
    "collection_runs", "account_snapshots", "position_snapshots", "price_batches", "etf_versions", "etf_holdings",
    "etf_retrievals", "rebalance_observations", "classifications", "portfolio_snapshots", "snapshot_inputs",
    "exposure_snapshots", "cash_flows", "transfer_legs", "collection_gaps",
    "risk_estimates", "risk_inputs",
]


def test_every_append_only_table_has_both_triggers(conn):
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")}
    for table in APPEND_ONLY:
        assert f"no_update_{table}" in names
        assert f"no_delete_{table}" in names


def test_snapshot_rows_cannot_be_updated_or_deleted(conn):
    repo.record_fetch(conn, ok_fetch(), T0, 0, T0 + timedelta(seconds=4))
    repo.write_portfolio_revision(conn, T0, "timely", T0, T0, T0, totals(), [("run", "a")], {"*": {}}, "v1")
    for sql in [
        "UPDATE collection_runs SET status = 'failed'",
        "DELETE FROM collection_runs",
        "UPDATE account_snapshots SET cash = '{}'",
        "DELETE FROM position_snapshots",
        "UPDATE portfolio_snapshots SET nav_krw = '0'",
        "DELETE FROM portfolio_snapshots",
        "UPDATE exposure_snapshots SET account_key = 'x'",
    ]:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(sql)


def test_input_rows_of_earlier_revisions_stay_append_only(conn):
    repo.write_portfolio_revision(conn, T0, "timely", T0, T0, T0, totals(), [("run", "a")], {"*": {}}, "v1")
    conn.execute("INSERT INTO snapshot_inputs (snapshot_id, input_kind, input_ref) VALUES (1, 'run', 'a')")
    for sql in ("DELETE FROM snapshot_inputs", "UPDATE snapshot_inputs SET input_ref = 'b'"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(sql)


def test_failed_fetch_records_status_only(conn):
    failed = AccountFetch(account_id=ACC, status=FetchStatus.TIMEOUT, requested_at=T0, error_code="timeout")
    run_id = repo.record_fetch(conn, failed, T0, 0, T0 + timedelta(seconds=41))
    run = conn.execute("SELECT * FROM collection_runs WHERE run_id = ?", (run_id,)).fetchone()
    assert run["status"] == "timeout" and run["observed_at"] is None
    assert conn.execute("SELECT COUNT(*) FROM account_snapshots").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM position_snapshots").fetchone()[0] == 0


def test_failed_fetch_with_balances_is_rejected(conn):
    bad = AccountFetch(account_id=ACC, status=FetchStatus.FAILED, requested_at=T0, cash={"KRW": Decimal("0")})
    with pytest.raises(ValueError):
        repo.record_fetch(conn, bad, T0, 0, T0)
    assert conn.execute("SELECT COUNT(*) FROM collection_runs").fetchone()[0] == 0


def test_observed_at_never_uses_request_start(conn):
    run_id = repo.record_fetch(conn, ok_fetch(received=T0 + timedelta(seconds=55)), T0, 0, T0 + timedelta(seconds=56))
    row = conn.execute("SELECT requested_at, observed_at FROM collection_runs WHERE run_id = ?", (run_id,)).fetchone()
    assert row["observed_at"] == "2026-12-01T00:00:55.000000Z"
    assert row["requested_at"] == "2026-12-01T00:00:00.000000Z"


def test_fetch_write_is_atomic(conn):
    dup = [
        Position("same", InstrumentKey("spot", "OKX", "BTC"), Decimal("1")),
        Position("same", InstrumentKey("spot", "OKX", "ETH"), Decimal("2")),
    ]
    with pytest.raises(sqlite3.IntegrityError):
        repo.record_fetch(conn, ok_fetch(dup), T0, 0, T0)
    for table in ("collection_runs", "account_snapshots", "position_snapshots", "raw_responses"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_successful_fetch_round_trip(conn):
    run_id = repo.record_fetch(conn, ok_fetch(), T0, 0, T0 + timedelta(seconds=4))
    snap = conn.execute("SELECT * FROM account_snapshots WHERE run_id = ?", (run_id,)).fetchone()
    assert repo.unpack(conn.execute("SELECT redacted_payload FROM raw_responses").fetchone()[0]) == {
        "data": [{"totalEq": "1"}]
    }
    assert snap["cash"] == '{"USDT":"100.5"}'
    pos = conn.execute("SELECT quantity, price FROM position_snapshots WHERE run_id = ?", (run_id,)).fetchone()
    assert (pos["quantity"], pos["price"]) == ("-3", "100000")


def test_duplicate_attempt_is_rejected(conn):
    repo.record_fetch(conn, ok_fetch(), T0, 0, T0)
    with pytest.raises(sqlite3.IntegrityError):
        repo.record_fetch(conn, ok_fetch(), T0 + timedelta(seconds=20), 0, T0)
    repo.record_fetch(conn, ok_fetch(), T0, 1, T0)


def test_revisions_are_idempotent_and_never_overwrite(conn):
    first = repo.write_portfolio_revision(conn, T0, "timely", T0, T0, T0, totals(), [("run", "a")], {"*": {}}, "v1")
    assert first[1] == 0
    assert repo.write_portfolio_revision(conn, T0, "late", T0, T0, T0, totals(), [("run", "a")], {"*": {}}, "v1") is None
    second = repo.write_portfolio_revision(
        conn, T0, "late", T0, T0, T0, totals(nav_krw=Decimal("1200")), [("run", "a"), ("run", "b")], {"*": {}}, "v1"
    )
    assert second[1] == 1
    rows = conn.execute("SELECT revision, nav_krw FROM portfolio_snapshots ORDER BY revision").fetchall()
    assert [(r["revision"], r["nav_krw"]) for r in rows] == [(0, "1000"), (1, "1200")]


def test_first_revision_must_be_timely(conn):
    with pytest.raises(ValueError):
        repo.write_portfolio_revision(conn, T0, "late", T0, T0, T0, totals(), [("run", "a")], {"*": {}}, "v1")


def test_older_knowledge_cannot_supersede_newer(conn):
    k = T0 + timedelta(seconds=50)
    repo.write_portfolio_revision(conn, T0, "timely", T0, k, k, totals(), [("run", "a")], {"*": {}}, "v1")
    repo.write_portfolio_revision(conn, T0, "late", T0, k + timedelta(seconds=60), k, totals(), [("run", "c")],
                                  {"*": {}}, "v1")
    stale = repo.write_portfolio_revision(conn, T0, "late", T0, k + timedelta(seconds=30), k, totals(),
                                          [("run", "b")], {"*": {}}, "v1")
    assert stale is None
    assert conn.execute("SELECT COUNT(*) FROM portfolio_snapshots").fetchone()[0] == 2


def test_totals_must_be_finite_decimals(conn):
    for bad in (1000, 1000.0, Decimal("NaN"), Decimal("Infinity")):
        with pytest.raises(ValueError):
            repo.write_portfolio_revision(conn, T0, "timely", T0, T0, T0, totals(nav_krw=bad), [], {"*": {}}, "v1")


def test_naive_datetimes_are_rejected(conn):
    naive = datetime(2026, 12, 1, 0, 0)
    with pytest.raises(ValueError):
        repo.write_portfolio_revision(conn, naive, "timely", T0, T0, T0, totals(), [], {"*": {}}, "v1")
    with pytest.raises(ValueError):
        parse_iso("2026-12-01T00:00:00")
    repo.write_portfolio_revision(conn, T0, "timely", T0, T0, T0, totals(), [("run", "a")], {"*": {}}, "v1")
    with pytest.raises(ValueError):
        repo.write_portfolio_revision(conn, T0, "late", T0, naive, T0, totals(), [("run", "a")], {"*": {}}, "v1")


def test_gap_start_cannot_be_null(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO collection_gaps (from_minute, to_minute, reason, recorded_at) VALUES (NULL, 'b', 'r', 'n')")


def test_replace_cannot_bypass_append_only(conn):
    run_id = repo.record_fetch(conn, ok_fetch(), T0, 0, T0)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute(
            """INSERT OR REPLACE INTO collection_runs (run_id, account_id, scheduled_minute, attempt, requested_at,
                 recorded_at, status) VALUES (?, ?, 'x', 0, 'x', 'x', 'failed')""",
            (run_id, ACC),
        )


def test_raw_responses_protected_until_retention(conn):
    repo.record_fetch(conn, ok_fetch(), T0, 0, datetime.now(timezone.utc))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE raw_responses SET endpoint = 'x'")
    with pytest.raises(sqlite3.IntegrityError, match="90 days"):
        conn.execute("DELETE FROM raw_responses")
    old = datetime.now(timezone.utc) - timedelta(days=91)
    repo.record_fetch(conn, ok_fetch(), T0, 1, old)
    conn.execute("DELETE FROM raw_responses WHERE recorded_at < ?", (iso(old + timedelta(days=1)),))
    assert conn.execute("SELECT COUNT(*) FROM raw_responses").fetchone()[0] == 1


def test_snapshot_rows_must_match_successful_run_of_same_account(conn):
    failed = AccountFetch(account_id=ACC, status=FetchStatus.FAILED, requested_at=T0)
    failed_run = repo.record_fetch(conn, failed, T0, 0, T0)
    ok_run = repo.record_fetch(conn, ok_fetch(), T0, 1, T0)
    insert = """INSERT INTO account_snapshots (run_id, account_id, observed_at, recorded_at, cash, cash_quality,
                  liabilities, nav_quality, detail) VALUES (?, ?, 'x', 'x', '{}', 'exact', '{}', 'exact', '{}')"""
    with pytest.raises(sqlite3.IntegrityError, match="successful run"):
        conn.execute(insert, (failed_run, ACC))
    with pytest.raises(sqlite3.IntegrityError, match="successful run"):
        conn.execute(insert, (ok_run, ACC2))
    iid = repo.instrument_id(conn, InstrumentKey("spot", "OKX", "ETH"), T0)
    with pytest.raises(sqlite3.IntegrityError, match="same account"):
        conn.execute(
            """INSERT INTO position_snapshots (run_id, account_id, position_key, instrument_id, quantity, extra)
               VALUES (?, ?, 'p2', ?, '1', '{}')""",
            (ok_run, ACC2, iid),
        )


def test_timely_only_as_first_revision(conn):
    repo.write_portfolio_revision(conn, T0, "timely", T0, T0, T0, totals(), [("run", "a")], {"*": {}}, "v1")
    with pytest.raises(ValueError):
        repo.write_portfolio_revision(conn, T0, "timely", T0, T0, T0, totals(), [("run", "b")], {"*": {}}, "v1")


def test_portfolio_exposure_row_is_unique(conn):
    sid, _ = repo.write_portfolio_revision(
        conn, T0, "timely", T0, T0, T0, totals(), [("run", "a")], {"*": {"sector": {}}, ACC: {}}, "v1"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO exposure_snapshots (snapshot_id, account_key, payload) VALUES (?, '*', x'00')", (sid,))


def test_exposures_require_portfolio_row_and_valid_keys(conn):
    with pytest.raises(ValueError):
        repo.write_portfolio_revision(conn, T0, "timely", T0, T0, T0, totals(), [], {ACC: {}}, "v1")
    with pytest.raises(ValueError):
        repo.write_portfolio_revision(conn, T0, "timely", T0, T0, T0, totals(), [], {"*": {}, "acct": {}}, "v1")


def test_gap_is_derived_from_committed_minutes(conn):
    assert repo.record_gap(conn, T0, "restart", T0) is None
    repo.write_portfolio_revision(conn, T0, "timely", T0, T0, T0, totals(), [("run", "a")], {"*": {}}, "v1")
    conn.execute("INSERT INTO heartbeats (component, at) VALUES ('collector', '2026-12-01T00:09:00.000000Z')")
    gap = repo.record_gap(conn, T0 + timedelta(minutes=10, seconds=5), "restart", T0 + timedelta(minutes=10))
    assert gap == ("2026-12-01T00:01:00.000000Z", "2026-12-01T00:09:00.000000Z")
    assert repo.record_gap(conn, T0 + timedelta(minutes=1), "restart", T0) is None
    again = repo.record_gap(conn, T0 + timedelta(minutes=12), "restart", T0 + timedelta(minutes=12))
    assert again == ("2026-12-01T00:10:00.000000Z", "2026-12-01T00:11:00.000000Z")
    rows = conn.execute("SELECT from_minute, to_minute FROM collection_gaps ORDER BY from_minute").fetchall()
    assert [tuple(r) for r in rows] == [
        ("2026-12-01T00:01:00.000000Z", "2026-12-01T00:09:00.000000Z"),
        ("2026-12-01T00:10:00.000000Z", "2026-12-01T00:11:00.000000Z"),
    ]


def test_account_reference_is_masked_and_hashed(conn):
    acct = AccountConfig(id=ACC, provider="okx", type="main", label="Main", secret="okx_main")
    repo.register_account(conn, acct, T0, ref="1234567890", hash_key=HASH_KEY)
    row = conn.execute("SELECT ref_mask, ref_hash FROM accounts WHERE account_id = ?", (ACC,)).fetchone()
    assert row["ref_mask"] == "******7890"
    assert "1234567890" not in row["ref_hash"] and len(row["ref_hash"]) == 64


def test_account_provider_cannot_change(conn):
    with pytest.raises(ValueError):
        repo.register_account(conn, AccountConfig(id=ACC, provider="toss", type="x", label="x", secret="s"), T0)


def test_instrument_ids_are_stable(conn):
    key = InstrumentKey("stock", "XKRX", "005930")
    assert repo.instrument_id(conn, key, T0) == repo.instrument_id(conn, key, T0)


def test_nav_history_follows_the_latest_revision_and_skips_partial_nav(conn):
    T1 = T0 + timedelta(minutes=1)
    repo.write_portfolio_revision(conn, T0, "timely", T0, T0, T0, totals(), [("run", "a")], {"*": {}}, "v1")
    repo.write_portfolio_revision(conn, T1, "timely", T1, T1, T1, totals(nav_quality="partial"), [("run", "c")],
                                  {"*": {}}, "v1")
    rows = conn.execute("SELECT bucket, close, samples FROM nav_history").fetchall()
    assert conn.execute("SELECT first_at FROM nav_history").fetchone()[0] == "2026-12-01T00:00:00.000000Z"
    assert [(r["bucket"][11:16], r["samples"]) for r in rows] == [("00:00", 1)]
    repo.write_portfolio_revision(conn, T0, "late", T0, T0, T0, totals(nav_krw=Decimal("1200")),
                                  [("run", "a"), ("run", "b")], {"*": {}}, "v1")
    assert conn.execute("SELECT close FROM nav_history").fetchone()["close"] == "1200"
    repo.write_portfolio_revision(conn, T0, "late", T0, T0, T0, totals(nav_quality="partial"),
                                  [("run", "a"), ("run", "d")], {"*": {}}, "v1")
    assert conn.execute("SELECT COUNT(*) FROM nav_history").fetchone()[0] == 0
    T2 = T0 + timedelta(minutes=2)
    repo.write_portfolio_revision(conn, T2, "timely", T2, T2, T2, totals(nav_krw=Decimal("0"), usd_krw=Decimal(1400)),
                                  [("run", "e")], {"*": {}}, "v1")
    assert conn.execute("SELECT COUNT(*) FROM nav_history").fetchone()[0] == 0


def test_nav_history_migration_backfills_latest_complete_minutes(tmp_path):
    c = connect(tmp_path / "b.db")
    for path in sorted(MIGRATIONS_DIR.glob("*.sql"))[:7]:
        with c:
            for statement in path.read_text().split(";\n"):
                if statement.strip():
                    c.execute(statement)
    c.execute("PRAGMA user_version = 7")
    for minute, rev, nav, quality in (("2026-12-01T00:00:00.000000Z", 0, "100", "exact"),
                                      ("2026-12-01T00:00:00.000000Z", 1, "110", "proxy"),
                                      ("2026-12-01T00:01:00.000000Z", 0, "50", "partial"),
                                      ("2026-12-01T00:02:00.000000Z", 0, None, "exact"),
                                      ("2026-12-01T00:03:00.000000Z", 0, "0.00", "exact")):
        c.execute("""INSERT INTO portfolio_snapshots (minute, revision, kind, valuation_at, knowledge_at, computed_at,
                     inputs_sha256, nav_krw, nav_quality, completeness, missing_accounts, stale_sources,
                     calculation_version) VALUES (?, ?, ?, ?, ?, ?, 'x', ?, ?, 'partial', '[]', '[]', 'v')""",
                  (minute, rev, "late" if rev else "timely", minute, minute, minute, nav, quality))
    c.commit()
    migrate(c)
    rows = [tuple(r) for r in c.execute("SELECT bucket, close, quality FROM nav_history")]
    assert rows == [("2026-12-01T00:00:00.000000Z", "110", "proxy")]
    c.close()


def test_duplicate_migration_numbers_stop_the_migration(tmp_path, monkeypatch):
    import shutil
    from portfolio_monitor.storage import db
    copy = tmp_path / "migrations"
    shutil.copytree(MIGRATIONS_DIR, copy)
    (copy / "0008_duplicate.sql").write_text("CREATE TABLE never_created (x INTEGER);\n")
    monkeypatch.setattr(db, "MIGRATIONS_DIR", copy)
    c = connect(tmp_path / "d.db")
    with pytest.raises(RuntimeError):
        migrate(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 0
    c.close()


def test_nav_history_keeps_collected_proxy_nav_and_drops_missing_accounts(conn):
    T1 = T0 + timedelta(minutes=1)
    repo.write_portfolio_revision(conn, T0, "timely", T0, T0, T0, totals(nav_quality="proxy", completeness="partial"),
                                  [("run", "a")], {"*": {}}, "v1")
    repo.write_portfolio_revision(conn, T1, "timely", T1, T1, T1,
                                  totals(nav_quality="partial", completeness="partial", missing_accounts=[ACC]),
                                  [("run", "b")], {"*": {}}, "v1")
    assert [(r["bucket"][11:16], r["quality"]) for r in conn.execute("SELECT * FROM nav_history")] == [("00:00", "proxy")]


def test_nav_history_records_the_valuation_time_as_observation(conn):
    at = T0 + timedelta(seconds=50)
    repo.write_portfolio_revision(conn, T0, "timely", at, at, at, totals(), [("run", "a")], {"*": {}}, "v1")
    row = conn.execute("SELECT bucket, first_at, last_at FROM nav_history").fetchone()
    assert row["bucket"].endswith("00:00:00.000000Z") and row["first_at"] == row["last_at"] == "2026-12-01T00:00:50.000000Z"
