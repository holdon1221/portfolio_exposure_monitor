from decimal import Decimal as D

import pytest

from portfolio_monitor.classification.products import load_products, load_products_text, maturity_bucket
from portfolio_monitor.classification.taxonomy import TaxonomyError, load_taxonomy
from portfolio_monitor.exposure.aggregate import aggregate
from portfolio_monitor.exposure.lookthrough import Classification, Component, Composition, expand, symbol
from portfolio_monitor.models import InstrumentKey as K

TAX = load_taxonomy()
DOC = "https://www.sec.gov/Archives/edgar/data/1/000000000026000001/doc.htm"
SEMI, SEMI_INV, HC3, BROAD, CC, BOND, MMF, MIXED = (K("stock", "US", s) for s in
                                                    ("SEMI2", "SEMIINV", "HC3", "BROAD", "CC", "BOND", "MMF", "MIX"))
X = K("stock", "US", "XCORP")


def product(symbol, body):
    return (f'[[product]]\nkind = "stock"\nvenue = "US"\nsymbol = "{symbol}"\ndocument = "{DOC}"\n'
            f'statement = "Synthetic objective."\ndocument_date = "2026-09-28"\n{body}\n')


FILE = "".join([
    product("SEMI2", 'type = "index"\nmultiple = "2"\nsector = "Information Technology"\n'
                     'industry_group = "Semiconductors & Equipment"\nindex = "US Semiconductors"\ncountry = "US"'),
    product("SEMIINV", 'type = "index"\nmultiple = "-2"\nsector = "Information Technology"\n'
                       'industry_group = "Semiconductors & Equipment"\nindex = "US Semiconductors"\ncountry = "US"'),
    product("HC3", 'type = "single_sector"\nmultiple = "3"\nsector = "Health Care"'),
    product("BROAD", 'type = "index"\nmultiple = "-1"\nindex = "US Broad Market"\ncountry = "US"'),
    product("CC", 'type = "covered_call"\nmultiple = "1"\nsector = "Information Technology"\n'
                  'industry_group = "Semiconductors & Equipment"'),
    product("BOND", 'type = "bond"\nmultiple = "1"\nmaturity_years = "15"\ncountry = "US"'),
    product("MMF", 'type = "cash_equivalent"\nmultiple = "1"\ncash_kind = "mmf"'),
])


@pytest.fixture
def products(tmp_path):
    f = tmp_path / "products.toml"
    f.write_text(FILE)
    return load_products(TAX, f)


def run(products, holdings):
    leaves = []
    compositions = {MIXED: Composition("issuer_full", (Component(X, "security", D("0.6"), D(1)),
                                                        Component(SEMI, "security", D("0.4"), D(1))), fund_return=D(1))}
    for key, value in holdings:
        out = expand("acct", key, D(value), "exact", lambda k: Classification("Equity", "Health Care", entity="X")
                     if k == X else None, compositions.get, products=products.get)
        leaves += out.leaves
        assert out.residuals == [] and out.unvalued == []
    return leaves


def test_target_multiples_apply_to_signed_value_without_internal_holdings(products):
    leaves = run(products, [(SEMI, 100), (HC3, 100), (SEMI_INV, 100), (BROAD, 100)])
    got = {leaf.entity: leaf.exposure for leaf in leaves}
    assert got == {"stock:US:SEMI2": D(200), "stock:US:HC3": D(300), "stock:US:SEMIINV": D(-200),
                   "stock:US:BROAD": D(-100)}


def test_same_sector_long_and_inverse_are_not_netted_before_gross(products):
    agg = aggregate(run(products, [(SEMI, 300), (SEMI_INV, 200)]), D(500), True)
    bucket = agg["dimensions"]["industry_group"]["Information Technology > Semiconductors & Equipment"]
    assert (bucket["long"], bucket["short"], bucket["gross"], bucket["net"]) == (D(600), D(400), D(1000), D(200))
    assert agg["totals"]["gross"] / D(500) == 2
    assert agg["dimensions"]["sector"]["Information Technology"]["gross"] == D(1000)


def test_index_and_country_are_separate_views_of_the_same_exposure(products):
    agg = aggregate(run(products, [(SEMI, 100), (BROAD, 50), (MIXED, 100)]), D(250), True)
    sector = agg["dimensions"]["sector"]
    assert sector["Index > US Broad Market"]["short"] == D(50)
    assert sector["Information Technology"]["gross"] == D(280)
    assert agg["dimensions"]["index"]["US Semiconductors"]["gross"] == D(280)
    assert agg["dimensions"]["index"]["index_missing"]["gross"] == D(60)
    assert agg["dimensions"]["country"]["US"]["gross"] == D(330)
    total = agg["totals"]["gross"]
    for dimension in ("sector", "index", "country", "asset_class"):
        assert sum(b["gross"] for b in agg["dimensions"][dimension].values()) == total


