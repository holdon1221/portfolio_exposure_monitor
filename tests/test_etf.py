from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from portfolio_monitor.classification.taxonomy import load_taxonomy
from portfolio_monitor.config import AccountConfig
from portfolio_monitor.etf.versions import Composer, Holding, Parsed, component_keys, effective_time, load_registry, \
    store_version, sync_registry, validate, version_at
from portfolio_monitor.exposure.lookthrough import Classification, expand
from portfolio_monitor.exposure.valuation import Market, Quote
from portfolio_monitor.market.book import QuoteBook
from portfolio_monitor.market.feeds import Batch, Entry, Session
from portfolio_monitor.models import AccountFetch, CashQuality, FetchStatus, InstrumentKey as K, NavQuality, Position
from portfolio_monitor.snapshot import compute_snapshot
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate

T0 = datetime(2026, 12, 1, 22, 0, tzinfo=timezone.utc)
OPEN = datetime(2026, 12, 2, 14, 30, tzinfo=timezone.utc)
FUND, A, B, INNER = K("stock", "US", "FUND"), K("stock", "US", "AAA"), K("stock", "US", "BBB"), K("stock", "US", "INN")
EQ = Classification("Equity", entity="x")


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "e.db")
    migrate(c)
    return c


def full(as_of=date(2026, 12, 1), a="0.6", b="0.4", **kw):
    return Parsed(as_of, "issuer_full", [Holding("AAA", "security", A, weight=D(a), price=D(50), currency="USD"),
                                         Holding("BBB", "security", B, weight=D(b), price=D(20), currency="USD")],
                  nav_per_share=D(100), currency="USD", **kw)


def store(conn, parsed, at, sessions=()):
    return store_version(conn, FUND, parsed, None, at, list(sessions), at)


def test_registry_and_fund_fallback(conn, tmp_path):
    reg = load_registry()
    assert K("stock", "US", "SPY") in reg
    dup = tmp_path / "r.toml"
    dup.write_text('[[etf]]\nkind="stock"\nvenue="US"\nsymbol="X"\nissuer="i"\nsource="s"\nsource_ref="r"\n' * 2)
    with pytest.raises(ValueError):
        load_registry(dup)
    lev = tmp_path / "l.toml"
    lev.write_text('[[etf]]\nkind="stock"\nvenue="US"\nsymbol="X2"\nissuer="i"\nsource="s"\nsource_ref="r"\n'
                   'leverage="-2"\n')
    taxonomy = load_taxonomy()
    sync_registry(conn, load_registry(lev), taxonomy, T0)
    sync_registry(conn, load_registry(lev), taxonomy, T0 + timedelta(hours=1))
    assert conn.execute("SELECT COUNT(*) FROM classifications WHERE fund = 1").fetchone()[0] == 1
    assert conn.execute("SELECT leverage FROM etf_metadata").fetchone()[0] == "-2"


@pytest.mark.parametrize("parsed, previous, status, coverage", [
    (full(), None, "complete", D(1)),
    (full(a="0.5"), None, "failed", D("0.9")),
    (Parsed(date(2026, 12, 1), "partial", [Holding("AAA", "security", A, weight=D("0.3"))]), None, "partial",
     D("0.3")),
    (Parsed(date(2026, 12, 1), "partial", [Holding("AAA", "security", A, weight=D("1.1"))]), None, "failed",
     D("1.1")),
    (full(), 3, "failed", D(1)),
    (Parsed(date(2026, 12, 1), "issuer_full", [Holding("AAA", "security", A, weight=D("0.5")),
                                               Holding("AAA", "security", A, weight=D("0.5"))]), None, "failed",
     D(1)),
    (Parsed(date(2026, 12, 1), "issuer_full", [Holding("AAA", "security", A, market_value=D(980)),
                                               Holding("SW", "derivative", None, market_value=D(20),
                                                       notional=D(-500))], fund_net_assets=D(1000)), None,
     "complete", D(1)),
    (Parsed(date(2026, 12, 1), "issuer_full", [Holding("AAA", "security", A)]), None, "failed", None),
])
def test_validation(parsed, previous, status, coverage):
    got, cov, _ = validate(parsed, previous)
    assert (got, cov) == (status, coverage)


