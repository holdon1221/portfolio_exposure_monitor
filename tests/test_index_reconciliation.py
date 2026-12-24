import json
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from portfolio_monitor.classification.etf_names import benchmark
from portfolio_monitor.classification.products import ProductLookup, load_products_text, record_products
from portfolio_monitor.classification.taxonomy import load_taxonomy
from portfolio_monitor.etf.versions import Composer
from portfolio_monitor.exposure.aggregate import DIMENSIONS, aggregate
from portfolio_monitor.exposure.lookthrough import CRYPTO, EQUITY, Classification, Component, Composition, expand
from portfolio_monitor.exposure.valuation import Market
from portfolio_monitor.models import InstrumentKey as K
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate

FUND, OTHER, ACTIVE, PLAIN, NESTED = (K("stock", "US", s) for s in ("FUND", "OTHER", "ACTV", "PLAIN", "NEST"))
A, B, COIN = K("stock", "US", "AAA"), K("stock", "US", "BBB"), K("asset", "CRYPTO", "COIN")
CASH = K("cash", "ETF", "USD")
CLASSES = {A: Classification(EQUITY, "Health Care"), B: Classification(EQUITY, "Financials"),
           COIN: Classification(CRYPTO, entity="COIN"),
           FUND: Classification(EQUITY, fund=True, index="SYN Index", multiple=D(1)),
           ACTIVE: Classification(EQUITY, fund=True, active=True, multiple=D(1)),
           PLAIN: Classification(EQUITY, fund=True, multiple=D(1))}
HELD = Composition("issuer_full", (Component(A, "equity", D("0.6")), Component(B, "equity", D("0.3")),
                                   Component(CASH, "cash", D("0.1"))))


def view(positions, holdings, products=None, classes=CLASSES):
    leaves = [leaf for account, key, value in positions for leaf in
              expand(account, key, D(value), "exact", classes.get, holdings.get, products=products).leaves]
    return aggregate(leaves, D(1000), True)


def rows(result):
    return {k: b["net"] for k, b in result["dimensions"]["index"].items()}


@pytest.mark.parametrize("holdings, risk", [({}, 300), ({FUND: HELD}, 270)])
def test_a_fund_index_row_equals_its_risk_exposure_across_accounts(holdings, risk):
    result = view([("a", FUND, 200), ("b", FUND, 100)], holdings)
    assert rows(result) == {"SYN Index": D(risk)} and result["totals"]["gross"] == D(risk)


def test_look_through_changes_only_the_index_view():
    bare = CLASSES | {FUND: replace(CLASSES[FUND], index=None)}
    tagged, plain = (view([("a", FUND, 100)], {FUND: HELD}, classes=c) for c in (CLASSES, bare))
    assert rows(plain) == {"index_missing": D(90)}
    for result in (tagged, plain):
        result["dimensions"].pop("index")
    assert tagged == plain and tagged["dimensions"]["sector"]["Health Care"]["net"] == D(60)


def test_holdings_index_is_used_when_the_listing_has_none_and_incomplete_parts_stay_with_the_fund():
    partial = Composition("partial", (Component(A, "equity", D("0.4")),), coverage=D("0.4"), index="SYN Registry")
    assert rows(view([("a", OTHER, 100)], {OTHER: partial})) == {"SYN Registry": D(100)}


def test_the_outermost_index_wins_and_an_active_fund_keeps_the_index_of_a_held_fund():
    nest = Composition("issuer_full", (Component(FUND, "etf", D("0.5")), Component(A, "equity", D("0.5"))))
    indexed = replace(nest, index="SYN Outer")
    assert rows(view([("a", NESTED, 100)], {NESTED: indexed, FUND: HELD})) == {"SYN Outer": D(95)}
    active = CLASSES | {NESTED: CLASSES[ACTIVE]}
    assert rows(view([("a", NESTED, 100)], {NESTED: nest, FUND: HELD}, classes=active)) == {
        "SYN Index": D(45), "no_index": D(50)}


def test_assets_without_an_index_are_separate_from_missing_evidence():
    result = view([("a", A, 10), ("a", COIN, 5), ("a", ACTIVE, 7), ("a", PLAIN, 3), ("a", OTHER, 2)], {})
    assert rows(result) == {"no_index": D(22), "index_missing": D(5)}
    assert all(sum(b["gross"] for b in result["dimensions"][d].values()) == D(27) for d in DIMENSIONS)


def product_lookup(path, *entries):
    text = "".join(f"""[[product]]
kind = "stock"
venue = "US"
symbol = "OTHER"
document = "https://example.com/doc"
document_date = "2026-01-02"
statement = "tracks the index"
{entry}
""" for entry in entries)
    conn = connect(path)
    migrate(conn)
    now = datetime(2026, 1, 3, tzinfo=timezone.utc)
    products = load_products_text(load_taxonomy(), text)
    assert (record_products(conn, products, now), record_products(conn, products, now)) == (1, 0)
    stored = json.loads(conn.execute("SELECT entry FROM product_versions").fetchone()[0])["classification"]
    assert not {"active", "named"} & set(stored)
    return ProductLookup(conn, now)


