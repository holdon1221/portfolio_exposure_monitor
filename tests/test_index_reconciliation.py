from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from portfolio_monitor.classification.products import load_products_text, record_products
from portfolio_monitor.classification.taxonomy import load_taxonomy
from portfolio_monitor.exposure.aggregate import DIMENSIONS, aggregate
from portfolio_monitor.exposure.lookthrough import CRYPTO, EQUITY, Classification, Component, Composition, expand
from portfolio_monitor.models import InstrumentKey as K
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


def test_product_and_listed_names_of_one_benchmark_share_a_row(tmp_path):
    text = """[[product]]
kind = "stock"
venue = "US"
symbol = "OTHER"
document = "https://example.com/doc"
document_date = "2026-01-02"
statement = "tracks two times the index"
type = "index"
multiple = "2"
sector = "Health Care"
index = "%s"
"""
    products = load_products_text(load_taxonomy(), text % "S&P Health Care Select Sector Index")
    classes = CLASSES | {FUND: replace(CLASSES[FUND], index="Health Care Select Sector")}
    result = view([("a", FUND, 100), ("b", OTHER, 50)], {}, products.get, classes)
    assert rows(result) == {"Health Care Select Sector": D(200)}
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    now = datetime(2026, 1, 3, tzinfo=timezone.utc)
    assert record_products(conn, products, now) == 1
    assert record_products(conn, load_products_text(load_taxonomy(), text % "Health Care Select Sector"), now) == 0
    assert record_products(conn, load_products_text(load_taxonomy(), text % "SYN Other"), now) == 1