def test_effective_time_rule_and_source():
    sessions = [Session(OPEN - timedelta(days=1), OPEN - timedelta(hours=17)), Session(OPEN, OPEN + timedelta(hours=7))]
    assert effective_time(full(), sessions) == (OPEN, "rule")
    assert effective_time(full(), []) == (datetime(2026, 12, 2, tzinfo=timezone.utc), "rule")
    assert effective_time(full(effective_at=T0), sessions) == (T0, "source")


def test_unchanged_corrections_and_failed_versions(conn):
    v1, s1 = store(conn, full(), T0, [Session(OPEN, OPEN + timedelta(hours=7))])
    assert s1 == "new"
    assert store(conn, full(), T0 + timedelta(minutes=5)) == (v1, "unchanged")
    v2, s2 = store(conn, full(a="0.61", b="0.39"), T0 + timedelta(hours=1))
    assert s2 == "correction"
    row = conn.execute("SELECT * FROM etf_versions WHERE version_id = ?", (v2,)).fetchone()
    assert row["supersedes_version_id"] == v1 and row["is_correction"] == 1
    v3, s3 = store(conn, full(as_of=date(2026, 12, 2), a="0.1"), T0 + timedelta(days=1))
    assert s3.startswith("failed:")
    assert conn.execute("SELECT COUNT(*) FROM etf_retrievals").fetchone()[0] == 4
    late = T0 + timedelta(days=3)
    assert version_at(conn, FUND, late, late)["version_id"] == v2
    assert version_at(conn, FUND, late, T0 + timedelta(minutes=30))["version_id"] == v1


def test_point_in_time_and_precedence(conn):
    v1, _ = store(conn, full(), T0, [Session(OPEN, OPEN + timedelta(hours=7))])
    assert version_at(conn, FUND, OPEN - timedelta(seconds=1), OPEN) is None
    assert version_at(conn, FUND, OPEN, T0 - timedelta(seconds=1)) is None
    assert version_at(conn, FUND, OPEN, OPEN)["version_id"] == v1
    proxy = Parsed(date(2026, 12, 2), "index_proxy", [Holding("AAA", "security", A, weight=D(1))])
    store(conn, proxy, T0 + timedelta(days=1))
    later = OPEN + timedelta(days=2)
    assert version_at(conn, FUND, later, later)["version_id"] == v1


def composer(conn, prices, boundary):
    market = Market({k: Quote(D(p), "USD", "fresh") for k, p in prices.items()}, {"KRW": D(1), "USD": D(1000)})
    return Composer(conn, market, boundary, boundary)


def test_drift_uses_fund_return(conn):
    store(conn, full(), T0, [Session(OPEN, OPEN + timedelta(hours=7))])
    comp = composer(conn, {FUND: "119.2", A: 66, B: 20}, OPEN)
    out = expand("acct", FUND, D(1192000), "exact", lambda k: EQ, comp)
    values = {leaf.path[-1]: leaf.exposure.quantize(D("0.01")) for leaf in out.leaves}
    assert values == {"stock:US:AAA": D(792000), "stock:US:BBB": D(400000)}
    assert all(abs(r) < D("0.01") for _, r in out.residuals)
    assert comp.used == {"1"}
    assert all(leaf.quality == "estimated" for leaf in out.leaves)


def test_missing_prices_and_jumps_use_as_of_weights(conn):
    store(conn, full(), T0, [Session(OPEN, OPEN + timedelta(hours=7))])
    comp = composer(conn, {FUND: 100, A: 150}, OPEN)
    out = expand("acct", FUND, D(1000), "exact", lambda k: EQ, comp)
    assert {leaf.path[-1]: leaf.exposure for leaf in out.leaves} == {"stock:US:AAA": D(600), "stock:US:BBB": D(400)}