def test_covered_call_bond_and_cash_equivalent_products(products):
    agg = aggregate(run(products, [(CC, 100), (BOND, 100), (MMF, 100)]), D(300), True)
    assert agg["dimensions"]["industry_group"]["Information Technology > Semiconductors & Equipment"]["gross"] == D(100)
    assert agg["dimensions"]["sector"]["Fixed Income > long"]["gross"] == D(100)
    assert agg["totals"]["gross"] == D(200) and agg["totals"]["cash_equivalents"] == D(100)
    assert agg["method"] == "product-exposure-v2"


@pytest.mark.parametrize("years, bucket", [("0", "ultra_short"), ("0.25", "ultra_short"), ("0.2501", "short"),
                                           ("3", "short"), ("3.01", "intermediate"), ("10", "intermediate"),
                                           ("10.5", "long")])
def test_maturity_bucket_boundaries(years, bucket):
    assert maturity_bucket(D(years)) == bucket


def test_maturity_bucket_bounds_are_configurable_and_reject_negative():
    assert maturity_bucket(D(2), (D(1), D(2), D(5))) == "short"
    with pytest.raises(ValueError):
        maturity_bucket(D(-1))


@pytest.mark.parametrize("bad", [
    product("A", 'type = "leveraged"\nmultiple = "1"\nsector = "Health Care"'),
    product("A", 'type = "single_sector"\nmultiple = "0"\nsector = "Health Care"'),
    product("A", 'type = "single_sector"\nmultiple = "9"\nsector = "Health Care"'),
    product("A", 'type = "single_sector"\nmultiple = "1"\nindustry = "Pharmaceuticals"'),
    product("A", 'type = "single_sector"\nmultiple = "1"\nsector = "Health"'),
    product("A", 'type = "index"\nmultiple = "1"\nsector = "Health Care"'),
    product("A", 'type = "bond"\nmultiple = "1"\nmaturity = "long"'),
    product("A", 'type = "bond"\nmultiple = "1"\nmaturity_years = "-1"'),
    product("A", 'type = "cash_equivalent"\nmultiple = "1"\ncash_kind = "fund"'),
    product("A", 'type = "single_sector"\nsector = "Health Care"'),
    product("A", 'type = "single_sector"\nmultiple = "1e1000000"\nsector = "Health Care"'),
    product("A", 'type = "single_sector"\nmultiple = "NaN"\nsector = "Health Care"'),
    "[bond_maturity]\nbounds = [\"3\", \"1\", \"10\"]\n",
    product("A", 'type = "single_sector"\nmultiple = "1"\nsector = "Health Care"\nnote = "x"'),
    product("A", 'type = "single_sector"\nmultiple = "1"\nsector = "Health Care"').replace(DOC, "http://example.com/x"),
    product("A", 'type = "single_sector"\nmultiple = "1"\nsector = "Health Care"').replace(
        'document_date = "2026-09-28"\n', ""),
    product("A", 'type = "single_sector"\nmultiple = "1"\nsector = "Health Care"') * 2,
    "[[products]]\n",
])
def test_product_file_validation(tmp_path, bad):
    f = tmp_path / "p.toml"
    f.write_text(bad)
    with pytest.raises(TaxonomyError):
        load_products(TAX, f)


def test_bond_ultra_short_is_cash_equivalent(tmp_path):
    f = tmp_path / "p.toml"
    f.write_text(product("T", 'type = "bond"\nmultiple = "1"\nmaturity_years = "0.2"'))
    cls = load_products(TAX, f)[K("stock", "US", "T")].classification
    assert (cls.asset_class, cls.entity) == ("Cash equivalents", "ultra_short_bond")


def test_value_account_uses_product_and_records_provenance(products):
    from datetime import datetime, timezone
    from portfolio_monitor.exposure.valuation import Market, Quote, value_account
    from portfolio_monitor.models import AccountFetch, FetchStatus, Position
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    fetch = AccountFetch(account_id="acct", status=FetchStatus.OK, requested_at=now, received_at=now,
                         positions=[Position("semi", SEMI, D(10))], cash={"KRW": D(0)})
    held = Composition("issuer_full", (Component(X, "security", D(1), D(1)),), fund_return=D(1))
    result = value_account(fetch, Market({SEMI: Quote(D(100), "KRW", "live")}, {"KRW": D(1)}), lambda k: None,
                           {SEMI: held}.get, products.get)
    assert [(leaf.entity, leaf.exposure) for leaf in result.leaves if leaf.entity != "cash:KRW"] == \
        [("stock:US:SEMI2", D(2000))]
    assert [r.split("#")[0] for r in result.products] == ["stock:US:SEMI2@2026-09-28"] and result.residuals == []


