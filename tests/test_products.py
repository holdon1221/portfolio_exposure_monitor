from decimal import Decimal as D

import pytest

from portfolio_monitor.classification.products import load_products, maturity_bucket
from portfolio_monitor.classification.taxonomy import TaxonomyError, load_taxonomy
from portfolio_monitor.exposure.aggregate import aggregate
from portfolio_monitor.exposure.lookthrough import Classification, Component, Composition, expand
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
    assert agg["dimensions"]["index"]["unassigned"]["gross"] == D(60)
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
    product("A", 'type = "bond"\nmultiple = "2"\nmaturity_years = "15"'),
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
    assert load_products(TAX, f)[K("stock", "US", "B")].classification.entity == "intermediate"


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


def test_regression_product_lookup_ignores_revisions_after_knowledge(products):
    from datetime import datetime, timedelta, timezone
    from portfolio_monitor.snapshot import products_at
    at = datetime(2026, 12, 20, tzinfo=timezone.utc)
    lookup = products_at({SEMI: products[SEMI]}, {SEMI: at})
    assert lookup(at)(SEMI) is products[SEMI] and lookup(at - timedelta(seconds=1))(SEMI) is None


def test_regression_collector_keeps_last_good_products_on_invalid_reload(tmp_path):
    from types import SimpleNamespace
    from portfolio_monitor.collector import Collector
    from portfolio_monitor.storage.db import connect, migrate
    from datetime import datetime, timezone
    f = tmp_path / "p.toml"
    f.write_text(product("S", 'type = "single_sector"\nmultiple = "2"\nsector = "Health Care"'))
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