SECTOR = 'type = "single_sector"\nmultiple = "2"\nsector = "Health Care"\n'


def test_product_and_listed_names_of_one_benchmark_share_a_row(tmp_path):
    products = product_lookup(tmp_path / "t.db", SECTOR + 'index = "S&P Health Care Select Sector Index"')
    classes = CLASSES | {FUND: replace(CLASSES[FUND], index="Health Care Select Sector")}
    result = view([("a", FUND, 100), ("b", OTHER, 50)], {}, products, classes)
    assert rows(result) == {"Health Care Select Sector": D(200)}


def test_a_broad_product_keeps_its_written_name_outside_the_index_view(tmp_path):
    products = product_lookup(tmp_path / "t.db", 'type = "index"\nmultiple = "1"\nindex = "S&P 500 Index"')
    result = view([("a", OTHER, 100)], {}, products)
    assert rows(result) == {"S&P 500": D(100)} and set(result["dimensions"]["sector"]) == {"Index > S&P 500 Index"}


def test_a_bond_product_keeps_its_index(tmp_path):
    products = product_lookup(tmp_path / "t.db", 'type = "bond"\nmultiple = "1"\nmaturity_years = "8"\n'
                                                 'index = "KIS 국고채 10년 지수"')
    result = view([("a", OTHER, 100)], {}, products)
    assert rows(result) == {"KIS 국고채 10년": D(100)}
    assert result["dimensions"]["sector"]["Fixed Income > intermediate"]["net"] == D(100)


def test_a_bond_product_stored_without_its_index_is_completed_once(tmp_path):
    text = """[[product]]
kind = "stock"
venue = "US"
symbol = "OTHER"
document = "https://example.com/doc"
document_date = "2026-01-02"
statement = "tracks the index"
type = "bond"
multiple = "1"
maturity_years = "8"
index = "KIS 국고채 10년"
"""
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    products, now = load_products_text(load_taxonomy(), text), datetime(2026, 1, 3, tzinfo=timezone.utc)
    current = products[OTHER]
    before = json.loads(current.entry)
    before["classification"]["index"] = None
    record_products(conn, {OTHER: replace(current, entry=json.dumps(before, sort_keys=True))}, now)
    assert ProductLookup(conn, now)(OTHER).classification.index is None
    later = datetime(2026, 1, 4, tzinfo=timezone.utc)
    assert [record_products(conn, products, later) for _ in range(2)] == [1, 0]
    assert rows(view([("a", OTHER, 100)], {}, ProductLookup(conn, later))) == {"KIS 국고채 10년": D(100)}
    assert [record_products(conn, {}, later) for _ in range(2)] == [1, 0]


def test_the_index_of_a_product_precedes_the_listed_one(tmp_path):
    products = product_lookup(tmp_path / "t.db", SECTOR + 'index = "SYN Product"')
    assert rows(view([("a", OTHER, 50)], {}, products, CLASSES | {OTHER: CLASSES[FUND]})) == {"SYN Product": D(100)}


@pytest.mark.parametrize("listed, row", [(CLASSES[FUND], "SYN Index"), (CLASSES[ACTIVE], "no_index"),
                                         (CLASSES[PLAIN], "index_missing"), (None, "index_missing")])
def test_a_product_without_an_index_takes_the_listed_one(tmp_path, listed, row):
    products = product_lookup(tmp_path / "t.db", SECTOR)
    result = view([("a", OTHER, 50)], {}, products, CLASSES | {OTHER: listed})
    assert rows(result) == {row: D(100)} and result["dimensions"]["sector"]["Health Care"]["net"] == D(100)


def test_only_the_leaves_of_the_indexed_fund_are_tagged():
    nest = Composition("issuer_full", (Component(A, "equity", D("0.5")), Component(FUND, "etf", D("0.5"))))
    assert rows(view([("a", NESTED, 100)], {NESTED: nest, FUND: HELD})) == {
        "index_missing": D(50), "SYN Index": D(45)}


def test_an_active_fund_does_not_take_its_comparison_index():
    held = replace(HELD, index="SYN Comparison")
    assert rows(view([("a", ACTIVE, 100)], {ACTIVE: held})) == {"no_index": D(90)}


def test_the_registry_index_reaches_the_composition(tmp_path):
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    now = datetime(2026, 1, 3, tzinfo=timezone.utc)
    fund = repo.instrument_id(conn, FUND, now)
    conn.execute("""INSERT INTO etf_versions (etf_id, as_of_date, effective_at, effective_basis, retrieved_at, recorded_at,
                    source_kind, sha256, completeness, coverage, is_correction, origin, index_id, parser_revision)
                    VALUES (?, '2026-01-02', ?, 'source', ?, ?, 'issuer_full', 'x', 'complete', '1', 0, 'import',
                    'S&P 500 Index', 1)""", (fund, *["2026-01-02T00:00:00.000000Z"] * 3))
    assert Composer(conn, Market({}, {}), now, now, lambda version: False)(FUND).index == "S&P 500"


def test_an_index_name_of_only_generic_words_is_kept():
    assert (benchmark("Total Return Index"), benchmark(None)) == ("Total Return Index", None)