def test_regression_bond_bucket_comes_from_documented_maturity_and_file_bounds(tmp_path):
    f = tmp_path / "p.toml"
    f.write_text('[bond_maturity]\nbounds = ["0.5", "2", "5"]\n'
                 + product("B", 'type = "bond"\nmultiple = "1"\nmaturity_years = "4"'))
    assert load_products(TAX, f)[K("stock", "US", "B")].classification.maturity == "intermediate"


def test_regression_revision_reference_changes_with_any_profile_field(tmp_path):
    f = tmp_path / "p.toml"
    f.write_text(product("S", 'type = "single_sector"\nmultiple = "2"\nsector = "Health Care"'))
    first = load_products(TAX, f)[K("stock", "US", "S")].ref
    f.write_text(product("S", 'type = "single_sector"\nmultiple = "-2"\nsector = "Health Care"'))
    assert load_products(TAX, f)[K("stock", "US", "S")].ref != first


def test_regression_covered_call_on_broad_index_is_approximated(tmp_path):
    f = tmp_path / "p.toml"
    f.write_text(product("C", 'type = "covered_call"\nmultiple = "1"\nindex = "US Broad Market"\ncountry = "US"'))
    items = load_products(TAX, f)
    out = expand("acct", K("stock", "US", "C"), D(100), "exact", lambda k: None, lambda k: None, products=items.get)
    leaf = out.leaves[0]
    assert (leaf.classification.asset_class, leaf.classification.index, leaf.quality) == \
        ("Index", "US Broad Market", "approximated")


def test_regression_stablecoins_are_outside_risk_but_in_cash_composition():
    from portfolio_monitor.exposure.lookthrough import Leaf
    leaves = [Leaf("a", "USDT", Classification("Stablecoins", entity="USDT"), D(500), "exact", ("USDT",)),
              Leaf("a", "X", Classification("Equity", "Health Care", entity="X"), D(300), "exact", ("X",))]
    agg = aggregate(leaves, D(800), True)
    assert agg["totals"]["gross"] == D(300) and agg["totals"]["stablecoins"] == D(500)
    assert "Stablecoins" not in agg["dimensions"]["asset_class"]



def test_regression_collector_keeps_last_good_products_on_invalid_reload(tmp_path):
    from types import SimpleNamespace
    from portfolio_monitor.collector import Collector
    from portfolio_monitor.storage.db import connect, migrate
    from datetime import datetime, timezone
    f = tmp_path / "p.toml"
    valid = product("S", 'type = "single_sector"\nmultiple = "2"\nsector = "Health Care"')
    f.write_text(valid)
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    stub = SimpleNamespace(settings=SimpleNamespace(products=f), taxonomy=TAX, conn=conn, clock=lambda: now)
    assert Collector.product_lookup(stub)(now)(K("stock", "US", "S")).multiple == 2
    import os
    f.write_text(product("S", 'type = "single_sector"\nmultiple = "1e1000000"\nsector = "Health Care"'))
    os.utime(f, ns=(1, 1))
    assert Collector.product_lookup(stub)(now)(K("stock", "US", "S")).multiple == 2
    assert conn.execute("SELECT COUNT(*) FROM alerts WHERE alert_key = 'classification:products' "
                        "AND resolved_at IS NULL").fetchone()[0] == 1
    f.write_text(valid)
    assert Collector.product_lookup(stub)(now)(K("stock", "US", "S")).multiple == 2
    assert conn.execute("SELECT resolved_at FROM alerts WHERE alert_key = 'classification:products'").fetchone()[0]
    assert conn.execute("SELECT COUNT(*) FROM product_versions").fetchone()[0] == 1


def history_db(tmp_path):
    from portfolio_monitor.storage.db import connect, migrate
    conn = connect(tmp_path / "h.db")
    migrate(conn)
    return conn


