import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from portfolio_monitor.adapters.common import AuthError, ProviderError
from portfolio_monitor.collector import AlreadyRunning, Collector, acquire_lock, due
from portfolio_monitor.config import AccountConfig, Settings
from portfolio_monitor.market.book import QuoteBook
from portfolio_monitor.models import AccountFetch, CashQuality, FetchStatus, NavQuality
from portfolio_monitor.snapshot import compute_snapshot
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate

M = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
A1 = AccountConfig(id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", provider="kiwoom", type="general", label="K", secret="k")
A2 = AccountConfig(id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", provider="toss", type="brokerage", label="T", secret="t")


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def good(account_id, cash, clock, quality=NavQuality.EXACT, source_at=None):
    return AccountFetch(account_id=account_id, status=FetchStatus.OK, requested_at=clock(), received_at=clock(),
                        source_at=source_at, cash={"KRW": D(cash)}, cash_quality=CashQuality.EXACT,
                        nav_quality=quality)


class FakeAdapter:
    def __init__(self, results, clock, gate=None):
        self.results, self.clock, self.gate, self.calls = list(results), clock, gate, 0

    async def fetch(self, requested_at):
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def aclose(self):
        return None


@pytest.fixture
def env(tmp_path):
    conn = connect(tmp_path / "c.db")
    migrate(conn)
    for a in (A1, A2):
        repo.register_account(conn, a, M)
    settings = Settings(data_dir=tmp_path, secrets_file=tmp_path / "s.toml", accounts=(A1, A2))
    return conn, settings, Clock(M + timedelta(seconds=5))


def snap(conn, settings, boundary, knowledge, book=None):
    s = settings.scheduler
    return compute_snapshot(conn, list(settings.accounts), book or QuoteBook(), M, boundary, knowledge,
                            lambda k: None, timedelta(seconds=s.stale_after_seconds),
                            timedelta(seconds=s.drop_after_seconds))


def test_complete_snapshot_and_ratios(env):
    conn, settings, clock = env
    repo.record_fetch(conn, good(A1.id, 1000, clock), M, 0, clock())
    repo.record_fetch(conn, good(A2.id, 3000, clock), M, 0, clock())
    s = snap(conn, settings, M + timedelta(seconds=50), M + timedelta(seconds=50))
    assert s.totals["nav_krw"] == D(4000) and s.totals["completeness"] == "complete"
    assert s.totals["nav_quality"] == "exact" and s.totals["missing_accounts"] == []
    assert s.totals["gross"] == 0 and s.totals["cash"] == D(4000)
    assert len([i for i in s.inputs if i[0] == "run"]) == 2
    assert set(s.exposures) == {"*", A1.id, A2.id}


def test_missing_account_makes_nav_partial_never_zero(env):
    conn, settings, clock = env
    repo.record_fetch(conn, good(A1.id, 1000, clock), M, 0, clock())
    repo.record_fetch(conn, AccountFetch(account_id=A2.id, status=FetchStatus.TIMEOUT, requested_at=clock()), M, 0,
                      clock())
    s = snap(conn, settings, M + timedelta(seconds=50), M + timedelta(seconds=50))
    assert s.totals["completeness"] == "partial" and s.totals["nav_quality"] == "partial"
    assert s.totals["missing_accounts"] == [A2.id] and s.totals["nav_krw"] == D(1000)
    assert s.exposures["*"]["totals"]["gross_pct"] is None
    assert s.accounts[A2.id]["status"] == "missing"


def test_stale_and_indeterminate_states(env):
    conn, settings, clock = env
    old = Clock(M - timedelta(minutes=10))
    repo.record_fetch(conn, good(A1.id, 1000, old), M - timedelta(minutes=10), 0, old())
    repo.record_fetch(conn, good(A2.id, 3000, clock), M, 0, clock())
    s = snap(conn, settings, M + timedelta(seconds=50), M + timedelta(seconds=50))
    assert s.accounts[A1.id]["status"] == "stale" and s.totals["nav_quality"] == "stale"
    assert s.totals["completeness"] == "partial" and f"account:{A1.id}" in s.totals["stale_sources"]
    assert s.exposures["*"]["totals"]["gross_pct"] == 0
    repo.record_fetch(conn, good(A1.id, 1000, clock, NavQuality.INDETERMINATE), M, 1, clock())
    s = snap(conn, settings, M + timedelta(seconds=50), M + timedelta(seconds=50))
    assert s.totals["completeness"] == "partial" and s.totals["missing_accounts"] == [A1.id]
    assert s.totals["nav_krw"] == D(3000) and s.accounts[A1.id]["nav_krw"] == D(1000)
    assert s.exposures["*"]["totals"]["gross_pct"] is None


def test_proxy_nav_is_not_complete_but_keeps_ratios(env):
    conn, settings, clock = env
    repo.record_fetch(conn, good(A1.id, 1000, clock), M, 0, clock())
    repo.record_fetch(conn, good(A2.id, 3000, clock, NavQuality.PROXY), M, 0, clock())
    s = snap(conn, settings, M + timedelta(seconds=50), M + timedelta(seconds=50))
    assert (s.totals["completeness"], s.totals["nav_quality"]) == ("partial", "proxy")
    assert s.exposures["*"]["totals"]["net_pct"] == 0


def test_missing_rows_and_disabled_accounts(env):
    conn, settings, clock = env
    disabled = AccountConfig(id="cccccccc-cccc-4ccc-8ccc-cccccccccccc", provider="okx", type="sub", label="D",
                             secret="d", enabled=False)
    repo.register_account(conn, disabled, M)
    repo.record_fetch(conn, good(A1.id, 1000, clock), M, 0, clock())
    s = compute_snapshot(conn, [A1, A2, disabled], QuoteBook(), M, M + timedelta(seconds=50),
                         M + timedelta(seconds=50), lambda k: None, timedelta(minutes=3), timedelta(days=1))
    assert disabled.id not in s.accounts and disabled.id not in s.exposures
    assert s.exposures[A2.id] == {"status": "missing", "nav": None, "totals": None, "dimensions": {}}


def test_data_after_boundary_or_knowledge_is_excluded(env):
    conn, settings, clock = env
    late = Clock(M + timedelta(seconds=55))
    repo.record_fetch(conn, good(A1.id, 1000, late), M, 0, late())
    s = snap(conn, settings, M + timedelta(seconds=50), M + timedelta(minutes=3))
    assert s.accounts[A1.id]["status"] == "missing"
    stated = good(A2.id, 3000, late, source_at=M + timedelta(seconds=30))
    repo.record_fetch(conn, stated, M, 0, late())
    assert snap(conn, settings, M + timedelta(seconds=50), M + timedelta(seconds=50)).accounts[A2.id]["status"] == \
        "missing"
    assert snap(conn, settings, M + timedelta(seconds=50), late()).accounts[A2.id]["status"] == "fresh"


def make(env, adapters):
    conn, settings, clock = env

    async def no_sleep(_):
        return None

    return Collector(settings, conn, adapters, None, None, QuoteBook(), clock=clock, sleep=no_sleep)


def runs(conn, account_id):
    return [(r["attempt"], r["status"]) for r in conn.execute(
        "SELECT attempt, status FROM collection_runs WHERE account_id = ? ORDER BY attempt", (account_id,))]


def test_retries_before_cutoff(env):
    conn, settings, clock = env
    adapter = FakeAdapter([ProviderError("x"), ProviderError("y"), good(A1.id, 1, clock)], clock)
    c = make(env, {A1.id: adapter})
    fetch = asyncio.run(c.collect_account(A1, M))
    assert fetch.status is FetchStatus.OK
    assert runs(conn, A1.id) == [(0, "failed"), (1, "failed"), (2, "ok")]


def test_auth_failure_alerts_without_retry(env):
    conn, settings, clock = env
    c = make(env, {A1.id: FakeAdapter([AuthError("bad"), good(A1.id, 1, clock)], clock)})
    asyncio.run(c.collect_account(A1, M))
    assert runs(conn, A1.id) == [(0, "auth_failed")]
    alert = conn.execute("SELECT severity, resolved_at FROM alerts WHERE alert_key = ?", (f"auth:{A1.id}",)).fetchone()
    assert alert["severity"] == "critical" and alert["resolved_at"] is None


def test_no_retry_past_cutoff(env):
    conn, settings, _ = env
    clock = Clock(M + timedelta(seconds=49))
    c = Collector(settings, conn, {A1.id: FakeAdapter([ProviderError("x"), good(A1.id, 1, clock)], clock)}, None,
                  None, QuoteBook(), clock=clock)
    asyncio.run(c.collect_account(A1, M))
    assert runs(conn, A1.id) == [(0, "failed")]


def test_inflight_fetch_is_skipped(env):
    conn, settings, clock = env

    async def scenario():
        gate = asyncio.Event()
        c = make(env, {A1.id: FakeAdapter([good(A1.id, 1, clock)], clock, gate),
                       A2.id: FakeAdapter([good(A2.id, 1, clock), good(A2.id, 1, clock)], clock)})
        c.start_minute(M)
        await asyncio.sleep(0)
        c.start_minute(M + timedelta(minutes=1))
        gate.set()
        await asyncio.gather(*c.inflight.values())

    asyncio.run(scenario())
    assert ("skipped_inflight" in {s for _, s in runs(conn, A1.id)})
    assert [s for _, s in runs(conn, A2.id)] == ["ok", "ok"]


def test_due_respects_poll_interval():
    five = AccountConfig(id=A1.id, provider="mirae", type="isa", label="M", secret="m", poll_seconds=300)
    assert due(five, M) and not due(five, M + timedelta(minutes=1)) and due(five, M + timedelta(minutes=5))


def test_tick_writes_timely_then_late_revision(env):
    conn, settings, _ = env
    clock = Clock(M + timedelta(seconds=1))
    later = good(A2.id, 3000, Clock(M + timedelta(seconds=55)), source_at=M + timedelta(seconds=20))
    adapters = {A1.id: FakeAdapter([good(A1.id, 1000, clock)], clock),
                A2.id: FakeAdapter([AccountFetch(account_id=A2.id, status=FetchStatus.TIMEOUT,
                                                 requested_at=clock())], clock)}

    async def scenario():
        c = Collector(settings, conn, adapters, None, None, QuoteBook(), clock=clock)
        state = {}
        await c.tick(state)
        await asyncio.gather(*c.inflight.values())
        clock.now = M + timedelta(seconds=50)
        await c.tick(state)
        clock.now = M + timedelta(seconds=56)
        repo.record_fetch(conn, later, M, repo.next_attempt(conn, A2.id, M), clock())
        clock.now = M + timedelta(seconds=61)
        state["late_at"] = None
        await c.tick(state)
        await asyncio.gather(*c.inflight.values(), return_exceptions=True)

    asyncio.run(scenario())
    rows = conn.execute("SELECT revision, kind, completeness, nav_krw FROM portfolio_snapshots WHERE minute = ? "
                        "ORDER BY revision", ("2026-12-01T00:00:00.000000Z",)).fetchall()
    assert [(r["revision"], r["kind"], r["completeness"], r["nav_krw"]) for r in rows] == [
        (0, "timely", "partial", "1000"), (1, "late", "complete", "4000")]
    assert conn.execute("SELECT COUNT(*) FROM heartbeats").fetchone()[0] == 1


def test_single_instance_lock(tmp_path):
    first = acquire_lock(tmp_path / "collector.lock")
    with pytest.raises(AlreadyRunning):
        acquire_lock(tmp_path / "collector.lock")
    first.close()
    acquire_lock(tmp_path / "collector.lock").close()


def test_retry_not_started_after_cutoff_and_capped(env):
    conn, settings, _ = env
    clock = Clock(M + timedelta(seconds=47))
    seen = []

    async def sleeper(delay):
        clock.now += timedelta(seconds=delay + 5)

    class Recording(FakeAdapter):
        async def fetch(self, requested_at):
            seen.append(clock())
            return await super().fetch(requested_at)

    adapter = Recording([ProviderError("x"), good(A1.id, 1, clock)], clock)
    c = Collector(settings, conn, {A1.id: adapter}, None, None, QuoteBook(), clock=clock, sleep=sleeper)
    c.cutoff = lambda minute: minute + timedelta(seconds=100)
    asyncio.run(c.collect_account(A1, M))
    assert len(seen) == 2 and seen[1] < M + timedelta(seconds=100)
    clock2 = Clock(M + timedelta(seconds=45))

    async def sleeper2(delay):
        clock2.now = M + timedelta(seconds=53)

    c2 = Collector(settings, conn, {A2.id: FakeAdapter([ProviderError("x"), good(A2.id, 1, clock2)], clock2)}, None,
                   None, QuoteBook(), clock=clock2, sleep=sleeper2)
    c2.cutoff = lambda minute: minute + timedelta(seconds=50) if clock2.now > M + timedelta(seconds=46) else \
        minute + timedelta(seconds=60)
    asyncio.run(c2.collect_account(A2, M))
    assert [s for _, s in runs(conn, A2.id)] == ["failed"]


def test_final_late_pass_uses_window_end_and_restart_rehydrates(env):
    conn, settings, _ = env
    early = Clock(M + timedelta(seconds=10))
    repo.record_fetch(conn, good(A1.id, 1000, early), M, 0, early())
    clock = Clock(M + timedelta(seconds=50))
    c = Collector(settings, conn, {}, None, None, QuoteBook(), clock=clock)
    c.accounts = [A1]
    assert c.snapshot(M, "timely", M + timedelta(seconds=50))
    c.snapshotted.add(M)
    stated = good(A1.id, 1500, Clock(M + timedelta(seconds=299)), source_at=M + timedelta(seconds=40))
    repo.record_fetch(conn, stated, M, 1, M + timedelta(seconds=299))
    clock.now = M + timedelta(seconds=305)
    asyncio.run(c.tick({"started": M + timedelta(minutes=5)}))
    rows = conn.execute("SELECT revision, kind, knowledge_at, nav_krw FROM portfolio_snapshots WHERE minute = ? "
                        "ORDER BY revision", ("2026-12-01T00:00:00.000000Z",)).fetchall()
    assert [(r["kind"], r["nav_krw"]) for r in rows] == [("timely", "1000"), ("late", "1500")]
    assert rows[1]["knowledge_at"] == "2026-12-01T00:04:59.000000Z" and M not in c.snapshotted
    c2 = Collector(settings, conn, {}, None, None, QuoteBook(), clock=Clock(M + timedelta(seconds=55)))
    assert c2.committed(M)


def test_invalid_option_delta_is_unvalued(env):
    from portfolio_monitor.exposure.valuation import Market, value_account
    from portfolio_monitor.models import InstrumentKey, Position
    conn, settings, clock = env
    opt = Position("o", InstrumentKey("option", "OKX", "BTC-USD-1-C"), D(1), "BTC", None,
                   extra={"instType": "OPTION", "spec": {}, "deltaBS": "abc"})
    fetch = good(A1.id, 0, clock)
    fetch.positions = [opt]
    result = value_account(fetch, Market({}, {"KRW": D(1), "USD": D(1400)}), lambda k: None, lambda k: None)
    assert result.unvalued == ["o"]


def test_snapshot_log_has_no_amounts(env, caplog):
    import logging
    conn, settings, clock = env
    repo.record_fetch(conn, good(A1.id, 123456789, clock), M, 0, clock())
    c = Collector(settings, conn, {}, None, None, QuoteBook(), clock=Clock(M + timedelta(seconds=50)))
    with caplog.at_level(logging.INFO):
        c.snapshot(M, "timely", M + timedelta(seconds=50))
    assert "123456789" not in caplog.text and "snapshot timely" in caplog.text


def test_window_end_is_exclusive(env):
    conn, settings, _ = env
    early = Clock(M + timedelta(seconds=10))
    repo.record_fetch(conn, good(A1.id, 1000, early), M, 0, early())
    clock = Clock(M + timedelta(seconds=50))
    c = Collector(settings, conn, {}, None, None, QuoteBook(), clock=clock)
    c.accounts = [A1]
    c.snapshot(M, "timely", M + timedelta(seconds=50))
    c.snapshotted.add(M)
    at_end = good(A1.id, 2000, Clock(M + timedelta(minutes=5)), source_at=M + timedelta(seconds=40))
    repo.record_fetch(conn, at_end, M, 1, M + timedelta(minutes=5))
    clock.now = M + timedelta(seconds=305)
    asyncio.run(c.tick({"started": M + timedelta(minutes=5)}))
    assert conn.execute("SELECT COUNT(*) FROM portfolio_snapshots WHERE minute = ?",
                        ("2026-12-01T00:00:00.000000Z",)).fetchone()[0] == 1


def test_restart_rehydrates_minutes_from_last_heartbeat(env):
    conn, settings, _ = env
    early = Clock(M + timedelta(seconds=10))
    repo.record_fetch(conn, good(A1.id, 1000, early), M, 0, early())
    c = Collector(settings, conn, {}, None, None, QuoteBook(), clock=Clock(M + timedelta(seconds=50)))
    c.accounts = [A1]
    c.snapshot(M, "timely", M + timedelta(seconds=50))
    repo.heartbeat(conn, "collector", M + timedelta(seconds=60))
    repo.record_fetch(conn, good(A1.id, 1500, Clock(M + timedelta(seconds=299)), source_at=M + timedelta(seconds=40)),
                      M, 1, M + timedelta(seconds=299))
    clock = Clock(M + timedelta(minutes=6, seconds=1))
    restarted = Collector(settings, conn, {}, None, None, QuoteBook(), clock=clock)
    restarted.accounts = [A1]

    async def one_cycle():
        restarted.stopping = False

        async def stop_after(delay):
            restarted.stopping = True

        restarted.sleep = stop_after
        await restarted.run()

    asyncio.run(one_cycle())
    kinds = [r["kind"] for r in conn.execute("SELECT kind FROM portfolio_snapshots WHERE minute = ? ORDER BY revision",
                                             ("2026-12-01T00:00:00.000000Z",))]
    assert kinds == ["timely", "late"]


def test_gap_recorded_before_first_commit(env):
    conn, settings, _ = env
    clock = Clock(M + timedelta(minutes=3, seconds=55))
    c = Collector(settings, conn, {}, None, None, QuoteBook(), clock=clock)
    c.accounts = [A1]
    asyncio.run(c.tick({"started": M + timedelta(minutes=3), "first": M}))
    gaps = [(r["from_minute"], r["to_minute"]) for r in conn.execute("SELECT * FROM collection_gaps")]
    assert gaps == [("2026-12-01T00:00:00.000000Z", "2026-12-01T00:02:00.000000Z")]


def test_warm_keeps_older_eligible_quotes(env):
    conn, settings, _ = env
    from portfolio_monitor.market.feeds import Batch, Entry
    from portfolio_monitor.models import InstrumentKey
    book = QuoteBook()
    old = M - timedelta(days=2)
    book.record(conn, Batch("price", "okx", old, {"asset:CRYPTO:BTC": Entry(D(1), "USDT", old)}), old)
    fresh = QuoteBook()
    fresh.warm(conn, M - timedelta(days=8))
    fresh.trim(M - timedelta(minutes=15))
    btc = InstrumentKey("asset", "CRYPTO", "BTC")
    assert fresh.market([btc], M, M)[0].prices[btc].price == D(1)


def test_knowledge_used_covers_classification_revocations(env):
    conn, settings, clock = env
    from portfolio_monitor.classification.resolver import load_overrides, sync_overrides
    from portfolio_monitor.classification.taxonomy import load_taxonomy
    tax = load_taxonomy()
    sync_overrides(conn, load_overrides(tax, M - timedelta(days=1)), M - timedelta(days=1), tax.version)
    repo.record_fetch(conn, good(A1.id, 1000, clock), M, 0, clock())
    revoked_at = M + timedelta(seconds=58)
    sync_overrides(conn, {}, revoked_at, tax.version)
    s = snap(conn, settings, M + timedelta(seconds=50), M + timedelta(minutes=2))
    assert s.knowledge_used == revoked_at


def test_recovery_anchors_on_committed_minute_without_heartbeat(env):
    conn, settings, _ = env
    early = Clock(M + timedelta(seconds=10))
    repo.record_fetch(conn, good(A1.id, 1000, early), M, 0, early())
    c = Collector(settings, conn, {}, None, None, QuoteBook(), clock=Clock(M + timedelta(seconds=50)))
    c.accounts = [A1]
    c.snapshot(M, "timely", M + timedelta(seconds=50))
    repo.record_fetch(conn, good(A1.id, 1500, Clock(M + timedelta(seconds=299)), source_at=M + timedelta(seconds=40)),
                      M, 1, M + timedelta(seconds=299))
    restarted = Collector(settings, conn, {}, None, None, QuoteBook(), clock=Clock(M + timedelta(minutes=9)))
    restarted.accounts = [A1]

    async def stop_after(delay):
        restarted.stopping = True

    restarted.sleep = stop_after
    asyncio.run(restarted.run())
    kinds = [r["kind"] for r in conn.execute("SELECT kind FROM portfolio_snapshots WHERE minute = ? ORDER BY revision",
                                             ("2026-12-01T00:00:00.000000Z",))]
    assert kinds == ["timely", "late"]


def test_gap_range_does_not_collide_with_existing_gaps(env):
    conn, settings, _ = env
    repo.record_gap_range(conn, M, M + timedelta(minutes=2), "restart", M)
    repo.record_gap_range(conn, M, M + timedelta(minutes=5), "skipped", M)
    gaps = [(r["from_minute"], r["to_minute"]) for r in conn.execute("SELECT * FROM collection_gaps ORDER BY from_minute")]
    assert gaps == [("2026-12-01T00:00:00.000000Z", "2026-12-01T00:02:00.000000Z"),
                    ("2026-12-01T00:03:00.000000Z", "2026-12-01T00:05:00.000000Z")]


def test_gap_range_before_a_later_disjoint_gap(env):
    conn, settings, _ = env
    repo.record_gap_range(conn, M + timedelta(minutes=5), M + timedelta(minutes=6), "restart", M)
    repo.record_gap_range(conn, M, M + timedelta(minutes=4), "skipped", M)
    gaps = [(r["from_minute"], r["to_minute"]) for r in conn.execute("SELECT * FROM collection_gaps ORDER BY from_minute")]
    assert gaps[0] == ("2026-12-01T00:00:00.000000Z", "2026-12-01T00:04:00.000000Z")


def test_residual_alert_raised_and_resolved(env, monkeypatch):
    import portfolio_monitor.collector as collector_module
    from portfolio_monitor.snapshot import Snapshot

    conn, settings, clock = env
    state = {"status": "fresh", "nav_krw": D(1000), "nav_quality": "exact",
             "residuals": [{"path": "stock:US:FUND", "krw": D(-11)}]}
    snap_obj = Snapshot(M, {"missing_accounts": []}, {}, [], {A1.id: state}, M)
    monkeypatch.setattr(collector_module, "compute_snapshot", lambda *a: snap_obj)
    monkeypatch.setattr(collector_module, "write_snapshot", lambda *a: None)
    c = Collector(settings, conn, {}, None, None, QuoteBook(), clock=clock)
    assert c.snapshot(M, "timely", M + timedelta(seconds=50))
    query = "SELECT resolved_at FROM alerts WHERE alert_key = ?"
    assert conn.execute(query, (f"residual:{A1.id}",)).fetchone()[0] is None
    state["residuals"] = [{"path": "stock:US:FUND", "krw": D(10)}]
    c.snapshot(M, "timely", M + timedelta(seconds=50))
    assert conn.execute(query, (f"residual:{A1.id}",)).fetchone()[0] is not None


def test_regression_missing_account_never_reports_complete_exposure(env):
    conn, settings, clock = env
    repo.record_fetch(conn, good(A1.id, 1000, clock), M, 0, clock())
    repo.record_fetch(conn, AccountFetch(account_id=A2.id, status=FetchStatus.TIMEOUT, requested_at=clock()), M, 0,
                      clock())
    s = snap(conn, settings, M + timedelta(seconds=50), M + timedelta(seconds=50))
    portfolio = s.exposures["*"]
    assert portfolio["futures_complete"] is False and portfolio["exposure_complete"] is False
    assert portfolio["effective_leverage"] is None and s.exposures[A2.id]["status"] == "missing"


def test_regression_account_without_positions_is_complete(env):
    conn, settings, clock = env
    repo.record_fetch(conn, good(A1.id, 1000, clock), M, 0, clock())
    repo.record_fetch(conn, good(A2.id, 0, clock), M, 0, clock())
    s = snap(conn, settings, M + timedelta(seconds=50), M + timedelta(seconds=50))
    portfolio = s.exposures["*"]
    assert portfolio["futures_complete"] is True and portfolio["exposure_complete"] is True
    assert portfolio["futures_gross"] == 0 and portfolio["effective_leverage"] == 0


def test_only_changed_quotes_add_revisions_and_inputs_stay_exact(tmp_path):
    from portfolio_monitor.market.feeds import Batch, Entry, Session
    from portfolio_monitor.models import InstrumentKey, Position
    from portfolio_monitor.snapshot import write_snapshot

    conn = connect(tmp_path / "q.db")
    migrate(conn)
    repo.register_account(conn, A1, M)
    held = InstrumentKey("stock", "XKRX", "005930")
    fetch = AccountFetch(account_id=A1.id, status=FetchStatus.OK, requested_at=M, received_at=M, cash={"KRW": D(0)},
                         positions=[Position("p", held, D(10), "KRW", D(100))])
    repo.record_fetch(conn, fetch, M, 0, M + timedelta(seconds=1))
    book, boundary = QuoteBook(), M + timedelta(seconds=50)
    book.record_calendar(conn, "KR", [Session(M - timedelta(hours=6), M + timedelta(seconds=30))], M)

    def quote(price, received, currency="KRW", kind="price", key="stock:XKRX:005930"):
        received = M + timedelta(seconds=received)
        entry = Entry(D(price), currency, M - timedelta(minutes=30))
        return book.record(conn, Batch(kind, "toss", received, {key: entry}), received)

    def revision(knowledge):
        now = M + timedelta(seconds=knowledge)
        snap = compute_snapshot(conn, [A1], book, M, boundary, now, lambda k: None, timedelta(minutes=3),
                                timedelta(days=1))
        written = write_snapshot(conn, snap, "timely" if knowledge == 50 else "late", boundary, now)
        return written and written[1]

    first = quote("100", 10), quote("1400", 11, kind="fx", key="USD")
    assert revision(50) == 0
    quote("1400", 52, kind="fx", key="USD")
    assert revision(55) is None
    closing = quote("100", 60)
    assert revision(61) == 1
    quote("100", 70)
    assert revision(71) is None
    corrected = quote("101", 80)
    assert revision(81) == 2
    rate = quote("1401", 90, kind="fx", key="USD")
    assert revision(91) == 3
    rows = conn.execute("SELECT snapshot_id, inputs, nav_krw FROM portfolio_snapshots ORDER BY revision").fetchall()
    stored = [{tuple(i) for i in repo.unpack(r["inputs"])} for r in rows]
    prices = [{i for i in s if i[0] in ("price", "fx")} for s in stored]
    assert prices[0] == {("price", f"{first[0]}#stock:XKRX:005930"), ("fx", f"{first[1]}#USD")}
    assert ("price", f"{closing}#stock:XKRX:005930") in prices[1]
    assert ("price", f"{corrected}#stock:XKRX:005930") in prices[2] and ("fx", f"{rate}#USD") in prices[3]
    assert {k for k, _ in stored[0]} >= {"calculation", "currencies", "run", "calendar", "price", "fx"}
    assert conn.execute("SELECT COUNT(*) FROM snapshot_inputs").fetchone()[0] == 0
    conn.close()
