from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from portfolio_monitor.classification.resolver import classifier_at
from portfolio_monitor.classification.taxonomy import load_taxonomy
from portfolio_monitor.config import AccountConfig
from portfolio_monitor.etf.versions import Composer, Holding, Parsed, component_keys, effective_time, load_registry, \
    store_version, sync_registry, validate, version_at
from portfolio_monitor.exposure.lookthrough import Classification, expand
from portfolio_monitor.exposure.valuation import Market, Quote
from portfolio_monitor.market.book import QuoteBook
from portfolio_monitor.market.feeds import Batch, Entry, Session
from portfolio_monitor.models import AccountFetch, CashQuality, FetchStatus, InstrumentKey as K, NavQuality, \
    Position, iso
from portfolio_monitor.snapshot import compute_snapshot
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate

T0 = datetime(2026, 12, 1, 22, 0, tzinfo=timezone.utc)
OPEN = datetime(2026, 12, 2, 14, 30, tzinfo=timezone.utc)
SESSIONS = [Session(OPEN, OPEN + timedelta(hours=7))]
FUND, A, B, INNER = K("stock", "US", "FUND"), K("stock", "US", "AAA"), K("stock", "US", "BBB"), K("stock", "US", "INN")
EQ = Classification("Equity", entity="x")
DAY = date(2026, 12, 1)


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "e.db")
    migrate(c)
    return c


def full(as_of=DAY, a="0.6", b="0.4", kind="issuer_full", **kw):
    return Parsed(as_of, kind, [Holding("AAA", "security", A, weight=D(a), price=D(50), currency="USD"),
                                Holding("BBB", "security", B, weight=D(b), price=D(20), currency="USD")],
                  fund_close=D(100), currency="USD", **kw)


def store(conn, parsed, at, sessions=SESSIONS, etf=FUND):
    return store_version(conn, etf, parsed, None, at, list(sessions), at)


def test_registry_and_fund_fallback(conn, tmp_path):
    assert K("stock", "US", "SPY") in load_registry()
    dup = tmp_path / "r.toml"
    dup.write_text('[[etf]]\nkind="stock"\nvenue="US"\nsymbol="X"\nissuer="i"\nsource="s"\nsource_ref="r"\n' * 2)
    with pytest.raises(ValueError):
        load_registry(dup)
    lev = tmp_path / "l.toml"
    lev.write_text('[[etf]]\nkind="stock"\nvenue="US"\nsymbol="X2"\nissuer="i"\nsource="s"\nsource_ref="r"\n'
                   'leverage="-2"\n')
    taxonomy = load_taxonomy()
    key = K("stock", "US", "X2")
    plain = {"taxonomy_version": taxonomy.version, "asset_class": "Equity", "source": "issuer", "confidence": D(1),
             "valid_from": T0 - timedelta(days=1)}
    repo.insert_classification(conn, repo.instrument_id(conn, key, T0), plain, T0 - timedelta(days=1))
    sync_registry(conn, load_registry(lev), taxonomy, T0)
    sync_registry(conn, load_registry(lev), taxonomy, T0 + timedelta(hours=1))
    assert conn.execute("SELECT COUNT(*) FROM classifications WHERE fund = 1").fetchone()[0] == 1
    assert conn.execute("SELECT leverage FROM etf_metadata").fetchone()[0] == "-2"
    cls = classifier_at(conn, T0 + timedelta(hours=2), T0 + timedelta(hours=2))(key)
    leaves = expand("a", key, D(100), "exact", lambda k: cls, lambda k: None).leaves
    assert [(leaf.classification.asset_class, leaf.reason, leaf.exposure) for leaf in leaves] == \
        [("Unknown data", "holdings_missing", -200)]


def _q(**kw):
    return Holding("AAA", "security", A, **kw)


@pytest.mark.parametrize("parsed, previous, status, coverage", [
    (full(), None, "complete", D(1)),
    (full(a="0.5"), None, "failed", D("0.9")),
    (Parsed(DAY, "partial", [_q(weight=D("0.3"))]), None, "partial", D("0.3")),
    (Parsed(DAY, "partial", [_q(weight=D("1.1"))]), None, "failed", D("1.1")),
    (full(), 3, "failed", D(1)),
    (Parsed(DAY, "issuer_full", [_q(weight=D("0.5")), _q(weight=D("0.5"))]), None, "failed", D(1)),
    (Parsed(DAY, "issuer_full", [_q(market_value=D(980)),
                                 Holding("SW", "derivative", None, market_value=D(20), notional=D(-500))],
            fund_net_assets=D(1000)), None, "complete", D(1)),
    (Parsed(DAY, "issuer_full", [_q()]), None, "failed", D(0)),
    (Parsed(DAY, "issuer_full", [_q(weight=D(1), market_value=D(500))], fund_net_assets=D(1000)), None, "failed",
     D("0.5")),
    (Parsed(DAY, "issuer_full", [_q(quantity=D(10), price=D(100), currency="USD")], fund_net_assets=D(1000),
            currency="USD"), None, "complete", D(1)),
    (Parsed(DAY, "issuer_full", [_q(quantity=D(10), price=D(1), currency="USD", fx_rate=D(100))],
            fund_net_assets=D(1000), currency="KRW"), None, "complete", D(1)),
    (Parsed(DAY, "issuer_full", [_q(quantity=D(10), price=D(1), currency="USD")], fund_net_assets=D(1000),
            currency="KRW"), None, "failed", D(0)),
])
def test_validation(parsed, previous, status, coverage):
    got, cov, _ = validate(parsed, previous)
    assert (got, cov) == (status, coverage)