def test_shared_etf_profile_matches_broker_stock_key_and_scales_once(tmp_path):
    from datetime import datetime, timezone
    from portfolio_monitor.classification.products import ProductLookup, load_products_text, record_products

    now = datetime(2026, 12, 21, tzinfo=timezone.utc)
    db = history_db(tmp_path)
    text = product("SYN", 'type = "single_sector"\nmultiple = "-2"\nsector = "Energy"')
    stock, etf = (K(kind, "US", "SYN") for kind in ("stock", "etf"))
    record_products(db, load_products_text(TAX, text), now)
    record_products(db, load_products_text(TAX, text.replace('kind = "stock"', 'kind = "etf"')), now)
    lookup = ProductLookup(db, now)

    def compose(_):
        raise AssertionError("configured ETF must use product exposure")

    assert lookup(K("stock", "XKRX", "SYN")) is None
    for broker in ("kiwoom", "toss"):
        leaves = expand(broker, stock, D(100), "exact", lambda k: None, compose, products=lookup).leaves
        assert len(leaves) == 1 and leaves[0].exposure == D(-200)
        assert leaves[0].classification.sector == "Energy"
    assert lookup(stock) == lookup(etf) and len(lookup.used) == 2
    db.close()


def test_regression_product_history_resolves_the_revision_known_at_each_cutoff(tmp_path):
    import sqlite3
    from datetime import datetime, timedelta, timezone
    from portfolio_monitor.classification.products import ProductLookup, record_products
    conn = history_db(tmp_path)
    t0 = datetime(2026, 12, 20, tzinfo=timezone.utc)
    f = tmp_path / "p.toml"
    f.write_text(product("S", 'type = "single_sector"\nmultiple = "2"\nsector = "Health Care"'))
    assert record_products(conn, load_products(TAX, f), t0) == 1
    assert record_products(conn, load_products(TAX, f), t0 + timedelta(minutes=1)) == 0
    f.write_text(product("S", 'type = "single_sector"\nmultiple = "-2"\nsector = "Health Care"'))
    record_products(conn, load_products(TAX, f), t0 + timedelta(hours=1))
    f.write_text("")
    record_products(conn, load_products(TAX, f), t0 + timedelta(hours=2))
    key = K("stock", "US", "S")
    assert ProductLookup(conn, t0 - timedelta(seconds=1))(key) is None
    early = ProductLookup(conn, t0 + timedelta(minutes=30))
    assert early(key).multiple == 2 and early.recorded == t0
    assert ProductLookup(conn, t0 + timedelta(hours=1))(key).multiple == -2
    assert ProductLookup(conn, t0 + timedelta(hours=3))(key) is None
    assert conn.execute("SELECT COUNT(*) FROM product_versions").fetchone()[0] == 3
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE product_versions SET digest = 'x'")


def test_regression_snapshot_knowledge_includes_product_revision_time(tmp_path):
    from datetime import datetime, timedelta, timezone
    from portfolio_monitor.classification.products import ProductLookup, load_products_text, record_products
    from portfolio_monitor.config import AccountConfig
    from portfolio_monitor.market.book import QuoteBook
    from portfolio_monitor.models import AccountFetch, FetchStatus, Position
    from portfolio_monitor.snapshot import compute_snapshot
    from portfolio_monitor.storage import repo
    conn = history_db(tmp_path)
    minute = datetime(2026, 12, 20, tzinfo=timezone.utc)
    account = AccountConfig(id="00000000-0000-4000-8000-000000000001", provider="toss", type="brokerage", label="T",
                            secret="synthetic")
    repo.register_account(conn, account, minute)
    fetch = AccountFetch(account_id=account.id, status=FetchStatus.OK, requested_at=minute, received_at=minute,
                         positions=[Position("s", K("stock", "US", "S"), D(10), "KRW", D(100))], cash={"KRW": D(0)})
    repo.record_fetch(conn, fetch, minute, 0, minute + timedelta(seconds=5))
    stock = product("S", 'type = "single_sector"\nmultiple = "2"\nsector = "Health Care"')
    etf = stock.replace('kind = "stock"', 'kind = "etf"').replace('multiple = "2"', 'multiple = "3"')
    record_products(conn, load_products_text(TAX, stock), minute + timedelta(seconds=40))
    record_products(conn, load_products_text(TAX, stock + "\n" + etf), minute + timedelta(seconds=42))
    boundary = minute + timedelta(seconds=30)
    snap = compute_snapshot(conn, [account], QuoteBook(), minute, boundary, minute + timedelta(seconds=44),
                            lambda k: None, timedelta(minutes=2), timedelta(minutes=10),
                            lambda knowledge: ProductLookup(conn, knowledge))
    assert snap.exposures["*"]["totals"]["gross"] == D(2000)
    assert snap.knowledge_used == minute + timedelta(seconds=40)

    switched = minute + timedelta(seconds=45)
    record_products(conn, load_products_text(TAX, etf), switched)
    snap = compute_snapshot(conn, [account], QuoteBook(), minute, boundary, switched,
                            lambda k: None, timedelta(minutes=2), timedelta(minutes=10),
                            lambda knowledge: ProductLookup(conn, knowledge))
    assert snap.exposures["*"]["totals"]["gross"] == D(3000)
    assert ('product', '["stock", "US", "S"]@removed#v3') in snap.inputs
    assert snap.knowledge_used == switched

    removed = minute + timedelta(seconds=55)
    record_products(conn, {}, removed)
    snap = compute_snapshot(conn, [account], QuoteBook(), minute, boundary, removed,
                            lambda k: None, timedelta(minutes=2), timedelta(minutes=10),
                            lambda knowledge: ProductLookup(conn, knowledge))
    assert snap.exposures["*"]["totals"]["gross"] == D(1000)
    assert ('product', '["etf", "US", "S"]@removed#v4') in snap.inputs
    assert snap.knowledge_used == removed