def test_derivatives_cash_partial_and_unresolved(conn):
    parsed = Parsed(date(2026, 12, 1), "partial", [
        Holding("AAA", "security", A, market_value=D(300)),
        Holding("USD", "cash", None, market_value=D(100)),
        Holding("SWAP", "derivative", None, market_value=D(10), notional=D(-500)),
        Holding("ZZZ", "security", None, weight=D("0.1"))], fund_net_assets=D(1000))
    store(conn, parsed, T0, [Session(OPEN, OPEN + timedelta(hours=7))])
    comp = composer(conn, {}, OPEN)
    out = expand("acct", FUND, D(10000), "exact", lambda k: EQ if k == A else None, comp)
    got = {(leaf.path[-1], leaf.classification.asset_class, leaf.reason): leaf.exposure for leaf in out.leaves}
    assert got == {("stock:US:AAA", "Equity", None): D(3000),
                   ("cash:USD", "Cash (ETF-internal)", None): D(1000),
                   ("unresolved:ETF:SWAP", "Unknown data", "unclassified"): D(-5000),
                   ("unresolved:ETF:ZZZ", "Unknown data", "unclassified"): D(1000),
                   ("stock:US:FUND", "Unknown data", "holdings_incomplete"): D(4900)}
    assert out.residuals == [(("stock:US:FUND",), D(0))] or out.residuals == []


def test_per_share_quantities(conn):
    parsed = Parsed(date(2026, 12, 1), "issuer_full",
                    [Holding("AAA", "security", A, quantity=D(100), weight=D(1), price=D(50), currency="USD")],
                    shares_outstanding=D(1000), nav_per_share=D(5), currency="USD")
    store(conn, parsed, T0, [Session(OPEN, OPEN + timedelta(hours=7))])
    comp = composer(conn, {FUND: 6, A: 60}, OPEN)
    out = expand("acct", FUND, D(60000), "exact", lambda k: EQ, comp, shares=D(10))
    assert [(leaf.exposure, leaf.quality) for leaf in out.leaves] == [(D(60000), "exact")]


def test_recursive_component_keys(conn):
    store(conn, Parsed(date(2026, 12, 1), "issuer_full", [Holding("INN", "security", INNER, weight=D(1))]), T0,
          [Session(OPEN, OPEN + timedelta(hours=7))])
    store_version(conn, INNER, Parsed(date(2026, 12, 1), "issuer_full", [Holding("AAA", "security", A, weight=D(1))]),
                  None, T0, [Session(OPEN, OPEN + timedelta(hours=7))], T0)
    assert component_keys(conn, {FUND}, OPEN, OPEN) == {INNER, A}
    assert component_keys(conn, {FUND}, OPEN - timedelta(seconds=1), OPEN) == set()


ACCT = AccountConfig(id="cccccccc-cccc-4ccc-8ccc-cccccccccccc", provider="kiwoom", type="general", label="K",
                     secret="k")


def test_snapshot_uses_versions_and_records_inputs(conn):
    repo.register_account(conn, ACCT, T0)
    store(conn, full(), T0, [Session(OPEN, OPEN + timedelta(hours=7))])
    minute = OPEN + timedelta(minutes=1)
    fetch = AccountFetch(account_id=ACCT.id, status=FetchStatus.OK, requested_at=minute, received_at=minute,
                         cash={"KRW": D(0)}, cash_quality=CashQuality.EXACT, nav_quality=NavQuality.EXACT,
                         positions=[Position("p", FUND, D(10))])
    repo.record_fetch(conn, fetch, minute, 0, minute)
    book = QuoteBook()
    book.add(Batch("price", "test", minute, {"stock:US:FUND": Entry(D("119.2"), "USD", minute),
                                             "stock:US:AAA": Entry(D(66), "USD", minute),
                                             "stock:US:BBB": Entry(D(20), "USD", minute)}), minute, 1)
    book.add(Batch("fx", "test", minute, {"USD": Entry(D(1000), "KRW", minute)}), minute, 2)
    boundary = minute + timedelta(seconds=50)
    snap = compute_snapshot(conn, [ACCT], book, minute, boundary, boundary, None, timedelta(minutes=5),
                            timedelta(minutes=30))
    assert ("etf_version", "1") in snap.inputs
    assert ("price", "1#stock:US:AAA") in snap.inputs
    assert snap.totals["long"].quantize(D(1)) == D(1192000) and snap.totals["nav_krw"] == D(1192000)