def test_effective_time_rule_source_and_deferral(conn):
    sessions = [Session(OPEN - timedelta(days=1), OPEN - timedelta(hours=17))] + SESSIONS
    assert effective_time(full(), sessions) == (OPEN, "rule")
    assert effective_time(full(), sessions[:1]) is None
    assert effective_time(full(effective_at=T0), []) == (T0, "source")
    assert store(conn, full(), T0, sessions[:1]) == (None, "deferred")
    assert conn.execute("SELECT COUNT(*) FROM etf_versions").fetchone()[0] == 0
    assert conn.execute("SELECT status FROM etf_retrievals").fetchone()[0].startswith("deferred")


def test_unchanged_corrections_and_failed_versions(conn):
    v1, s1 = store(conn, full(), T0)
    assert s1 == "new"
    assert store(conn, full(), T0 + timedelta(minutes=5)) == (v1, "unchanged")
    v2, s2 = store(conn, full(a="0.61", b="0.39"), T0 + timedelta(hours=1), [])
    assert s2 == "correction"
    row = conn.execute("SELECT * FROM etf_versions WHERE version_id = ?", (v2,)).fetchone()
    assert row["supersedes_version_id"] == v1 and row["is_correction"] == 1
    assert row["effective_at"] == iso(OPEN)
    moved = full(a="0.61", b="0.39", effective_at=OPEN + timedelta(hours=1))
    v3, s3 = store(conn, moved, T0 + timedelta(hours=2))
    assert s3 == "correction" and v3 != v2
    dup = Parsed(date(2026, 12, 2), "issuer_full", [_q(weight=D("0.5")), _q(weight=D("0.5"))])
    next_day = [Session(OPEN + timedelta(days=1), OPEN + timedelta(days=1, hours=7))]
    v4, s4 = store(conn, dup, T0 + timedelta(days=1), next_day)
    assert v4 is not None and s4.startswith("failed:")
    assert conn.execute("SELECT COUNT(*) FROM etf_holdings WHERE version_id = ?", (v4,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM etf_retrievals").fetchone()[0] == 5
    late = T0 + timedelta(days=3)
    assert version_at(conn, FUND, late, late)["version_id"] == v3
    assert version_at(conn, FUND, OPEN, late) is None
    assert version_at(conn, FUND, OPEN, T0 + timedelta(minutes=90))["version_id"] == v2
    assert version_at(conn, FUND, late, T0 + timedelta(minutes=30))["version_id"] == v1


def test_identity_changes_are_corrections(conn):
    store(conn, full(), T0)
    moved = Parsed(DAY, "issuer_full", [Holding("AAA", "security", B, weight=D("0.6"), price=D(50), currency="USD"),
                                        Holding("BBB", "security", B, weight=D("0.4"), price=D(20), currency="USD")],
                   fund_close=D(100), currency="USD")
    assert store(conn, moved, T0 + timedelta(hours=1))[1] == "correction"


def test_source_precedence_and_scoped_lineage(conn):
    v1, _ = store(conn, full(), T0)
    v2, s2 = store(conn, full(kind="pcf"), T0 + timedelta(hours=1))
    assert s2 == "new"
    assert store(conn, full(), T0 + timedelta(hours=2)) == (v1, "unchanged")
    later = OPEN + timedelta(days=2)
    next_day = [Session(OPEN + timedelta(days=1), OPEN + timedelta(days=1, hours=7))]
    store(conn, full(as_of=date(2026, 12, 2), kind="pcf"), OPEN + timedelta(hours=8), next_day)
    assert version_at(conn, FUND, later, later)["version_id"] == v1
    store(conn, full(as_of=date(2026, 12, 2)), OPEN + timedelta(hours=8), next_day)
    assert version_at(conn, FUND, later, later)["as_of_date"] == "2026-12-02"
    assert version_at(conn, FUND, OPEN - timedelta(seconds=1), later) is None
    assert version_at(conn, FUND, OPEN, T0 - timedelta(seconds=1)) is None


def composer(conn, prices, boundary, fx=None):
    market = Market({k: Quote(D(p), "USD", "fresh") for k, p in prices.items()},
                    {"KRW": D(1), "USD": D(1000), **(fx or {})})
    return Composer(conn, market, boundary, boundary)


def test_drift_uses_fund_return(conn):
    store(conn, full(), T0)
    comp = composer(conn, {FUND: "119.2", A: 66, B: 20}, OPEN)
    out = expand("acct", FUND, D(1192000), "exact", lambda k: EQ, comp)
    values = {leaf.path[-1]: leaf.exposure.quantize(D("0.01")) for leaf in out.leaves}
    assert values == {"stock:US:AAA": D(792000), "stock:US:BBB": D(400000)}
    assert all(abs(r) < D("0.01") for _, r in out.residuals)
    assert comp.used == {"1"} and comp.recorded == T0 and comp.flags == set()
    assert all(leaf.quality == "estimated" for leaf in out.leaves)


def test_drift_includes_fx_against_fund_currency(conn):
    parsed = Parsed(DAY, "issuer_full", [Holding("AAA", "security", A, weight=D(1), price=D(10), currency="USD",
                                                 fx_rate=D(1000))], fund_close=D(10000), currency="KRW")
    store(conn, parsed, T0)
    market = Market({A: Quote(D(10), "USD", "fresh"), FUND: Quote(D(12000), "KRW", "fresh")},
                    {"KRW": D(1), "USD": D(1200)})
    comp = Composer(conn, market, OPEN, OPEN)
    assert comp(FUND).components[0].price_return == D("1.2") and comp(FUND).fund_return == D("1.2")
    out = expand("acct", FUND, D(12000), "exact", lambda k: EQ, comp)
    assert [leaf.exposure for leaf in out.leaves] == [D(12000)]


def test_jumps_flag_and_use_as_of_weights(conn):
    store(conn, full(), T0)
    comp = composer(conn, {FUND: 100, A: 150}, OPEN)
    out = expand("acct", FUND, D(1000), "exact", lambda k: EQ, comp)
    assert {leaf.path[-1]: leaf.exposure for leaf in out.leaves} == {"stock:US:AAA": D(600), "stock:US:BBB": D(400)}
    assert comp.flags == {"possible_corporate_action:stock:US:FUND:stock:US:AAA"}


def test_derivatives_cash_partial_and_unresolved(conn):
    parsed = Parsed(DAY, "partial", [
        _q(market_value=D(300)),
        Holding("USD", "cash", None, market_value=D(100)),
        Holding("SWAP", "derivative", None, quantity=D(5), market_value=D(10), notional=D(-500)),
        Holding("ZZZ", "security", None, weight=D("0.1"))], fund_net_assets=D(1000))
    store(conn, parsed, T0)
    comp = composer(conn, {}, OPEN)
    out = expand("acct", FUND, D(10000), "exact", lambda k: EQ if k == A else None, comp, shares=D(10))
    got = {(leaf.path[-1], leaf.classification.asset_class, leaf.reason): leaf.exposure for leaf in out.leaves}
    assert got == {("stock:US:AAA", "Equity", None): D(3000),
                   ("cash:USD", "Cash (ETF-internal)", None): D(1000),
                   ("unresolved:ETF:ZZZ", "Unknown data", "unclassified"): D(1000),
                   ("stock:US:FUND", "Unknown data", "holdings_incomplete"): D(4900)}
    assert out.residuals == [] and out.unvalued == ["stock:US:FUND/unresolved:ETF:SWAP"]


def test_full_source_has_no_uncovered_leaf(conn):
    store(conn, full(a="0.59"), T0)
    out = expand("acct", FUND, D(1000), "exact", lambda k: EQ, composer(conn, {}, OPEN))
    assert sorted(leaf.path[-1] for leaf in out.leaves) == ["stock:US:AAA", "stock:US:BBB"]
    assert out.residuals == [(("stock:US:FUND",), D(10))]


def test_per_share_quantities(conn):
    parsed = Parsed(DAY, "issuer_full",
                    [Holding("AAA", "security", A, quantity=D(100), weight=D(1), price=D(50), currency="USD")],
                    shares_outstanding=D(1000), fund_close=D(5), currency="USD")
    store(conn, parsed, T0)
    out = expand("acct", FUND, D(60000), "exact", lambda k: EQ, composer(conn, {FUND: 6, A: 60}, OPEN), shares=D(10))
    assert [(leaf.exposure, leaf.quality) for leaf in out.leaves] == [(D(60000), "exact")]


def test_index_proxy_multiple_is_version_data(conn):
    store(conn, Parsed(DAY, "index_proxy", [_q(weight=D(1))], multiple=D(2)), T0)
    conn.execute("INSERT INTO etf_metadata (instrument_id, leverage, updated_at) VALUES (1, '3', 'x')")
    out = expand("acct", FUND, D(1000), "exact", lambda k: EQ, composer(conn, {}, OPEN))
    assert [(leaf.exposure, leaf.quality) for leaf in out.leaves] == [(D(2000), "approximated")]


def test_recursive_component_keys(conn):
    store(conn, Parsed(DAY, "issuer_full", [Holding("INN", "security", INNER, weight=D(1))]), T0)
    store(conn, Parsed(DAY, "issuer_full", [_q(weight=D(1))]), T0, etf=INNER)
    assert component_keys(conn, {FUND}, OPEN, OPEN) == {INNER, A}
    assert component_keys(conn, {FUND}, OPEN - timedelta(seconds=1), OPEN) == set()


ACCT = AccountConfig(id="cccccccc-cccc-4ccc-8ccc-cccccccccccc", provider="kiwoom", type="general", label="K",
                     secret="k")


def test_snapshot_uses_versions_and_records_inputs(conn):
    repo.register_account(conn, ACCT, T0)
    store(conn, full(), T0)
    minute = OPEN + timedelta(minutes=1)
    fetch = AccountFetch(account_id=ACCT.id, status=FetchStatus.OK, requested_at=minute, received_at=minute,
                         cash={"KRW": D(0)}, cash_quality=CashQuality.EXACT, nav_quality=NavQuality.EXACT,
                         positions=[Position("p", FUND, D(10))])
    repo.record_fetch(conn, fetch, minute, 0, minute)
    store(conn, Parsed(date(2026, 12, 2), "issuer_full", [_q()]), minute + timedelta(seconds=30),
          [Session(OPEN + timedelta(days=1), OPEN + timedelta(days=1, hours=7))])
    assert conn.execute("SELECT completeness FROM etf_versions WHERE version_id = 2").fetchone()[0] == "failed"
    book = QuoteBook()
    book.add(Batch("price", "test", minute, {"stock:US:FUND": Entry(D(120), "USD", minute),
                                             "stock:US:AAA": Entry(D(66), "USD", minute),
                                             "stock:US:BBB": Entry(D(20), "USD", minute)}), minute, 1)
    book.add(Batch("fx", "test", minute, {"USD": Entry(D(1000), "KRW", minute)}), minute, 2)
    boundary = minute + timedelta(seconds=50)
    snap = compute_snapshot(conn, [ACCT], book, minute, boundary, boundary + timedelta(minutes=2), None,
                            timedelta(minutes=5), timedelta(minutes=30))
    assert ("etf_version", "1") in snap.inputs and ("price", "1#stock:US:AAA") in snap.inputs
    assert snap.totals["long"].quantize(D(1)) == D(1192000) and snap.totals["nav_krw"] == D(1200000)
    assert snap.knowledge_used == boundary
    [residual] = snap.accounts[ACCT.id]["residuals"]
    assert residual["path"] == "p/stock:US:FUND" and residual["krw"].quantize(D(1)) == D(8000)


def test_mixed_identity_duplicates_are_stored_as_failed(conn):
    dup = Parsed(DAY, "issuer_full", [_q(weight=D("0.5")), Holding("AAA", "security", None, weight=D("0.5"))])
    version, status = store(conn, dup, T0)
    assert version is not None and status.startswith("failed:")


def test_split_detected_without_as_of_fx(conn):
    parsed = Parsed(DAY, "issuer_full", [Holding("AAA", "security", A, quantity=D(100), weight=D(1), price=D(100),
                                                 currency="USD")], shares_outstanding=D(1000), currency="KRW")
    store(conn, parsed, T0)
    comp = composer(conn, {A: 25}, OPEN)
    out = expand("acct", FUND, D(100000), "exact", lambda k: EQ, comp, shares=D(10))
    assert [(leaf.exposure, leaf.quality) for leaf in out.leaves] == [(D(100000), "estimated")]
    assert comp.flags == {"possible_corporate_action:stock:US:FUND:stock:US:AAA"}


def test_per_share_derivative_keeps_sign_at_a_premium(conn):
    parsed = Parsed(DAY, "issuer_full", [_q(market_value=D(5000)),
                                         Holding("SW", "derivative", None, quantity=D(3), market_value=D(0),
                                                 notional=D(-500))],
                    fund_net_assets=D(5000), shares_outstanding=D(1000), fund_close=D(5), currency="USD")
    store(conn, parsed, T0)
    out = expand("acct", FUND, D(60000), "exact", lambda k: EQ, composer(conn, {FUND: 6}, OPEN), shares=D(10))
    swap = [leaf for leaf in out.leaves if leaf.path[-1] == "unresolved:ETF:SW"]
    assert [(leaf.exposure, leaf.quality) for leaf in swap] == [(D(-5000), "exact")]


def test_registry_leverage_is_captured_in_proxy_versions(conn, tmp_path):
    lev = tmp_path / "l.toml"
    lev.write_text('[[etf]]\nkind="stock"\nvenue="US"\nsymbol="FUND"\nissuer="i"\nsource="s"\nsource_ref="r"\n'
                   'leverage="-2"\n')
    sync_registry(conn, load_registry(lev), load_taxonomy(), T0)
    store(conn, Parsed(DAY, "index_proxy", [_q(weight=D(1))]), T0)
    conn.execute("UPDATE etf_metadata SET leverage = '3'")
    out = expand("acct", FUND, D(1000), "exact", lambda k: EQ, composer(conn, {}, OPEN))
    assert [leaf.exposure for leaf in out.leaves] == [D(-2000)]


def test_positive_fund_fields_and_dated_count_baseline(conn):
    bad = Parsed(DAY, "issuer_full", [_q(weight=D(1))], shares_outstanding=D(-5))
    assert validate(bad, None)[0] == "failed"
    many = Parsed(date(2026, 12, 5), "issuer_full", [Holding(f"C{i}", "security", None, weight=D("0.1"))
                                                     for i in range(10)])
    at = T0 + timedelta(days=4)
    store_version(conn, FUND, many, None, at, [], at)
    few = Parsed(date(2026, 11, 30), "issuer_full", [_q(weight=D(1))], effective_at=T0)
    assert store_version(conn, FUND, few, None, at, [], at)[1] == "new"


def test_origins_keep_separate_lineage(conn):
    manual = full()
    sec = full(a="0.59", b="0.41")
    sec.origin = "sec"
    store(conn, manual, T0)
    vid, status = store(conn, sec, T0 + timedelta(hours=1))
    assert status == "new"
    assert conn.execute("SELECT origin, supersedes_version_id FROM etf_versions WHERE version_id = ?",
                        (vid,)).fetchone()[:] == ("sec", None)


def test_correction_with_earlier_effective_time_wins(conn):
    v1, _ = store(conn, full(effective_at=OPEN + timedelta(hours=2)), T0)
    v2, s2 = store(conn, full(a="0.61", b="0.39", effective_at=OPEN), T0 + timedelta(hours=1))
    assert s2 == "correction"
    late = OPEN + timedelta(days=1)
    assert version_at(conn, FUND, late, late)["version_id"] == v2


def test_fund_return_estimated_from_components_without_fund_close(conn):
    parsed = Parsed(DAY, "issuer_full", [Holding("AAA", "security", A, weight=D("0.5"), price=D(10), currency="USD"),
                                         Holding("BBB", "security", B, weight=D("0.5"), price=D(10), currency="USD")],
                    currency="USD")
    store(conn, parsed, T0)
    comp = composer(conn, {A: 15, B: 10}, OPEN)
    out = expand("acct", FUND, D(1250), "exact", lambda k: EQ, comp)
    assert {leaf.path[-1]: leaf.exposure for leaf in out.leaves} == {"stock:US:AAA": D(750), "stock:US:BBB": D(500)}


def test_derivative_on_etf_does_not_pass_notional_as_shares(conn):
    inner = Parsed(DAY, "issuer_full", [Holding("AAA", "security", A, quantity=D(10), weight=D(1), price=D(1),
                                                currency="USD")], shares_outstanding=D(10), currency="USD")
    store(conn, inner, T0, etf=INNER)
    outer = Parsed(DAY, "issuer_full", [Holding("CASH", "cash", None, market_value=D(100)),
                                        Holding("SW", "derivative", INNER, market_value=D(0), notional=D(-50))],
                   fund_net_assets=D(100), shares_outstanding=D(100), currency="USD")
    store(conn, outer, T0)
    comp = composer(conn, {A: 2}, OPEN)
    out = expand("acct", FUND, D(100), "exact", lambda k: EQ, comp, shares=D(10))
    assert [leaf.exposure for leaf in out.leaves if leaf.path[-1] == "stock:US:AAA"] == [D(-5000)]


def test_failed_correction_does_not_break_the_chain(conn):
    v1, _ = store(conn, full(effective_at=OPEN + timedelta(hours=2)), T0)
    bad = full(a="0.1", effective_at=OPEN + timedelta(hours=1))
    v2, s2 = store(conn, bad, T0 + timedelta(hours=1))
    assert s2.startswith("failed:")
    v3, s3 = store(conn, full(a="0.61", b="0.39", effective_at=OPEN), T0 + timedelta(hours=2))
    assert s3 == "correction"
    assert conn.execute("SELECT supersedes_version_id FROM etf_versions WHERE version_id = ?", (v3,)).fetchone()[0] == v1
    late = OPEN + timedelta(days=1)
    assert version_at(conn, FUND, late, late)["version_id"] == v3


def test_partial_fund_return_keeps_undisclosed_part_flat(conn):
    parsed = Parsed(DAY, "partial", [Holding("AAA", "security", A, weight=D("0.4"), price=D(10), currency="USD")],
                    currency="USD")
    store(conn, parsed, T0)
    out = expand("acct", FUND, D(1200), "exact", lambda k: EQ, composer(conn, {A: 15}, OPEN))
    values = {leaf.path[-1]: leaf.exposure for leaf in out.leaves}
    assert values["stock:US:AAA"] == D(600)


def test_implausible_estimated_fund_return_is_not_used(conn):
    parsed = Parsed(DAY, "issuer_full", [Holding("AAA", "security", A, weight=D("10"), price=D(10), currency="USD"),
                                         Holding("BBB", "security", B, weight=D("-9"), price=D(10), currency="USD")],
                    currency="USD")
    store(conn, parsed, T0)
    out = expand("acct", FUND, D(100), "exact", lambda k: EQ, composer(conn, {A: 10, B: D("11.1")}, OPEN))
    values = {leaf.path[-1]: leaf.exposure for leaf in out.leaves}
    assert values == {"stock:US:AAA": D(1000), "stock:US:BBB": D(-900)}


def test_migration_backfills_origin_and_index(tmp_path):
    from portfolio_monitor.storage.db import MIGRATIONS_DIR
    c = connect(tmp_path / "old.db")
    for sql in sorted(MIGRATIONS_DIR.glob("*.sql"))[:4]:
        c.executescript(sql.read_text())
    c.execute("PRAGMA user_version = 4")
    c.execute("INSERT INTO instruments (kind, venue, symbol, created_at) VALUES ('stock', 'US', 'IVV', 'x')")
    c.execute("INSERT INTO etf_metadata (instrument_id, index_id, updated_at) VALUES (1, 'S&P 500', 'x')")
    c.execute("""INSERT INTO etf_versions (etf_id, as_of_date, effective_at, effective_basis, retrieved_at, recorded_at,
                   source_kind, source_url, sha256, completeness) VALUES (1, '2026-09-30', 'x', 'rule', 'x', 'x',
                   'issuer_full', 'https://www.sec.gov/Archives/edgar/data/1/000000000000000001/primary_doc.xml',
                   'h', 'complete')""")
    migrate(c)
    assert c.execute("SELECT origin, index_id FROM etf_versions").fetchone()[:] == ("legacy", "S&P 500")
    with pytest.raises(Exception):
        c.execute("UPDATE etf_versions SET origin = 'manual'")


def test_unknown_derivative_exposure_is_unvalued_not_zero(conn):
    from portfolio_monitor.exposure.valuation import value_account
    from portfolio_monitor.models import AccountFetch, CashQuality, FetchStatus, NavQuality, Position
    parsed = Parsed(DAY, "issuer_full", [_q(market_value=D(990)),
                                         Holding("SWAP", "derivative", None, market_value=D(10))],
                    fund_net_assets=D(1000), currency="USD")
    assert validate(parsed, None)[0] == "complete"
    store(conn, parsed, T0)
    comp = composer(conn, {}, OPEN)
    out = expand("acct", FUND, D(1000), "exact", lambda k: EQ, comp)
    assert [leaf.path[-1] for leaf in out.leaves] == ["stock:US:AAA"]
    assert out.unvalued == ["stock:US:FUND/unresolved:ETF:SWAP"]
    assert out.residuals == []
    fetch = AccountFetch(account_id="acct", status=FetchStatus.OK, requested_at=OPEN, received_at=OPEN,
                         cash={}, cash_quality=CashQuality.EXACT, nav_quality=NavQuality.EXACT,
                         positions=[Position("p1", FUND, D(1), "USD", D(1000))])
    market = Market({FUND: Quote(D(1000), "USD", "fresh")}, {"KRW": D(1), "USD": D(1)})
    result = value_account(fetch, market, lambda k: EQ, composer(conn, {}, OPEN))
    assert result.unvalued == ["p1:stock:US:FUND/unresolved:ETF:SWAP"]


def test_unknown_derivative_paths_never_crash_or_count_zero(conn):
    parsed = Parsed(DAY, "issuer_full", [Holding("AAA", "security", A, weight=D(1), price=D(10), currency="USD"),
                                         Holding("FUT", "derivative", A, quantity=D(1), notional=D(-50),
                                                 price=D(10), currency="USD")],
                    shares_outstanding=D(100), currency="USD")
    store(conn, parsed, T0)
    exact = expand("acct", FUND, D(1000), "exact", lambda k: EQ, composer(conn, {A: 10}, OPEN), shares=D(10))
    assert exact.unvalued == [] and D(-5000) in [leaf.exposure for leaf in exact.leaves]
    jumped = expand("acct", FUND, D(1000), "exact", lambda k: EQ, composer(conn, {A: 30}, OPEN), shares=D(10))
    assert jumped.unvalued == ["stock:US:FUND/stock:US:AAA"]


def test_legacy_unmapped_marker_rows_are_unknown(conn):
    legacy = Parsed(DAY, "issuer_full", [_q(market_value=D(1000)),
                                         Holding("SW", "derivative", None, market_value=D(0), notional=D(0),
                                                 raw_name="[notional not mapped] SWAP")],
                    fund_net_assets=D(1000), currency="USD")
    store(conn, legacy, T0)
    out = expand("acct", FUND, D(1000), "exact", lambda k: EQ, composer(conn, {}, OPEN))
    assert out.unvalued == ["stock:US:FUND/unresolved:ETF:SW"]
    assert [leaf.path[-1] for leaf in out.leaves] == ["stock:US:AAA"]


def test_marker_is_per_row_for_exact_and_legacy_legs(conn):
    rows = [Holding("A-FUT", "derivative", A, notional=D(-50), market_value=D(0)),
            Holding("B-LEG", "derivative", B, notional=D(0), market_value=D(0), raw_name="[notional not mapped] X"),
            Holding("C", "cash", None, weight=D(1))]
    store(conn, Parsed(DAY, "issuer_full", rows, shares_outstanding=D(100), currency="USD"), T0)
    out = expand("acct", FUND, D(1000), "exact", lambda k: EQ, composer(conn, {}, OPEN), shares=D(10))
    values = {leaf.path[-1]: leaf.exposure for leaf in out.leaves}
    assert values["stock:US:AAA"] == D(-5000) and "stock:US:BBB" not in values
    assert out.unvalued == ["stock:US:FUND/stock:US:BBB"]


def test_unmapped_marker_changes_the_digest(conn):
    plain = Parsed(DAY, "issuer_full", [_q(market_value=D(1000)), Holding("SW", "derivative", None, market_value=D(0),
                                                                          raw_name="SWAP")],
                   fund_net_assets=D(1000), currency="USD")
    marked = Parsed(DAY, "issuer_full", [_q(market_value=D(1000)), Holding("SW", "derivative", None,
                                                                           market_value=D(0),
                                                                           raw_name="[notional not mapped] SWAP")],
                    fund_net_assets=D(1000), currency="USD")
    store(conn, plain, T0)
    assert store(conn, marked, T0 + timedelta(hours=1))[1] == "correction"


def test_unmarked_holdings_keep_their_previous_digest():
    import hashlib

    from portfolio_monitor.etf.versions import _digest, _key_text, _text
    from portfolio_monitor.models import dumps
    parsed = full()
    rows = sorted(dumps([h.component_key, h.kind, _key_text(h.instrument), _text(h.quantity), _text(h.weight),
                         _text(h.market_value), _text(h.notional), _text(h.price), h.currency, _text(h.fx_rate)])
                  for h in parsed.holdings)
    head = [parsed.as_of_date.isoformat(), parsed.source_kind, _text(parsed.fund_net_assets),
            _text(parsed.shares_outstanding), _text(parsed.fund_close), parsed.currency, _text(parsed.multiple),
            iso(parsed.effective_at) if parsed.effective_at else None]
    assert _digest(parsed) == hashlib.sha256(dumps([head, rows]).encode()).hexdigest()


def test_index_swap_notional_counts_as_unknown_exposure_named_by_index(conn):
    parsed = Parsed(DAY, "issuer_full", [Holding("AAA", "security", A, market_value=D(300)),
                                         Holding("USD", "cash", None, market_value=D(690)),
                                         Holding("TRS", "derivative", None, market_value=D(10), notional=D(1600),
                                                 raw_name="[index swap] 0123456789abcdef Synthetic Index | TRS")],
                    fund_net_assets=D(1000), currency="USD")
    store(conn, parsed, T0)
    out = expand("acct", FUND, D(1000), "exact", lambda k: EQ if k == A else None, composer(conn, {}, OPEN))
    got = {(leaf.path[-1], leaf.classification.asset_class): leaf.exposure for leaf in out.leaves}
    assert got[("stock:US:AAA", "Equity")] == D(300)
    assert ("index:SWAP:Synthetic Index [0123456789abcdef]", "Unknown data") not in got
    assert out.unvalued == ["stock:US:FUND/index:SWAP:Synthetic Index [0123456789abcdef]"] and out.residuals == []



def test_index_swap_marker_changes_digest(conn):
    base = [_q(market_value=D(1000))]
    plain = Parsed(DAY, "issuer_full", base + [Holding("SW", "derivative", None, market_value=D(0), notional=D(5),
                                                       raw_name="SWAP")], fund_net_assets=D(1000), currency="USD")
    marked = Parsed(DAY, "issuer_full", base + [Holding("SW", "derivative", None, market_value=D(0), notional=D(5),
                                                        raw_name="[index swap] 0123456789abcdef X | SWAP")],
                    fund_net_assets=D(1000), currency="USD")
    store(conn, plain, T0)
    assert store(conn, marked, T0 + timedelta(hours=1))[1] == "correction"


def test_swap_marker_wins_over_isin_mapping_and_index_name_in_digest(conn):
    repo.save_isin_map(conn, {"US5951121038": ("US", "MU")}, T0)
    parsed = Parsed(DAY, "issuer_full", [_q(market_value=D(1000)),
                                         Holding("US5951121038", "derivative", None, market_value=D(0),
                                                 notional=D(500), raw_name="[index swap] 0123456789abcdef Index A | X")],
                    fund_net_assets=D(1000), currency="USD")
    store(conn, parsed, T0)
    comp = composer(conn, {}, OPEN)(FUND)
    assert [c.key for c in comp.components if c.kind == "derivative"] == [K("index", "SWAP", "Index A [0123456789abcdef]")]
    renamed = Parsed(DAY, "issuer_full", [_q(market_value=D(1000)),
                                          Holding("US5951121038", "derivative", None, market_value=D(0),
                                                  notional=D(500), raw_name="[index swap] fedcba9876543210 Index B | X")],
                     fund_net_assets=D(1000), currency="USD")
    assert store(conn, renamed, T0 + timedelta(hours=1))[1] == "correction"


def test_balancing_rows_resolve_to_unitemized_keys(conn):
    def holdings():
        return [_q(market_value=D(1100)),
                Holding("other-liabilities", "cash", None, market_value=D(-100),
                        raw_name="Payables and other liabilities not itemized (fund totals)"),
                Holding("other-assets", "cash", None, market_value=D(0), raw_name="Manual cash")]
    sec = Parsed(DAY, "issuer_full", holdings(), fund_net_assets=D(1000), currency="USD")
    sec.origin = "sec"
    store(conn, sec, T0)
    cash = {c.key for c in composer(conn, {}, OPEN)(FUND).components if c.kind == "cash"}
    assert K("unitemized", "ETF", "other-liabilities") in cash
    assert K("unitemized", "ETF", "other-assets") not in cash


def test_manual_cash_with_balancing_key_stays_cash(conn):
    manual = Parsed(DAY, "issuer_full", [_q(market_value=D(1100)),
                                         Holding("other-liabilities", "cash", None, market_value=D(-100),
                                                 raw_name="Payables and other liabilities not itemized (fund totals)")],
                    fund_net_assets=D(1000), currency="USD")
    store(conn, manual, T0)
    cash = {c.key for c in composer(conn, {}, OPEN)(FUND).components if c.kind == "cash"}
    assert cash and all(k.kind != "unitemized" for k in cash)


def test_three_times_fund_counts_physical_plus_swap_notional_once(conn):
    parsed = Parsed(DAY, "issuer_full", [Holding("AAA", "security", A, market_value=D(500)),
                                         Holding("USD", "cash", None, market_value=D(450)),
                                         Holding("TRS", "derivative", None, market_value=D(50), notional=D(2500),
                                                 raw_name="[index swap] 0123456789abcdef Synthetic Index | TRS")],
                    fund_net_assets=D(1000), currency="USD", multiple=D(3))
    store(conn, parsed, T0)
    out = expand("acct", FUND, D(1000), "exact", lambda k: EQ if k == A else None, composer(conn, {}, OPEN))
    risk = sum(leaf.exposure for leaf in out.leaves if leaf.classification.asset_class != "Cash (ETF-internal)")
    assert risk == D(500) and len(out.unvalued) == 1 and out.residuals == []


def test_regression_opposite_index_swaps_add_to_gross_not_cancel(conn):
    from portfolio_monitor.exposure.aggregate import aggregate
    swap = "[index swap] 0123456789abcdef Synthetic Index | TRS"
    parsed = Parsed(DAY, "issuer_full", [Holding("AAA", "security", A, market_value=D(1000)),
                                         Holding("TRS", "derivative", None, market_value=D(0), notional=D(1600),
                                                 raw_name=swap),
                                         Holding("TRS~2", "derivative", None, market_value=D(0), notional=D(-1600),
                                                 raw_name=swap)],
                    fund_net_assets=D(1000), currency="USD")
    store(conn, parsed, T0)
    out = expand("acct", FUND, D(1000), "exact", lambda k: EQ if k == A else None, composer(conn, {}, OPEN))
    totals = aggregate(out.leaves, D(1000), True)["totals"]
    assert (totals["long"], totals["short"], totals["gross"], totals["net"]) == (D(1000), D(0), D(1000), D(1000))
    assert len(out.unvalued) == 2


def test_regression_cash_reclassification_across_parser_revisions_keeps_count_check_sane(conn):
    old = Parsed(DAY - timedelta(days=30), "issuer_full",
                 [Holding(f"S{i}", "security", None, market_value=D(100)) for i in range(3)]
                 + [Holding(f"R{i}", "other", None, market_value=D(100)) for i in range(3)]
                 + [Holding("USD", "cash", None, market_value=D(400))], fund_net_assets=D(1000), currency="USD")
    old.origin, old.parser_revision = "sec", "nport-2"
    store(conn, old, T0 - timedelta(days=30))
    new = Parsed(DAY, "issuer_full", [Holding(f"S{i}", "security", None, market_value=D(100)) for i in range(3)]
                 + [Holding(f"R{i}", "cash", None, market_value=D(100)) for i in range(3)]
                 + [Holding("USD", "cash", None, market_value=D(400))], fund_net_assets=D(1000), currency="USD")
    new.origin, new.parser_revision = "sec", "nport-3"
    assert store(conn, new, T0)[1] == "new"


def test_regression_count_check_uses_latest_same_revision_baseline_when_revisions_interleave(conn):
    def filing(day, n, revision, kind="security"):
        holdings = [Holding(f"S{i}", kind, None, market_value=D(900) / n) for i in range(n)]
        parsed = Parsed(day, "issuer_full", holdings + [Holding("USD", "cash", None, market_value=D(100))],
                        fund_net_assets=D(1000), currency="USD")
        parsed.origin, parsed.parser_revision = "sec", revision
        parsed.effective_at = datetime.combine(day + timedelta(days=1), datetime.min.time(), timezone.utc)
        return parsed
    assert store(conn, filing(DAY - timedelta(days=60), 10, "nport-3"), T0 - timedelta(days=60))[1] == "new"
    assert store(conn, filing(DAY - timedelta(days=30), 10, "nport-2"), T0 - timedelta(days=30))[1] == "new"
    assert store(conn, filing(DAY, 1, "nport-3"), T0)[1].startswith("failed: component count fell from 10 to 1")
    assert store(conn, filing(DAY + timedelta(days=30), 9, "nport-3"), T0 + timedelta(days=30))[1] == "new"