def test_regression_collector_records_history_and_keeps_it_on_invalid_reload(tmp_path):
    import os
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from portfolio_monitor.collector import Collector
    conn = history_db(tmp_path)
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    f = tmp_path / "p.toml"
    f.write_text(product("S", 'type = "single_sector"\nmultiple = "2"\nsector = "Health Care"'))
    stub = SimpleNamespace(settings=SimpleNamespace(products=f), taxonomy=TAX, conn=conn, clock=lambda: now)
    assert Collector.product_lookup(stub)(now)(K("stock", "US", "S")).multiple == 2
    f.write_text(product("S", 'type = "single_sector"\nmultiple = "1e1000000"\nsector = "Health Care"'))
    os.utime(f, ns=(1, 1))
    assert Collector.product_lookup(stub)(now)(K("stock", "US", "S")).multiple == 2
    assert conn.execute("SELECT COUNT(*) FROM product_versions").fetchone()[0] == 1


def test_regression_removal_enters_snapshot_inputs_and_knowledge(tmp_path):
    from datetime import datetime, timedelta, timezone
    from portfolio_monitor.classification.products import ProductLookup, record_products
    from portfolio_monitor.config import AccountConfig
    from portfolio_monitor.market.book import QuoteBook
    from portfolio_monitor.models import AccountFetch, FetchStatus, Position
    from portfolio_monitor.snapshot import compute_snapshot
    from portfolio_monitor.storage import repo
    conn = history_db(tmp_path)
    minute = datetime(2026, 12, 20, tzinfo=timezone.utc)
    account = AccountConfig(id="00000000-0000-4000-8000-000000000001", provider="toss", type="brokerage", label="T",
                            secret="synthetic")
    repo.register_account(conn, account, minute)
    fetch = AccountFetch(account_id=account.id, status=FetchStatus.OK, requested_at=minute, received_at=minute,
                         positions=[Position("s", K("stock", "US", "S"), D(10), "KRW", D(100))], cash={"KRW": D(0)})
    repo.record_fetch(conn, fetch, minute, 0, minute + timedelta(seconds=5))
    f = tmp_path / "p.toml"
    f.write_text(product("S", 'type = "single_sector"\nmultiple = "2"\nsector = "Health Care"'))
    record_products(conn, load_products(TAX, f), minute + timedelta(seconds=10))
    f.write_text("")
    record_products(conn, load_products(TAX, f), minute + timedelta(seconds=50))
    boundary = minute + timedelta(seconds=30)

    def run(knowledge):
        return compute_snapshot(conn, [account], QuoteBook(), minute, boundary, knowledge, lambda k: None,
                                timedelta(minutes=2), timedelta(minutes=10),
                                lambda at: ProductLookup(conn, at))
    before = run(minute + timedelta(seconds=40))
    after = run(minute + timedelta(minutes=5))
    assert before.exposures["*"]["totals"]["gross"] == D(2000)
    assert after.exposures["*"]["totals"]["gross"] == D(1000)
    assert after.knowledge_used >= minute + timedelta(seconds=50)
    assert [r for kind, r in after.inputs if kind == "product"] != [r for kind, r in before.inputs if kind == "product"]
    assert any(kind == "product" and "removed" in r for kind, r in after.inputs)


def test_regression_lookup_orders_by_recorded_time_and_refs_carry_it(tmp_path):
    from datetime import datetime, timedelta, timezone
    from portfolio_monitor.classification.products import ProductLookup, record_products
    from portfolio_monitor.models import iso
    conn = history_db(tmp_path)
    t = datetime(2026, 12, 20, tzinfo=timezone.utc)
    f = tmp_path / "p.toml"
    f.write_text(product("S", 'type = "single_sector"\nmultiple = "3"\nsector = "Health Care"'))
    record_products(conn, load_products(TAX, f), t + timedelta(seconds=2))
    conn.execute("INSERT INTO product_versions (instrument_key, recorded_at, digest, entry) VALUES (?, ?, NULL, NULL)",
                 ('["stock", "US", "S"]', iso(t + timedelta(seconds=1))))
    key = K("stock", "US", "S")
    assert ProductLookup(conn, t + timedelta(seconds=2))(key).multiple == 3
    f.write_text("")
    record_products(conn, load_products(TAX, f), t + timedelta(seconds=3))
    f.write_text(product("S", 'type = "single_sector"\nmultiple = "3"\nsector = "Health Care"'))
    record_products(conn, load_products(TAX, f), t + timedelta(seconds=4))
    first = ProductLookup(conn, t + timedelta(seconds=2))(key).ref
    second = ProductLookup(conn, t + timedelta(seconds=5))(key).ref
    assert first != second


def test_regression_numbers_must_be_quoted_decimals(tmp_path):
    f = tmp_path / "p.toml"
    f.write_text(product("S", 'type = "single_sector"\nmultiple = 1.0000000000000001\nsector = "Health Care"'))
    with pytest.raises(TaxonomyError):
        load_products(TAX, f)


def test_regression_leveraged_bond_keeps_multiple_and_bucket_and_other_bonds_keep_keys(tmp_path):
    from portfolio_monitor.exposure.lookthrough import Leaf
    f = tmp_path / "p.toml"
    f.write_text(product("B", 'type = "bond"\nmultiple = "-3"\nmaturity_years = "20"')
                 + product("U", 'type = "bond"\nmultiple = "2"\nmaturity_years = "0.1"'))
    items = load_products(TAX, f)
    out = expand("acct", K("stock", "US", "B"), D(100), "exact", lambda k: None, lambda k: None, products=items.get)
    assert out.leaves[0].exposure == D(-300)
    assert items[K("stock", "US", "U")].classification.asset_class == "Fixed Income"
    plain = Leaf("a", "SYN", Classification("Fixed Income", entity="SYN"), D(50), "exact", ("SYN",))
    agg = aggregate(out.leaves + [plain], D(1000), True)
    assert "Fixed Income" in agg["dimensions"]["sector"] and "Fixed Income > long" in agg["dimensions"]["sector"]


def test_regression_stored_history_is_used_without_a_file_and_content_changes_are_detected(tmp_path):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    import os
    from portfolio_monitor.collector import Collector
    conn = history_db(tmp_path)
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    f = tmp_path / "p.toml"
    f.write_text(product("S", 'type = "single_sector"\nmultiple = "2"\nsector = "Health Care"'))
    stub = SimpleNamespace(settings=SimpleNamespace(products=f), taxonomy=TAX, conn=conn, clock=lambda: now)
    Collector.product_lookup(stub)
    stat = f.stat()
    f.write_text(product("S", 'type = "single_sector"\nmultiple = "bad"\nsector = "Health Care"'))
    os.utime(f, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    Collector.product_lookup(stub)
    assert conn.execute("SELECT COUNT(*) FROM alerts WHERE alert_key = 'classification:products' "
                        "AND resolved_at IS NULL").fetchone()[0] == 1
    stub.settings.products = None
    assert Collector.product_lookup(stub)(now)(K("stock", "US", "S")).multiple == 2


def test_regression_same_timestamp_revisions_have_unique_references(tmp_path):
    from datetime import datetime, timezone
    from portfolio_monitor.classification.products import ProductLookup, record_products
    conn = history_db(tmp_path)
    t = datetime(2026, 12, 20, tzinfo=timezone.utc)
    key = K("stock", "US", "S")
    f = tmp_path / "p.toml"
    refs = []
    for body in (product("S", 'type = "single_sector"\nmultiple = "2"\nsector = "Health Care"'), "",
                 product("S", 'type = "single_sector"\nmultiple = "2"\nsector = "Health Care"')):
        f.write_text(body)
        record_products(conn, load_products(TAX, f), t)
        lookup = ProductLookup(conn, t)
        lookup(key)
        refs.append(sorted(lookup.used))
    assert refs[0] != refs[2] and refs[1] != refs[2] and all(refs)
    assert ProductLookup(conn, t)(key).multiple == 2


def test_regression_history_does_not_depend_on_the_current_taxonomy(tmp_path):
    from dataclasses import replace
    from datetime import datetime, timezone
    from portfolio_monitor.classification.products import ProductLookup, record_products
    conn = history_db(tmp_path)
    t = datetime(2026, 12, 20, tzinfo=timezone.utc)
    f = tmp_path / "p.toml"
    f.write_text(product("S", 'type = "single_sector"\nmultiple = "2"\nsector = "Health Care"\n'
                              'industry_group = "Pharmaceuticals & Biotechnology"'))
    record_products(conn, load_products(TAX, f), t)
    changed = replace(TAX, paths={k: v for k, v in TAX.paths.items() if v[0] != "Health Care"})
    found = ProductLookup(conn, t)(K("stock", "US", "S"))
    assert found is not None and found.classification.industry_group == "Pharmaceuticals & Biotechnology"


def test_regression_collector_reads_the_product_file_once_per_check(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from pathlib import Path
    from types import SimpleNamespace
    from portfolio_monitor.collector import Collector
    conn = history_db(tmp_path)
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    f = tmp_path / "p.toml"
    contents = [product("S", 'type = "single_sector"\nmultiple = "2"\nsector = "Health Care"'),
                product("S", 'type = "single_sector"\nmultiple = "3"\nsector = "Health Care"')]
    reads = []

    def read_bytes(self):
        reads.append(1)
        return contents[min(len(reads) - 1, 1)].encode()

    def no_open(self, *args, **kwargs):
        raise AssertionError("second read")
    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    monkeypatch.setattr(Path, "open", no_open)
    stub = SimpleNamespace(settings=SimpleNamespace(products=f), taxonomy=TAX, conn=conn, clock=lambda: now)
    assert Collector.product_lookup(stub)(now)(K("stock", "US", "S")).multiple == 2 and len(reads) == 1


def test_regression_cash_equivalent_products_reach_the_cash_composition(tmp_path):
    f = tmp_path / "p.toml"
    f.write_text(product("M", 'type = "cash_equivalent"\nmultiple = "1"\ncash_kind = "mmf"'))
    items = load_products(TAX, f)
    out = expand("acct", K("stock", "US", "M"), D(100), "exact", lambda k: None, lambda k: None, products=items.get)
    agg = aggregate(out.leaves, D(100), True)
    assert agg["totals"]["gross"] == 0 and agg["totals"]["cash_equivalents"] == D(100)
    from portfolio_monitor import api
    import inspect
    assert '"cash_equivalents"' in inspect.getsource(api)
    js = (__import__("pathlib").Path(api.__file__).parent / "web/app.js").read_text()
    assert "cash_equivalents" in js


def test_regression_keys_with_separators_keep_separate_histories(tmp_path):
    from datetime import datetime, timezone
    from portfolio_monitor.classification.products import ProductLookup, record_products
    conn = history_db(tmp_path)
    t = datetime(2026, 12, 20, tzinfo=timezone.utc)
    f = tmp_path / "p.toml"
    f.write_text(product("TEST:ETF", 'type = "single_sector"\nmultiple = "2"\nsector = "Health Care"')
                 + product("ETF", 'type = "single_sector"\nmultiple = "-2"\nsector = "Health Care"')
                 .replace('venue = "US"', 'venue = "US:TEST"'))
    assert record_products(conn, load_products(TAX, f), t) == 2
    lookup = ProductLookup(conn, t)
    assert lookup(K("stock", "US", "TEST:ETF")).multiple == 2 and lookup(K("stock", "US:TEST", "ETF")).multiple == -2


def test_regression_stablecoin_derivatives_stay_in_risk_exposure():
    from datetime import datetime, timezone
    from portfolio_monitor.exposure.valuation import Market, Quote, value_account
    from portfolio_monitor.models import AccountFetch, FetchStatus, Position
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    spec = {"ctVal": "10", "ctMult": "1", "ctValCcy": "USDC", "ctType": "linear", "settleCcy": "USDT",
            "instFamily": "USDC-USDT"}
    swap = Position("pos:u", K("swap", "OKX", "USDC-USDT-SWAP"), D(10), "USDT", D(1),
                    extra={"instType": "SWAP", "spec": spec})
    fetch = AccountFetch(account_id="acct", status=FetchStatus.OK, requested_at=now, received_at=now,
                         positions=[swap], cash={"KRW": D(0)})
    stable = Classification("Stablecoins", entity="USDC")
    result = value_account(fetch, Market({}, {"KRW": D(1), "USDT": D(1)}),
                           lambda k: stable if k == K("asset", "CRYPTO", "USDC") else None, lambda k: None)
    agg = aggregate(result.leaves, D(1000), True)
    assert agg["totals"]["gross"] == D(100) and agg["totals"]["stablecoins"] == 0


def test_regression_entity_keys_with_separators_stay_separate(tmp_path):
    f = tmp_path / "p.toml"
    f.write_text(product("TEST:ETF", 'type = "single_sector"\nmultiple = "2"\nsector = "Health Care"')
                 + product("ETF", 'type = "single_sector"\nmultiple = "-2"\nsector = "Health Care"')
                 .replace('venue = "US"', 'venue = "US:TEST"'))
    items = load_products(TAX, f)
    leaves = []
    for key in (K("stock", "US", "TEST:ETF"), K("stock", "US:TEST", "ETF")):
        leaves += expand("acct", key, D(100), "exact", lambda k: None, lambda k: None, products=items.get).leaves
    entities = aggregate(leaves, D(1000), True)["dimensions"]["entity"]
    assert len(entities) == 2 and sorted(b["net"] for b in entities.values()) == [D(-200), D(200)]


def test_regression_unsupported_derivatives_in_mixed_etfs_are_unvalued_not_cash():
    usdc, fund = K("asset", "CRYPTO", "USDC"), K("stock", "US", "CASHFUND")
    comps = {MIXED: Composition("issuer_full", (Component(X, "security", D("0.9"), D(1)),
                                                Component(usdc, "derivative", D("0.5"), D(1), mtm_weight=D("0.05")),
                                                Component(fund, "derivative", D("0.2"), D(1), mtm_weight=D("0.05"))),
                                fund_return=D(1)),
             fund: Composition("issuer_full", (Component(K("cash", "T", "USD"), "cash", D(1), D(1)),),
                               fund_return=D(1))}

    def classify(k):
        return Classification("Stablecoins", entity="USDC") if k == usdc else \
            Classification("Equity", "Health Care", entity="X") if k == X else None
    out = expand("acct", MIXED, D(1000), "exact", classify, comps.get)
    agg = aggregate(out.leaves, D(1000), True)
    assert agg["totals"]["gross"] == D(900) and agg["totals"]["stablecoins"] == 0 and agg["totals"]["etf_cash"] == 0
    assert len(out.unvalued) == 2


def test_regression_nothing_reached_through_a_mixed_etf_derivative_becomes_cash(tmp_path):
    f = tmp_path / "p.toml"
    f.write_text(product("MMF", 'type = "cash_equivalent"\nmultiple = "1"\ncash_kind = "mmf"'))
    items = load_products(TAX, f)
    usdc, wrapper = K("asset", "CRYPTO", "USDC"), K("stock", "US", "WRAP")
    comps = {MIXED: Composition("issuer_full", (Component(X, "security", D("0.9"), D(1)),
                                                Component(wrapper, "derivative", D("0.2"), D(1), mtm_weight=D("0.05")),
                                                Component(K("stock", "US", "MMF"), "derivative", D("0.2"), D(1),
                                                          mtm_weight=D("0.03")),
                                                Component(K("cash", "FX", "USD"), "derivative", D("0.1"), D(1),
                                                          mtm_weight=D("0.02"))), fund_return=D(1)),
             wrapper: Composition("issuer_full", (Component(usdc, "security", D(1), D(1)),), fund_return=D(1))}

    def classify(k):
        return Classification("Stablecoins", entity="USDC") if k == usdc else \
            Classification("Equity", "Health Care", entity="X") if k == X else None
    out = expand("acct", MIXED, D(1000), "exact", classify, comps.get, products=items.get)
    t = aggregate(out.leaves, D(1000), True)["totals"]
    assert (t["gross"], t["stablecoins"], t["cash_equivalents"]) == (D(900), 0, 0) and len(out.unvalued) == 3


def test_regression_product_entities_use_the_escaped_instrument_key():
    text = "".join(f'[[product]]\nkind = "stock"\nvenue = "{venue}"\nsymbol = "{symbol}"\ndocument = "{DOC}"\n'
                   f'statement = "Synthetic objective."\ndocument_date = "2026-09-28"\n'
                   f'type = "single_sector"\nmultiple = "1"\nsector = "Health Care"\n'
                   for venue, symbol in (("A:B", "C"), ("A", "B:C")))
    loaded = load_products_text(TAX, text)
    entities = {key: p.classification.entity for key, p in loaded.items()}
    assert len(set(entities.values())) == 2
    assert all(entity == symbol(key) for key, entity in entities.items())


def test_regression_products_cannot_override_tokens_or_cash():
    for kind, venue, sym in (("asset", "CRYPTO", "USDC"), ("cash", "BROKER", "KRW")):
        text = (f'[[product]]\nkind = "{kind}"\nvenue = "{venue}"\nsymbol = "{sym}"\ndocument = "{DOC}"\n'
                f'statement = "Synthetic objective."\ndocument_date = "2026-09-28"\n'
                f'type = "index"\nmultiple = "2"\nindex = "US Broad Market"\ncountry = "US"\n')
        with pytest.raises(TaxonomyError):
            load_products_text(TAX, text)
