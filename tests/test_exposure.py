from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from portfolio_monitor.exposure.aggregate import aggregate, categories
from portfolio_monitor.exposure.lookthrough import (
    CRYPTO,
    EQUITY,
    STABLECOINS,
    CASH,
    CASH_EQUIVALENT,
    INDEX,
    Classification,
    Component,
    Composition,
    Leaf,
    expand,
)
from portfolio_monitor.exposure.valuation import Market, Quote, value_account
from portfolio_monitor.models import AccountFetch, CashQuality, FetchStatus, InstrumentKey, NavQuality, Position

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
ACC = "acct-1"
K = InstrumentKey
SEMI_K, SW_K, NET_K, HC_K = (K("basket", "TEST", s) for s in ("SEMI", "SW", "NET", "HC"))
QQQ, SMH, USD_ETF, RXL = (K("stock", "US", s) for s in ("QQQ", "SMH", "USD", "RXL"))
ETH, BTC, USDT = K("asset", "CRYPTO", "ETH"), K("asset", "CRYPTO", "BTC"), K("asset", "CRYPTO", "USDT")

CLASSES = {
    SEMI_K: Classification(EQUITY, "Information Technology", "Semiconductors & Equipment", "Semiconductors & Equipment",
                           "Semiconductors", "semis"),
    SW_K: Classification(EQUITY, "Information Technology", "Software & Services", "Software", "Application Software",
                         "software"),
    NET_K: Classification(EQUITY, "Communication Services", "Media & Entertainment", "Interactive Media",
                          "Interactive Media", "internet"),
    HC_K: Classification(EQUITY, "Health Care", "Pharma & Biotech", "Pharmaceuticals", "Pharmaceuticals", "pharma"),
    ETH: Classification(CRYPTO, entity="ETH"),
    BTC: Classification(CRYPTO, entity="BTC"),
    USDT: Classification(STABLECOINS, entity="USDT"),
}
ONE = D(1)
COMPOSITIONS = {
    QQQ: Composition("partial", (Component(SEMI_K, "security", D("0.25"), ONE), Component(SW_K, "security", D("0.30"), ONE),
                                 Component(NET_K, "security", D("0.20"), ONE)), coverage=D("0.75"), fund_return=ONE),
    SMH: Composition("issuer_full", (Component(SEMI_K, "security", ONE, ONE),), fund_return=ONE),
    USD_ETF: Composition("index_proxy", (Component(SEMI_K, "security", ONE, ONE),), multiple=D(2)),
    RXL: Composition("index_proxy", (Component(HC_K, "security", ONE, ONE),), multiple=D(2)),
}


def classify(key):
    return CLASSES.get(key)


def compose(key):
    return COMPOSITIONS.get(key)


def eth_swap(qty, key="pos:eth", notional="2000"):
    spec = {"ctVal": "0.1", "ctMult": "1", "ctValCcy": "ETH", "ctType": "linear", "settleCcy": "USDT",
            "instFamily": "ETH-USDT"}
    return Position(key, K("swap", "OKX", "ETH-USDT-SWAP"), D(qty), "USDT", D(4000),
                    extra={"instType": "SWAP", "spec": spec, "notionalUsd": notional})


def fetch(positions, cash=None, equity=None, liabilities=None, detail=None):
    return AccountFetch(account_id=ACC, status=FetchStatus.OK, requested_at=NOW, received_at=NOW,
                        cash=cash or {}, cash_quality=CashQuality.EXACT, liabilities=liabilities or {},
                        equity_reported=equity, nav_quality=NavQuality.EXACT, positions=positions,
                        detail=detail or {})


def market(**extra_prices):
    prices = {QQQ: Quote(D(1_000_000), "KRW", "live"), SMH: Quote(D(1_000_000), "KRW", "live"),
              USD_ETF: Quote(D(1_000_000), "KRW", "live"), RXL: Quote(D(1_000_000), "KRW", "live")}
    prices.update(extra_prices)
    return Market(prices, {"KRW": ONE, "USDT": D(1500), "USD": D(1400)})


NAV_60M = D(60_000_000)


def prd_example():
    positions = [Position("QQQ", QQQ, D(10)), Position("SMH", SMH, D(5)), Position("USD", USD_ETF, D(5)),
                 Position("RXL", RXL, D(5)), eth_swap("-5")]
    return value_account(fetch(positions), market(), classify, compose)


def by_label(buckets):
    return {b["label"]: b for b in buckets.values()}


def test_prd_section6_example_exact():
    result = prd_example()
    assert result.unvalued == [] and result.flags == []
    agg = aggregate(result.leaves, NAV_60M, True)
    sub = by_label(agg["dimensions"]["sub_industry"])
    assert sub["Semiconductors"]["long"] == D(17_500_000)
    assert sub["Pharmaceuticals"]["long"] == D(10_000_000)
    assert sub["Application Software"]["long"] == D(3_000_000)
    assert sub["Interactive Media"]["long"] == D(2_000_000)
    assert sub["Unknown data"]["long"] == D(2_500_000)
    assert sub["Cryptocurrency"]["short"] == D(3_000_000) and sub["Cryptocurrency"]["net"] == D(-3_000_000)
    assert agg["dimensions"]["sector"]["Health Care"]["gross"] == D(10_000_000)
    assert agg["dimensions"]["sector"]["Information Technology"]["gross"] == D(20_500_000)
    t = agg["totals"]
    assert (t["long"], t["short"], t["gross"], t["net"]) == (D(35_000_000), D(3_000_000), D(38_000_000),
                                                             D(32_000_000))
    assert round(t["gross_pct"], 3) == D("63.333") and round(t["net_pct"], 3) == D("53.333")
    assert t["cash"] == 0 and "Cash" not in agg["dimensions"]["asset_class"]
    cov = agg["coverage"]
    assert (cov["total_abs"], cov["unknown_abs"], cov["classified_abs"]) == (D(38_000_000), D(2_500_000),
                                                                             D(35_500_000))
    assert result.residuals == []


def test_leverage_multiple_applied_once():
    result = prd_example()
    usd_leaves = [leaf for leaf in result.leaves if leaf.path[0] == "stock:US:USD"]
    assert sum(leaf.exposure for leaf in usd_leaves) == D(10_000_000)
    assert all(leaf.quality == "approximated" for leaf in usd_leaves)


def test_ratios_undefined_when_nav_partial_or_nonpositive():
    result = prd_example()
    partial = aggregate(result.leaves, NAV_60M, False)
    assert partial["totals"]["gross_pct"] is None and partial["coverage"]["partial"] is True
    assert round(partial["dimensions"]["sector"]["Health Care"]["gross_pct_of_known"], 3) == D("16.667")
    assert aggregate(result.leaves, D(0), True)["totals"]["net_pct"] is None
    assert aggregate(result.leaves, D(-5), True)["totals"]["gross_pct"] is None


def test_inverse_contract_and_notional_check():
    spec = {"ctVal": "100", "ctMult": "1", "ctValCcy": "USD", "ctType": "inverse", "settleCcy": "BTC",
            "instFamily": "BTC-USD"}
    inv = Position("pos:inv", K("swap", "OKX", "BTC-USD-SWAP"), D(7), "BTC", D(100_000),
                   extra={"instType": "SWAP", "spec": spec, "notionalUsd": "700"})
    result = value_account(fetch([inv]), market(), classify, compose)
    assert [(leaf.entity, leaf.exposure, leaf.quality) for leaf in result.leaves] == [("BTC", D(980_000), "exact")]
    assert result.flags == []
    bad = Position("pos:inv", inv.instrument, D(7), "BTC", D(100_000), extra=dict(inv.extra, notionalUsd="800"))
    result = value_account(fetch([bad]), market(), classify, compose)
    assert result.leaves[0].quality == "estimated" and result.flags == ["notional_mismatch:pos:inv"]


def test_hedge_mode_legs_keep_signs():
    result = value_account(fetch([eth_swap("5", "pos:long", "2142.86"), eth_swap("-2", "pos:short", "857.14")]),
                           market(), classify, compose)
    agg = aggregate(result.leaves, None, False)
    eth = agg["dimensions"]["entity"]["ETH"]
    assert (eth["long"], eth["short"], eth["net"], eth["gross"]) == (D(3_000_000), D(1_200_000), D(1_800_000),
                                                                      D(4_200_000))


def test_direct_options_are_listed_but_exposure_is_unvalued():
    opt = Position("pos:opt", K("option", "OKX", "BTC-USD-261225-120000-C"), D(-1), "BTC", D("0.01"),
                   extra={"instType": "OPTION", "spec": {}, "deltaBS": "-600", "deltaPA": "-0.004"})
    m = market()
    m.prices[BTC] = Quote(D(100_000), "USDT", "live")
    result = value_account(fetch([opt]), m, classify, compose)
    assert result.leaves == [] and result.unvalued == ["pos:opt"]
    assert result.flags == ["unsupported_product:pos:opt"]
    assert result.derivatives[0]["type"] == "OPTION" and result.derivatives[0]["notional_krw"] is None


def test_missing_contract_spec_is_unvalued_not_zero():
    pos = Position("pos:x", K("swap", "OKX", "BTC-USDT-SWAP"), D(1), "USDT", D(100_000),
                   extra={"instType": "SWAP", "spec": {"unavailable": "missing_contract_spec"}})
    result = value_account(fetch([pos]), market(), classify, compose)
    assert result.leaves == [] and result.unvalued == ["pos:x"] and result.flags == ["missing_contract_spec:pos:x"]


def test_margin_legs_are_not_double_counted():
    leg = Position("pos:m", K("margin", "OKX", "BTC-USDT"), D("0.1"), "BTC", D(100_000),
                   extra={"instType": "MARGIN", "balance_reflected": True})
    result = value_account(fetch([leg]), market(), classify, compose)
    assert result.leaves == [] and result.unvalued == []


X, Y, A, B = K("stock", "XKRX", "000001"), K("stock", "XKRX", "000002"), K("etf", "T", "A"), K("etf", "T", "B")
CX = Classification(EQUITY, "Industrials", "Capital Goods", "Machinery", "Industrial Machinery", "X Corp")
CY = Classification(EQUITY, "Energy", "Energy", "Oil & Gas", "Integrated Oil", "Y Corp")


def run_expand(compositions, value=D(1000), key=A):
    return expand(ACC, key, value, "exact", {X: CX, Y: CY}.get, compositions.get)


def test_etf_of_etf_scales_to_holding():
    comps = {A: Composition("issuer_full", (Component(B, "security", D("0.5"), ONE), Component(X, "security", D("0.5"), ONE)),
                            fund_return=ONE),
             B: Composition("issuer_full", (Component(Y, "security", ONE, ONE),), fund_return=ONE)}
    out = run_expand(comps)
    assert sorted((leaf.entity, leaf.exposure) for leaf in out.leaves) == [("X Corp", D(500)), ("Y Corp", D(500))]
    assert out.residuals == []


def test_cycle_goes_to_unknown():
    comps = {A: Composition("issuer_full", (Component(B, "security", ONE, ONE),), fund_return=ONE),
             B: Composition("issuer_full", (Component(A, "security", ONE, ONE),), fund_return=ONE)}
    out = run_expand(comps)
    assert [(leaf.classification.asset_class, leaf.reason, leaf.exposure) for leaf in out.leaves] == [
        ("Unknown data", "cycle", D(1000))]


def test_partial_file_keeps_uncovered_and_residual_outside_exposure():
    comps = {A: Composition("partial", (Component(X, "security", D("0.6"), D("1.2")),), coverage=D("0.6"),
                            fund_return=D("1.5"))}
    out = run_expand(comps)
    equity = [leaf for leaf in out.leaves if leaf.classification.asset_class == EQUITY]
    assert [(leaf.entity, leaf.exposure, leaf.quality) for leaf in equity] == [("X Corp", D(480), "estimated")]
    unknown = [leaf for leaf in out.leaves if leaf.reason == "holdings_incomplete"]
    assert [leaf.exposure for leaf in unknown] == [D(400)]
    assert out.residuals == [(("etf:T:A",), D(120))]
    assert sum(leaf.exposure for leaf in out.leaves) == D(880)


def test_coverage_above_one_never_reverses_sign():
    comps = {A: Composition("partial", (Component(X, "security", D("1.001"), ONE),), coverage=D("1.001"),
                            fund_return=ONE)}
    out = run_expand(comps)
    assert not [leaf for leaf in out.leaves if leaf.reason == "holdings_incomplete"]


def test_swap_book_counts_notional_not_collateral():
    comps = {A: Composition("issuer_full", (Component(X, "security", D("0.45"), ONE),
                                            Component(X, "derivative", D("1.55"), ONE, mtm_weight=D("0.05")),
                                            Component(K("cash", "T", "USD"), "cash", D("0.5"), ONE)),
                            fund_return=ONE, multiple=D(2))}
    out = run_expand(comps)
    agg = aggregate(out.leaves, D(1000), True)
    assert agg["dimensions"]["entity"]["X Corp"]["long"] == D(2000)
    assert agg["totals"]["gross"] == D(2000) and agg["totals"]["etf_cash"] == D(500)
    assert out.residuals == []


def test_corporate_action_component_uses_asof_weight():
    comps = {A: Composition("issuer_full", (Component(X, "security", ONE, D(10), corporate_action=True),),
                            fund_return=D("1.25"))}
    out = run_expand(comps)
    assert out.leaves[0].exposure == D(800) and out.leaves[0].quality == "estimated"


def test_per_share_lookthrough_is_exact():
    comps = {A: Composition("issuer_full", (Component(X, "security", D("0.9"), D("1.1"), quantity=D(2000),
                                                      price_krw=D(50)),), shares_outstanding=D(1000),
                            fund_return=ONE)}
    out = expand(ACC, A, D(1100), "exact", {X: CX}.get, comps.get, shares=D(10))
    assert [(leaf.entity, leaf.exposure, leaf.quality) for leaf in out.leaves] == [("X Corp", D(1000), "exact")]
    assert out.residuals == [(("etf:T:A",), D(100))]


def test_inverse_approximation_uncovered_follows_parent_sign():
    comps = {A: Composition("index_proxy", (Component(X, "security", D("0.75"), ONE),), coverage=D("0.75"),
                            multiple=D(-2))}
    out = run_expand(comps)
    assert [(leaf.entity, leaf.exposure) for leaf in out.leaves if leaf.reason is None] == [("X Corp", D(-1500))]
    assert [leaf.exposure for leaf in out.leaves if leaf.reason == "holdings_incomplete"] == [D(250)]
    assert out.residuals == []


def test_fund_without_holdings_is_unknown():
    fund = Classification("Unknown data", entity="Some ETF", fund=True, multiple=ONE)
    out = expand(ACC, A, D(100), "exact", {A: fund}.get, {}.get)
    assert [(leaf.classification.asset_class, leaf.reason) for leaf in out.leaves] == [("Unknown data",
                                                                                       "holdings_missing")]


def test_fund_without_a_multiple_is_unvalued_not_long():
    fund = Classification("Fixed Income", entity="Some ETF", fund=True)
    out = expand(ACC, A, D(100), "exact", {A: fund}.get, {}.get)
    assert out.leaves == [] and len(out.unvalued) == 1
    result = aggregate(out.leaves, D(100), True, out.unvalued)
    assert not result["exposure_complete"] and result["coverage"]["unvalued_positions"] == 1


def test_weakest_quality_survives_recursion():
    comps = {A: Composition("index_proxy", (Component(B, "security", ONE, ONE),), multiple=D(2)),
             B: Composition("issuer_full", (Component(X, "security", ONE, ONE),), fund_return=ONE)}
    out = run_expand(comps)
    assert [(leaf.exposure, leaf.quality) for leaf in out.leaves] == [(D(2000), "approximated")]


def test_same_named_groups_stay_separate():
    s1 = Classification(EQUITY, "Industrials", "Services", entity="a")
    s2 = Classification(EQUITY, "Communication Services", "Services", entity="b")
    leaves = expand(ACC, X, D(10), "exact", {X: s1}.get, {}.get).leaves + \
        expand(ACC, Y, D(20), "exact", {Y: s2}.get, {}.get).leaves
    groups = aggregate(leaves, D(30), True)["dimensions"]["industry_group"]
    assert {k: b["gross"] for k, b in groups.items()} == {"Industrials > Services": D(10),
                                                         "Communication Services > Services": D(20)}


def test_notional_check_ignores_the_korean_stablecoin_premium():
    swap = eth_swap("-1")
    m = market()
    for reported, flagged in (("400", False), ("401.9", False), ("428.57", True), ("397", True)):
        pos = Position(swap.position_key, swap.instrument, D(-1), "USDT", D(4000),
                       extra=dict(swap.extra, notionalUsd=reported))
        result = value_account(fetch([pos]), m, classify, compose)
        assert result.leaves[0].exposure == D(-600_000)
        assert bool(result.flags) is flagged


def test_notional_check_catches_a_wrong_contract_size_or_price_at_any_premium():
    for usdt in (D(1300), D(1400), D(1500)):
        m = Market({}, {"KRW": ONE, "USD": D(1400), "USDT": usdt})
        good = eth_swap("5")
        result = value_account(fetch([good]), m, classify, compose)
        assert result.flags == [] and result.leaves[0].quality == "exact" and result.leaves[0].exposure == 2000 * usdt
        for bad in (replace(good, price=D(4040)),
                    replace(good, extra=dict(good.extra, spec=dict(good.extra["spec"], ctVal="0.01")))):
            result = value_account(fetch([bad]), m, classify, compose)
            assert result.flags == ["notional_mismatch:pos:eth"] and result.leaves[0].quality == "estimated"


def test_notional_check_converts_other_settlement_currencies_through_krw():
    good = eth_swap("5", notional="2200")
    euro = replace(good, currency="EUR", extra=dict(good.extra, spec=dict(good.extra["spec"], settleCcy="EUR")))
    m = Market({}, {"KRW": ONE, "USD": D(1400), "EUR": D(1540)})
    assert value_account(fetch([euro]), m, classify, compose).flags == []
    wrong = replace(euro, extra=dict(euro.extra, notionalUsd="2000"))
    assert value_account(fetch([wrong]), m, classify, compose).flags == ["notional_mismatch:pos:eth"]


def test_okx_upl_legs_count_in_nav_not_risk():
    principal = Position("trading:USDT", USDT, D(100), "USDT", extra={"wallet": "trading"})
    upl = Position("trading_upl:USDT", USDT, D(10), "USDT", extra={"wallet": "trading_upl"})
    result = value_account(fetch([principal, upl], equity={"USDT": D(110)}), Market({}, {"USDT": D(1500)}),
                           classify, compose)
    assert result.nav_krw == D(165_000)
    assert [leaf.exposure for leaf in result.leaves] == [D(150_000)]


def test_failed_fetch_has_no_nav():
    failed = AccountFetch(account_id=ACC, status=FetchStatus.TIMEOUT, requested_at=NOW)
    result = value_account(failed, market(), classify, compose)
    assert result.nav_krw is None and result.nav_quality == "missing" and result.leaves == []


def test_remainder_uses_provider_values_not_revaluation():
    pos = Position("x", X, D(10), "KRW", D(800), D(8000), extra={"value_krw": "8000"})
    result = value_account(fetch([pos], equity={"KRW": D(8000)}), Market({X: Quote(D(1000), "KRW", "live")},
                                                                         {"KRW": ONE}), {X: CX}.get, compose)
    assert [leaf.reason for leaf in result.leaves] == [None]
    assert result.leaves[0].exposure == D(10_000)


def test_valuation_falls_back_when_quantity_or_fx_missing():
    scraped = Position("cma", K("unresolved", "SCRAPED", "h"), D(0), "KRW", None, D(5000),
                       extra={"quantity_reported": False, "value_krw": "5000"})
    result = value_account(fetch([scraped]), Market({scraped.instrument: Quote(D(1), "KRW", "live")}, {"KRW": ONE}),
                           classify, compose)
    assert result.leaves[0].exposure == D(5000)
    foreign = Position("f", X, D(2), "KRW", D(100))
    result = value_account(fetch([foreign]), Market({X: Quote(D(1), "JPY", "live")}, {"KRW": ONE}), {X: CX}.get,
                           compose)
    assert result.leaves[0].exposure == D(200)


def test_cash_and_stablecoins_are_outside_risk_exposure():
    usdt = Position("trading:USDT", USDT, D(1000), "USDT")
    result = value_account(fetch([usdt], cash={"KRW": D(5_000_000)}), Market({}, {"KRW": ONE, "USDT": D(1500)}),
                           classify, compose)
    agg = aggregate(result.leaves, result.nav_krw, True)
    assert result.nav_krw == D(6_500_000)
    assert agg["totals"]["gross"] == 0 and agg["totals"]["stablecoins"] == D(1_500_000)
    assert agg["totals"]["cash"] == D(5_000_000) and agg["cash_and_equivalents"] == D(6_500_000)
    assert agg["dimensions"]["asset_class"] == {} and agg["effective_leverage"] == 0


def test_unpriced_position_is_unvalued_and_nav_unknown():
    mystery = Position("unresolved:x", K("unresolved", "SCRAPED", "abc"), D(1))
    result = value_account(fetch([mystery], cash={"KRW": D(100)}), Market({}, {"KRW": ONE}), classify, compose)
    assert result.unvalued == ["unresolved:x"] and result.nav_krw is None


def test_unclassified_instrument_is_unknown_not_other():
    z = K("stock", "XKRX", "999999")
    result = value_account(fetch([Position("z", z, D(2), "KRW", D(50))]), Market({}, {"KRW": ONE}), classify,
                           compose)
    assert [(leaf.classification.asset_class, leaf.reason, leaf.exposure) for leaf in result.leaves] == [
        ("Unknown data", "unclassified", D(100))]


def test_liabilities_fiat_cash_and_crypto_short():
    okx = fetch([], cash={"KRW": D(1000)}, liabilities={"KRW": D(300), "ETH": D("0.5")})
    okx.detail["crypto_exchange"] = True
    result = value_account(okx, Market({}, {"KRW": ONE, "ETH": D(6_000_000)}), classify, compose)
    agg = aggregate(result.leaves, result.nav_krw, True)
    assert agg["totals"]["cash"] == D(700)
    assert agg["dimensions"]["entity"]["ETH"]["short"] == D(3_000_000)
    assert result.nav_krw == D(1000) - D(300) - D(3_000_000)


def test_unitemized_remainder_becomes_unknown():
    stock = Position("x", X, D(10), "KRW", D(9_000_000))
    result = value_account(fetch([stock], equity={"KRW": D(100_000_000)}), Market({}, {"KRW": ONE}),
                           {X: CX}.get, compose)
    assert result.flags == ["remainder_from_revaluation"]
    unknown = [leaf for leaf in result.leaves if leaf.reason == "unitemized_balance"]
    assert len(unknown) == 1 and unknown[0].exposure == D(10_000_000)


@pytest.mark.parametrize("level,key", [("sector", "Industrials"), ("industry", "Machinery"),
                                       ("sub_industry", "Industrial Machinery")])
def test_partial_classification_labels(level, key):
    partial = Classification(EQUITY, "Industrials", None, None, None, "P")
    leaves = expand(ACC, X, D(100), "exact", {X: partial}.get, {}.get).leaves
    agg = aggregate(leaves, D(100), True)
    expected = "Industrials" if level == "sector" else "Industrials > unspecified"
    assert list(agg["dimensions"][level]) == [expected]


def test_unexplained_remainder_downgrades_nav_quality():
    pos = Position("x", X, D(10), "KRW", D(800), D(8000), extra={"value_krw": "8000"})
    result = value_account(fetch([pos], equity={"KRW": D(12_000)}), Market({}, {"KRW": ONE}), {X: CX}.get, compose)
    assert [leaf.exposure for leaf in result.leaves if leaf.reason == "unitemized_balance"] == [D(4000)]
    assert result.nav_quality == "indeterminate"


def test_derivative_mtm_stays_at_asof_value():
    comps = {A: Composition("issuer_full", (Component(X, "security", D("0.8"), D("1.625")),
                                            Component(Y, "derivative", D("1.0"), ONE, mtm_weight=D("0.2"))),
                            fund_return=D("1.5"))}
    out = run_expand(comps, value=D(1500))
    assert out.residuals == []
    x = [leaf for leaf in out.leaves if leaf.entity == "X Corp"]
    assert [leaf.exposure for leaf in x] == [D(1300)]


def test_unknown_leaves_inherit_approximated_quality():
    comps = {A: Composition("index_proxy", (Component(B, "security", ONE, ONE),), multiple=D(2)),
             B: Composition("partial", (Component(X, "security", D("0.5"), ONE),), coverage=D("0.5"),
                            fund_return=ONE)}
    out = run_expand(comps)
    assert {leaf.quality for leaf in out.leaves} == {"approximated"}


def test_index_approximation_drifts_with_component_returns():
    comps = {A: Composition("index_proxy", (Component(X, "security", D("0.5"), D("1.2")),
                                            Component(Y, "security", D("0.5"), D("0.8"))), multiple=D(2),
                            fund_return=ONE)}
    out = run_expand(comps)
    assert sorted((leaf.entity, leaf.exposure) for leaf in out.leaves) == [("X Corp", D(1200)), ("Y Corp", D(800))]
    no_index_return = {A: Composition("index_proxy", comps[A].components, multiple=D(2))}
    out = run_expand(no_index_return)
    assert sorted((leaf.entity, leaf.exposure) for leaf in out.leaves) == [("X Corp", D(1200)), ("Y Corp", D(800))]



def test_index_return_fallback_uses_effective_returns():
    comps = {A: Composition("index_proxy", (Component(X, "security", D("0.5"), D("1.2"), corporate_action=True),
                                            Component(Y, "security", D("0.5"), ONE)), multiple=D(2))}
    out = run_expand(comps)
    assert sorted((leaf.entity, leaf.exposure) for leaf in out.leaves) == [("X Corp", D(1000)), ("Y Corp", D(1000))]


def test_unitemized_balances_are_non_risk_and_not_cash():
    comps = {A: Composition("issuer_full", (Component(X, "security", D("1.126"), ONE),
                                            Component(K("unitemized", "ETF", "other-liabilities"), "cash",
                                                      D("-0.126"), ONE)), fund_return=ONE)}
    out = run_expand(comps)
    agg = aggregate(out.leaves, D(1000), True)
    assert agg["totals"]["etf_unitemized"] == D(-126) and agg["totals"]["etf_cash"] == D(0)
    assert agg["totals"]["gross"] == D(1126) and out.residuals == []
    assert "Unitemized balance (ETF-internal)" not in agg["dimensions"]["asset_class"]


def currency_market():
    return Market({X: Quote(D(100), "USD", "live"), BTC: Quote(D(100_000), "USDT", "live")},
                  {"KRW": ONE, "USD": D(1400), "EUR": D(1500), "JPY": D(9), "USDT": D(1400)})


def test_currency_composition_uses_holding_currency_and_sums_to_nav():
    positions = [Position("x", X, D(10), "USD"), Position("usdt", USDT, D(100), "USDT"),
                 Position("btc", BTC, D("0.01"), "BTC")]
    result = value_account(fetch(positions, cash={"KRW": D(1000), "EUR": D(10), "JPY": D(1000)}),
                           currency_market(), classify, compose)
    rows = {k: (r["native"], r["krw"]) for k, r in result.currencies.items()}
    assert rows["USD|security"] == (D(1000), D(1_400_000))
    assert rows["USDT|stablecoin"] == (D(100), D(140_000)) and result.currencies["USDT|stablecoin"]["peg"] == "USD"
    assert rows["EUR|fiat"] == (D(10), D(15_000)) and rows["JPY|fiat"] == (D(1000), D(9000))
    assert rows["BTC|crypto"] == (D("0.01"), D(1_400_000)) and rows["KRW|fiat"] == (D(1000), D(1000))
    assert sum(r["krw"] for r in result.currencies.values()) == result.nav_krw and result.currency_complete


def test_futures_and_leverage_do_not_inflate_currency_totals():
    result = value_account(fetch([eth_swap("5")], cash={"USDT": D(100)}), market(), classify, compose)
    assert set(result.currencies) == {"USDT|unknown"} and result.currencies["USDT|unknown"]["native"] == D(100)


def test_explicit_fx_position_has_two_legs_and_counts_once_in_gross():
    long_fx = Position("fx:1", K("fx", "BROKER", "USDJPY"), D(10_000), "USD", D(150))
    short_fx = Position("fx:2", K("fx", "BROKER", "USD/JPY"), D(-10_000), "USD", D(150))
    result = value_account(fetch([long_fx, short_fx], cash={"KRW": D(0)}), currency_market(), classify, compose)
    legs = [(leg["position"], leg["currency"], leg["native"], leg["krw"]) for leg in result.fx_legs]
    assert legs == [("fx:1", "USD", D(10_000), D(14_000_000)), ("fx:1", "JPY", D(-1_500_000), D(-13_500_000)),
                    ("fx:2", "USD", D(-10_000), D(-14_000_000)), ("fx:2", "JPY", D(1_500_000), D(13_500_000))]
    agg = aggregate(result.leaves, D(1_000_000), True, [], currencies=result.currencies, fx_legs=result.fx_legs,
                    currency_complete=True)
    assert agg["totals"]["long"] == D(14_000_000) and agg["totals"]["short"] == D(14_000_000)
    assert agg["totals"]["gross"] == D(28_000_000) and set(result.currencies) == {"KRW|fiat"}


def test_currency_composition_flags_missing_fx_and_unattributed_remainder():
    missing = value_account(fetch([Position("x", X, D(10), "USD")], cash={"GBP": D(5)}),
                            Market({X: Quote(D(100), "USD", "live")}, {"USD": D(1400)}), classify, compose)
    assert not missing.currency_complete and missing.currencies["GBP|fiat"]["krw"] is None
    reported = value_account(fetch([], cash={"KRW": D(1_000_000)}, equity={"KRW": D(1_050_000)}),
                             Market({}, {"KRW": ONE}), classify, compose)
    assert reported.currencies["unattributed|unattributed"]["krw"] == D(50_000)
    assert sum(r["krw"] for r in reported.currencies.values()) == reported.nav_krw


def test_regression_cash_and_liabilities_classify_like_holdings_and_keep_native_without_rates():
    result = value_account(fetch([], cash={"NZD": D(10), "USDT": D(5)}, liabilities={"USDT": D(2)}),
                           Market({}, {"USDT": D(1400)}), classify, compose)
    rows = result.currencies
    assert rows["NZD|fiat"]["native"] == D(10) and rows["NZD|fiat"]["krw"] is None
    assert rows["USDT|unknown"]["native"] == D(3) and rows["USDT|unknown"]["currency_kind"] is None
    assert not result.currency_complete


def test_regression_holding_without_currency_is_flagged_and_native_market_value_kept():
    reported = Position("cma", K("unresolved", "SCRAPED", "h"), D(0), None, None, None, extra={"value_krw": "5000"})
    native_only = Position("y", Y, D(2), "GBP", None, D(30), extra={"value_krw": "60000"})
    result = value_account(fetch([reported, native_only], cash={"KRW": D(0)}), Market({}, {"KRW": ONE}), classify,
                           compose)
    assert result.currencies["unknown|security"]["krw"] == D(5000) and not result.currency_complete
    assert result.currencies["GBP|security"]["native"] == D(30)


def test_regression_fx_legs_survive_missing_rate():
    fx = Position("fx:1", K("fx", "BROKER", "USDJPY"), D(10_000), "USD", D(150))
    result = value_account(fetch([fx], cash={"KRW": D(0)}), Market({}, {"KRW": ONE, "USD": D(1400)}), classify,
                           compose)
    legs = [(leg["currency"], leg["native"], leg["krw"]) for leg in result.fx_legs]
    assert legs == [("USD", D(10_000), D(14_000_000)), ("JPY", D(-1_500_000), None)]
    assert result.unvalued == ["fx:1"] and not result.currency_complete


def test_regression_currency_merge_uses_the_same_accounts_as_nav():
    from types import SimpleNamespace
    from portfolio_monitor.snapshot import merge_currencies
    row = {"currency": "KRW", "kind": "fiat", "peg": None, "native": D(100), "krw": D(100)}
    valuations = {"a": SimpleNamespace(currencies={"KRW|fiat": dict(row)}, currency_complete=True),
                  "b": SimpleNamespace(currencies={"KRW|fiat": dict(row)}, currency_complete=True)}
    states = {"a": {"nav_krw": D(100), "nav_quality": "exact"},
              "b": {"nav_krw": D(100), "nav_quality": "indeterminate"}, "c": {"status": "missing"}}
    merged, complete = merge_currencies(valuations, states)
    assert merged["KRW|fiat"]["krw"] == D(100) and not complete
    agg = aggregate([], D(100), True, [], currencies={"X|fiat": {**row, "krw": None}}, fx_legs=[],
                    currency_complete=False)
    assert agg["currencies"]["X|fiat"]["pct_nav"] is None and agg["currency_complete"] is False


def test_regression_currency_follows_the_source_that_produced_the_krw_value():
    gbp_quote = Position("y", Y, D(2), "USD", D(140))
    m = Market({Y: Quote(D(100), "GBP", "live")}, {"KRW": ONE, "USD": D(1000)})
    result = value_account(fetch([gbp_quote], cash={"KRW": D(0)}), m, classify, compose)
    assert "GBP|security" not in result.currencies
    row = result.currencies["USD|security"]
    assert row["native"] == D(280) and row["krw"] == D(280_000)
    no_rate = value_account(fetch([gbp_quote], cash={"KRW": D(0)}),
                            Market(m.prices, {"KRW": ONE, "GBP": D(0)}), classify, compose)
    row = no_rate.currencies["GBP|security"]
    assert row["native"] == D(200) and row["krw"] is None and not no_rate.currency_complete
    reported = Position("y", Y, D(2), "USD", D(140), D(280))
    no_rate = value_account(fetch([reported], cash={"KRW": D(0)}), Market(m.prices, {"KRW": ONE}), classify, compose)
    row = no_rate.currencies["USD|security"]
    assert row["native"] == D(280) and row["krw"] is None and not no_rate.currency_complete


def test_regression_placeholder_quantity_never_sets_native_amount():
    placeholder = Position("y", Y, D(0), "GBP", None, D(30), extra={"quantity_reported": False, "value_krw": "60000"})
    m = Market({Y: Quote(D(100), "GBP", "live")}, {"KRW": ONE})
    result = value_account(fetch([placeholder], cash={"KRW": D(0)}), m, classify, compose)
    row = result.currencies["GBP|security"]
    assert (row["native"], row["krw"]) == (D(30), D(60_000))


def test_regression_fx_with_placeholder_quantity_has_no_legs():
    fx = Position("fx:p", K("fx", "BROKER", "USDJPY"), D(0), "USD", D(150), extra={"quantity_reported": False})
    result = value_account(fetch([fx], cash={"KRW": D(0)}), currency_market(), classify, compose)
    assert result.fx_legs == [] and result.unvalued == ["fx:p"] and not result.currency_complete


def test_regression_token_attribution_requires_a_token_valuation():
    provider_only = Position("btc", BTC, D("0.01"), None, None, None, extra={"value_krw": "1400000"})
    result = value_account(fetch([provider_only], cash={"KRW": D(0)}), Market({}, {"KRW": ONE}), classify, compose)
    assert "BTC|crypto" not in result.currencies
    assert result.currencies["unknown|security"]["krw"] == D(1_400_000) and not result.currency_complete
    gbp = Position("btc", BTC, D("0.01"), "GBP", None, D(30), extra={"value_krw": "60000"})
    result = value_account(fetch([gbp], cash={"KRW": D(0)}), Market({}, {"KRW": ONE}), classify, compose)
    assert "BTC|crypto" not in result.currencies
    assert (result.currencies["GBP|security"]["native"], result.currencies["GBP|security"]["krw"]) == (D(30), D(60_000))
    no_rate = value_account(fetch([Position("btc", BTC, D("0.01"), "BTC")], cash={"KRW": D(0)}),
                            Market({BTC: Quote(D(100_000), "USDT", "live")}, {"KRW": ONE}), classify, compose)
    row = no_rate.currencies["USDT|security"]
    assert row["native"] == D(1000) and row["krw"] is None
    assert "BTC|crypto" not in no_rate.currencies and not no_rate.currency_complete
    quoted = value_account(fetch([Position("btc", BTC, D("0.01"))], cash={"KRW": D(0)}), currency_market(), classify,
                           compose)
    assert quoted.currencies["BTC|crypto"]["native"] == D("0.01") and quoted.currency_complete


def test_regression_cash_and_liabilities_share_one_currency_rule():
    okx = fetch([], cash={"NZD": D(10)}, liabilities={"NZD": D(2), "BTC": D("0.001")})
    okx.detail["crypto_exchange"] = True
    result = value_account(okx, Market({}, {"KRW": ONE}), classify, compose)
    assert result.currencies["NZD|fiat"]["native"] == D(8) and "NZD|crypto" not in result.currencies
    assert result.currencies["BTC|crypto"]["native"] == D("-0.001")


def test_regression_codes_outside_the_fiat_list_are_unknown_not_crypto():
    result = value_account(fetch([], cash={"XCG": D(10)}, liabilities={"XCG": D(2)}), Market({}, {"KRW": ONE}),
                           classify, compose)
    assert "XCG|crypto" not in result.currencies and result.currencies["XCG|unknown"]["currency_kind"] is None


def test_regression_configured_fiat_list_and_aliases_drive_currency_kinds():
    from portfolio_monitor.models import CURRENCIES, configure_currencies
    saved = (tuple(CURRENCIES["fiat"]), dict(CURRENCIES["aliases"]))
    try:
        configure_currencies(("KRW", "USD", "CNY", "NZD"), {"CNH": "CNY"})
        result = value_account(fetch([], cash={"XDR": D(1), "CNH": D(5), "NZD": D(2)}), Market({}, {"KRW": ONE}),
                               classify, compose)
        rows = result.currencies
        assert rows["NZD|fiat"]["native"] == D(2) and rows["CNH|fiat"]["iso"] == "CNY"
        assert rows["XDR|unknown"]["currency_kind"] is None and not result.currency_complete
    finally:
        configure_currencies(*saved)


def test_regression_currency_metadata_on_every_row_and_leg_and_version_bump():
    from portfolio_monitor.snapshot import CALCULATION_VERSION
    xdr = Position("x", X, D(10), "XDR", D(1))
    fx = Position("fx:c", K("fx", "BROKER", "CNHXDR"), D(100), "CNH", D("0.1"))
    result = value_account(fetch([xdr, fx], cash={"KRW": D(0)}), Market({}, {"KRW": ONE, "XDR": D(2000),
                                                                           "CNH": D(200)}), classify, compose)
    row = result.currencies["XDR|security"]
    assert (row["currency_kind"], row["iso"]) == (None, None) and not result.currency_complete
    legs = {leg["currency"]: leg for leg in result.fx_legs}
    assert legs["CNH"]["currency_kind"] is None and legs["XDR"]["currency_kind"] is None
    assert CALCULATION_VERSION == "calc-2026.11"


def test_regression_unknown_and_untyped_currencies_are_incomplete_not_guessed():
    result = value_account(fetch([], cash={"XCG": D(10), "USDT": D(5)}, liabilities={"XCG": D(2)}),
                           Market({}, {"KRW": ONE, "XCG": D(800), "USDT": D(1400)}), classify, compose)
    rows = result.currencies
    assert rows["XCG|unknown"]["currency_kind"] is None and rows["USDT|unknown"]["currency_kind"] is None
    assert "XCG|crypto" not in rows and not result.currency_complete
    fx = Position("fx:x", K("fx", "BROKER", "USDXCG"), D(10), "USD", D(2))
    legs = value_account(fetch([fx], cash={"KRW": D(0)}), Market({}, {"KRW": ONE, "USD": D(1400), "XCG": D(700)}),
                         classify, compose)
    assert not legs.currency_complete
    okx = fetch([], liabilities={"ETH": D("0.5")})
    okx.detail["crypto_exchange"] = True
    crypto = value_account(okx, Market({}, {"ETH": D(6_000_000)}), classify, compose)
    assert crypto.currencies["ETH|crypto"]["currency_kind"] == "crypto"


def test_regression_aliases_take_precedence_consistently():
    from portfolio_monitor.classification.resolver import rule_classification
    from portfolio_monitor.models import CURRENCIES, configure_currencies
    saved = (tuple(CURRENCIES["fiat"]), dict(CURRENCIES["aliases"]))
    try:
        configure_currencies(("KRW", "USD"), {"USDT": "USD"})
        assert rule_classification(K("asset", "CRYPTO", "USDT")).asset_class == "Cash"
        result = value_account(fetch([], cash={"USDT": D(5)}), Market({}, {"USDT": D(1400)}), rule_classification,
                               compose)
        assert result.currencies["USDT|fiat"]["iso"] == "USD"
    finally:
        configure_currencies(*saved)


def test_regression_aliases_use_the_canonical_rate_and_long_pairs_keep_both_legs():
    from portfolio_monitor.models import CURRENCIES, configure_currencies
    saved = (tuple(CURRENCIES["fiat"]), dict(CURRENCIES["aliases"]))
    try:
        configure_currencies(("KRW", "USD"), {"USX": "USD"})
        result = value_account(fetch([], cash={"USX": D(5)}), Market({}, {"KRW": ONE, "USD": D(1400)}), classify,
                               compose)
        assert result.currencies["USX|fiat"]["krw"] == D(7000) and result.nav_krw == D(7000)
    finally:
        configure_currencies(*saved)
    fx = Position("fx:y", K("fx", "BROKER", "USD/USDT"), D(10), "USD", D(1))
    legs = value_account(fetch([fx], cash={"KRW": D(0)}), Market({}, {"KRW": ONE, "USD": D(1400), "USDT": D(1400)}),
                         classify, compose)
    assert [(leg["currency"], leg["currency_kind"]) for leg in legs.fx_legs] == [("USD", "fiat"), ("USDT", None)]
    assert not legs.currency_complete


def test_futures_rows_keep_margin_and_only_isolated_positions_get_position_leverage():
    m = market()
    isolated = replace(eth_swap("5"), margin=D("500"), upnl=D("12"),
                       extra=dict(eth_swap("5").extra, mgnMode="isolated", lever="10"))
    cross = replace(eth_swap("-3", key="pos:eth2", notional="1200"), margin=D("100"),
                    extra=dict(eth_swap("-3").extra, mgnMode="cross", lever="20"))
    result = value_account(fetch([isolated, cross]), m, classify, compose)
    rows = {d["position"]: d for d in result.derivatives}
    long_row, short_row = rows["pos:eth"], rows["pos:eth2"]
    assert long_row["side"] == "long" and short_row["side"] == "short"
    assert long_row["margin_krw"] == D(750_000) and long_row["configured_leverage"] == "10"
    assert long_row["position_leverage"] == abs(long_row["notional_krw"]) / D(750_000)
    assert short_row["position_leverage"] is None and short_row["margin_mode"] == "cross"
    agg = aggregate(result.leaves, D(1_000_000), True, [], result.derivatives)
    assert agg["futures_gross"] == abs(long_row["notional_krw"]) + abs(short_row["notional_krw"])
    assert agg["totals"]["gross"] == agg["futures_gross"]


def test_effective_leverage_uses_gross_without_netting_and_needs_valid_nav():
    leaves = [Leaf("a", "X", Classification("Equity", "Health Care", entity="X"), D(600), "exact", ("X",)),
              Leaf("a", "X2", Classification("Equity", "Health Care", entity="X"), D(-400), "exact", ("X2",))]
    agg = aggregate(leaves, D(500), True)
    t = agg["totals"]
    assert (t["long"], t["short"], t["gross"], t["net"], agg["effective_leverage"]) == \
        (D(600), D(400), D(1000), D(200), D(2))
    assert aggregate(leaves, D(0), True)["effective_leverage"] is None
    assert aggregate(leaves, D(500), False)["effective_leverage"] is None


def test_usdg_is_a_stablecoin():
    from portfolio_monitor.classification.resolver import rule_classification
    assert rule_classification(K("asset", "CRYPTO", "USDG")).asset_class == "Stablecoins"


def test_regression_coin_margin_converts_through_collateral_quote_and_side_survives_unvalued():
    spec = {"ctVal": "100", "ctMult": "1", "ctValCcy": "USD", "ctType": "inverse", "settleCcy": "BTC",
            "instFamily": "BTC-USD"}
    inverse = Position("pos:btc", K("swap", "OKX", "BTC-USD-SWAP"), D(-7), "BTC", D(100_000), margin=D("0.01"),
                       extra={"instType": "SWAP", "spec": spec, "mgnMode": "isolated", "lever": "5"})
    m = Market({BTC: Quote(D(100_000), "USDT", "live")}, {"USDT": D(1500), "USD": D(1400), "KRW": ONE})
    row = value_account(fetch([inverse]), m, classify, compose).derivatives[0]
    assert row["margin_krw"] == D(1_500_000) and row["side"] == "short"
    assert row["position_leverage"] == abs(row["notional_krw"]) / D(1_500_000)
    unpriced = replace(inverse, extra=dict(inverse.extra, spec={}))
    row = value_account(fetch([unpriced]), m, classify, compose).derivatives[0]
    assert row["notional_krw"] is None and row["side"] == "short" and row["position_leverage"] is None
    agg = aggregate([], D(1_000_000), True, [], [row])
    assert agg["futures_gross"] is None and agg["futures_complete"] is False


def test_regression_calculation_version_marks_new_rules():
    from portfolio_monitor.snapshot import CALCULATION_VERSION
    assert CALCULATION_VERSION == "calc-2026.11"


def test_regression_cross_margin_row_reports_requirement_not_assigned_margin():
    cross = Position("pos:c", K("swap", "OKX", "ETH-USDT-SWAP"), D(5), "USDT", D(4000),
                     extra={**eth_swap("5").extra, "mgnMode": "cross", "imr": "30", "lever": "10"})
    row = value_account(fetch([cross]), market(), classify, compose).derivatives[0]
    assert row["margin"] is None and row["margin_krw"] is None and row["initial_margin_requirement"] == "30"
    assert row["position_leverage"] is None and row["notional_krw"] is not None


def test_regression_legacy_cross_rows_report_stored_margin_as_requirement():
    legacy = Position("pos:l", K("swap", "OKX", "ETH-USDT-SWAP"), D(5), "USDT", D(4000), margin=D(30),
                      extra={**eth_swap("5").extra, "mgnMode": "cross", "lever": "10"})
    row = value_account(fetch([legacy]), market(), classify, compose).derivatives[0]
    assert row["margin"] is None and row["margin_krw"] is None and row["initial_margin_requirement"] == D(30)


def test_regression_effective_leverage_on_inexact_nav_is_flagged():
    leaf = Leaf("a", "X", Classification("Equity", "Health Care", entity="X"), D(600), "exact", ("X",))
    exact = aggregate([leaf], D(500), True)
    proxy = aggregate([leaf], D(500), True, nav_exact=False)
    assert exact["effective_leverage"] == D("1.2") and exact["effective_leverage_complete"] is True
    assert proxy["effective_leverage"] == D("1.2") and proxy["effective_leverage_complete"] is False


def test_regression_leverage_is_incomplete_with_unvalued_positions():
    leaf = Leaf("a", "X", Classification("Equity", "Health Care", entity="X"), D(600), "exact", ("X",))
    agg = aggregate([leaf], D(500), True, ["acct:pos:opt"])
    assert agg["effective_leverage_complete"] is False


def test_regression_derivatives_on_stablecoins_stay_in_risk_also_inside_etfs():
    spec = {"ctVal": "10", "ctMult": "1", "ctValCcy": "USDC", "ctType": "linear", "settleCcy": "USDT",
            "instFamily": "USDC-USDT"}
    swap = Position("pos:u", K("swap", "OKX", "USDC-USDT-SWAP"), D(10), "USDT", D(1),
                    extra={"instType": "SWAP", "spec": spec})
    stable = lambda k: Classification(STABLECOINS, entity=k.symbol) if k.symbol in ("USDC", "USDT") else None
    result = value_account(fetch([swap]), Market({}, {"KRW": ONE, "USDT": ONE}), stable, compose)
    assert aggregate(result.leaves, D(1000), True)["totals"]["gross"] == D(100)
    usdc = K("asset", "CRYPTO", "USDC")
    comps = {A: Composition("issuer_full", (Component(X, "security", D("0.9"), ONE),
                                            Component(usdc, "derivative", D("0.5"), ONE, mtm_weight=D("0.1")),
                                            Component(K("cash", "T", "USD"), "cash", D("0"), ONE)),
                            fund_return=ONE)}
    out = expand("acct", A, D(1000), "exact", lambda k: stable(k) or classify(k), comps.get)
    agg = aggregate(out.leaves, D(1000), True)
    assert agg["totals"]["gross"] == D(900) and agg["totals"]["stablecoins"] == 0 and out.unvalued


def test_regression_derivative_on_a_cash_holding_fund_is_not_cash():
    fund = K("stock", "US", "CASHFUND")
    comps = {A: Composition("issuer_full", (Component(X, "security", D("0.9"), ONE),
                                            Component(fund, "derivative", D("0.1"), ONE, mtm_weight=D("0.1"))),
                            fund_return=ONE),
             fund: Composition("issuer_full", (Component(K("cash", "T", "USD"), "cash", ONE, ONE),), fund_return=ONE)}
    out = expand("acct", A, D(1000), "exact", classify, comps.get)
    agg = aggregate(out.leaves, D(1000), True)
    assert agg["totals"]["gross"] == D(900) and agg["totals"]["etf_cash"] == 0 and out.unvalued


def test_regression_unsupported_derivative_types_are_unvalued():
    for inst_type, kind in (("FUTURES", "futures"), ("OPTION", "option")):
        pos = Position(f"pos:{kind}", K(kind, "OKX", "BTC-USD-261225"), D(1), "BTC", D(100_000),
                       extra={"instType": inst_type, "spec": {"unsupported": inst_type}})
        result = value_account(fetch([pos]), market(), classify, compose)
        assert result.leaves == [] and result.unvalued == [f"pos:{kind}"]
        assert result.flags == [f"unsupported_product:pos:{kind}"]


def test_regression_zero_imr_and_unsupported_futures_keep_swap_subtotal():
    cross = replace(eth_swap("5"), extra={**eth_swap("5").extra, "mgnMode": "cross", "imr": D(0)})
    dated = Position("pos:f", K("futures", "OKX", "BTC-USD-261225"), D(1), "BTC", D(100_000),
                     extra={"instType": "FUTURES", "spec": {"unsupported": "FUTURES"}})
    result = value_account(fetch([cross, dated]), market(), classify, compose)
    rows = {d["position"]: d for d in result.derivatives}
    assert rows["pos:eth"]["initial_margin_requirement"] == D(0)
    agg = aggregate(result.leaves, D(1_000_000), True, result.unvalued, result.derivatives)
    assert agg["futures_gross"] == abs(rows["pos:eth"]["notional_krw"]) and agg["exposure_complete"] is False


def test_regression_stored_specs_are_validated_before_use():
    legacy = {"ctType": "linear", "ctVal": "0.1", "ctMult": "1", "ctValCcy": "ETH", "settleCcy": ""}
    p = Position("pos:old", K("swap", "OKX", "ETH-USDT-SWAP"), D(1), "USDT", D(4000),
                 extra={"instType": "SWAP", "spec": legacy, "notionalUsd": "400"})
    result = value_account(fetch([p], cash={"KRW": D(0)}), Market({}, {"KRW": ONE, "USDT": D(1400)}), classify,
                           compose)
    assert result.unvalued == ["pos:old"] and "missing_contract_spec:pos:old" in result.flags
    assert all(leaf.entity == "cash:KRW" for leaf in result.leaves)


def test_regression_estimated_swap_notional_and_quote_settled_swaps():
    swap = eth_swap("5", notional="1")
    result = value_account(fetch([swap]), market(), classify, compose)
    agg = aggregate(result.leaves, D(1_000_000), True, result.unvalued, result.derivatives)
    assert any(f.startswith("notional_mismatch") for f in result.flags)
    assert agg["effective_leverage"] is not None and agg["effective_leverage_complete"] is False
    spec = {"ctVal": "1", "ctMult": "1", "ctValCcy": "ETH", "ctType": "linear", "settleCcy": "USDC"}
    usdc = Position("pos:c", K("swap", "OKX", "ETH-USDC-SWAP"), D(2), "USDC", D(4000),
                    extra={"instType": "SWAP", "spec": spec})
    quoted = Market({K("asset", "CRYPTO", "USDC"): Quote(D("0.999"), "USDT", "live")}, {"KRW": ONE, "USDT": D(1400)})
    valued = value_account(fetch([usdc]), quoted, classify, compose)
    assert valued.unvalued == [] and sum(leaf.exposure for leaf in valued.leaves if leaf.entity != "cash:KRW") == \
        D(2) * D(4000) * D("0.999") * D(1400)


def test_regression_stale_settlement_quote_and_linear_swaps_without_ctvalccy():
    spec = {"ctVal": "1", "ctMult": "1", "ctType": "linear", "settleCcy": "USDC"}
    usdc = Position("pos:c", K("swap", "OKX", "ETH-USDC-SWAP"), D(2), "USDC", D(4000),
                    extra={"instType": "SWAP", "spec": spec})
    stale = Market({K("asset", "CRYPTO", "USDC"): Quote(D("0.999"), "USDT", "delayed")}, {"KRW": ONE, "USDT": D(1400)})
    result = value_account(fetch([usdc]), stale, classify, compose)
    swap_leaves = [leaf for leaf in result.leaves if leaf.entity != "cash:KRW"]
    assert result.unvalued == [] and [leaf.quality for leaf in swap_leaves] == ["estimated"]
    agg = aggregate(result.leaves, D(1_000_000), True, result.unvalued, result.derivatives)
    assert agg["effective_leverage"] is not None and agg["effective_leverage_complete"] is False


def test_regression_overflowing_contract_values_margin_currency_and_futures_completeness():
    huge = {"ctVal": "1", "ctMult": "1E+999990", "ctValCcy": "ETH", "ctType": "linear", "settleCcy": "USDT"}
    big = Position("pos:big", K("swap", "OKX", "ETH-USDT-SWAP"), D("1E+20"), "USDT", D(4000),
                   extra={"instType": "SWAP", "spec": huge})
    spec = {"ctVal": "1", "ctMult": "1", "ctType": "linear", "settleCcy": "USDC"}
    usdc = Position("pos:c", K("swap", "OKX", "ETH-USDC-SWAP"), D(2), None, D(4000), margin=D(800),
                    extra={"instType": "SWAP", "spec": spec, "mgnMode": "isolated"})
    quoted = Market({K("asset", "CRYPTO", "USDC"): Quote(D(1), "USDT", "live")}, {"KRW": ONE, "USDT": D(1400)})
    result = value_account(fetch([big, usdc]), quoted, classify, compose)
    rows = {d["position"]: d for d in result.derivatives}
    assert "pos:big" in result.unvalued and rows["pos:big"]["notional_krw"] is None
    assert rows["pos:c"]["margin_currency"] == "USDC" and rows["pos:c"]["position_leverage"] == D(10)
    inverse = {"ctVal": "100", "ctMult": "1", "ctValCcy": "USD", "ctType": "inverse", "settleCcy": ["BTC"]}
    odd = Position("pos:i", K("swap", "OKX", "BTC-USD-SWAP"), D(1), None, D(100_000), margin=D("0.01"),
                   extra={"instType": "SWAP", "spec": inverse, "mgnMode": "isolated"})
    usd = Market({}, {"KRW": ONE, "USD": D(1400)})
    oddrow = value_account(fetch([odd]), usd, classify, compose).derivatives[0]
    assert oddrow["notional_krw"] == D(140_000) and oddrow["margin_currency"] is None
    assert oddrow["position_leverage"] is None
    valued = [d for d in result.derivatives if d["position"] == "pos:c"]
    agg = aggregate(result.leaves, D(1_000_000), False, [], valued, False, True)
    assert agg["futures_complete"] is True and agg["futures_gross"] == abs(rows["pos:c"]["notional_krw"])


def test_regression_out_of_range_contracts_never_reach_aggregation():
    usd = Market({}, {"KRW": ONE, "USD": D(1500)})
    huge = {"ctVal": "3E+999996", "ctMult": "1", "ctValCcy": "USD", "ctType": "inverse", "settleCcy": "BTC"}
    wide = {"ctVal": "1E+12", "ctMult": "1", "ctValCcy": "USD", "ctType": "inverse", "settleCcy": "BTC"}
    positions = [Position("pos:h", K("swap", "OKX", "BTC-USD-SWAP"), D(1), "BTC", D(100_000),
                          extra={"instType": "SWAP", "spec": huge}),
                 Position("pos:w", K("swap", "OKX", "BTC-USD-SWAP2"), D("1E+10"), "BTC", D(100_000),
                          extra={"instType": "SWAP", "spec": wide})]
    result = value_account(fetch(positions), usd, classify, compose)
    tiny = {"ctVal": "1E-1000030", "ctMult": "1", "ctValCcy": "USD", "ctType": "inverse", "settleCcy": "BTC"}
    positions.append(Position("pos:t", K("swap", "OKX", "BTC-USD-SWAP3"), D(1), "BTC", D(100_000),
                              extra={"instType": "SWAP", "spec": tiny}))
    result = value_account(fetch(positions), usd, classify, compose)
    assert {"pos:h", "pos:w", "pos:t"} <= set(result.unvalued)
    spec = {"ctVal": "100", "ctMult": "1", "ctValCcy": "USD", "ctType": "inverse", "settleCcy": "BTC"}
    odd = Position("pos:o", K("swap", "OKX", "BTC-USD-SWAP4"), D(1), {"x": 1}, D(100_000), margin=D("0.01"),
                   extra={"instType": "SWAP", "spec": spec, "mgnMode": "isolated"})
    row = value_account(fetch([odd]), usd, classify, compose).derivatives[0]
    assert row["notional_krw"] == D(150_000) and row["margin_currency"] == "BTC" and row["margin_krw"] is None
    agg = aggregate(result.leaves, D(10), True, result.unvalued, result.derivatives)
    assert agg["futures_gross"] is None and agg["totals"]["gross"] == 0


def test_regression_unclassified_direct_positions_keep_their_valuation_quality():
    stock = Position("pos:s", K("stock", "XNAS", "NEWCO"), D(1), "KRW", D(100))
    live = Market({K("stock", "XNAS", "NEWCO"): Quote(D(100), "KRW", "live")}, {"KRW": ONE})
    result = value_account(fetch([stock], cash={"KRW": D(100)}), live, lambda k: None, compose)
    leaf = next(leaf for leaf in result.leaves if leaf.entity == "stock:XNAS:NEWCO")
    assert leaf.classification.asset_class == "Unknown data" and leaf.quality == "exact"
    agg = aggregate(result.leaves, D(200), True, result.unvalued, result.derivatives)
    assert agg["effective_leverage"] == D("0.5") and agg["effective_leverage_complete"] is True
    assert agg["coverage"]["unknown_abs"] == D(100)


def test_regression_inexact_revalued_nav_makes_leverage_approximate():
    stock, mmf = K("stock", "XNAS", "NEWCO"), K("fund", "XKRX", "MMF1")
    prices = {stock: Quote(D(100), "KRW", "live"), mmf: Quote(D(900), "KRW", "close")}

    def classes(key):
        return Classification(CASH_EQUIVALENT, entity="mmf") if key == mmf else Classification(EQUITY, "Health Care")

    positions = [Position("pos:s", stock, D(1), "KRW", D(100)), Position("pos:m", mmf, D(1), "KRW", D(900))]
    result = value_account(fetch(positions), Market(prices, {"KRW": ONE}), classes, compose)
    assert result.nav_krw == D(1000) and result.nav_quality == "exact" and result.nav_inputs_exact is False
    agg = aggregate(result.leaves, result.nav_krw, True, result.unvalued, result.derivatives,
                    result.nav_inputs_exact)
    assert agg["effective_leverage"] == D("0.1") and agg["effective_leverage_complete"] is False
    reported = value_account(fetch(positions, equity={"KRW": D(1000)}), Market(prices, {"KRW": ONE}), classes, compose)
    assert reported.nav_inputs_exact is True


def test_regression_missing_cross_check_rate_keeps_swap_quality():
    spec = {"ctVal": "1", "ctMult": "1", "ctValCcy": "ETH", "ctType": "linear", "settleCcy": "EUR"}
    swap = Position("pos:u", K("swap", "OKX", "ETH-USDT-SWAP"), D(2), "EUR", D(4000),
                    extra={"instType": "SWAP", "spec": spec, "notionalUsd": "8000"})
    result = value_account(fetch([swap], equity={"KRW": D(14_000_000)}), Market({}, {"KRW": ONE, "EUR": D(1400)}),
                           classify, compose)
    assert "notional_unchecked:pos:u" in result.flags
    huge = Position("pos:h", K("swap", "OKX", "ETH-USDT-SWAP"), D(2), "EUR", D(4000),
                    extra={"instType": "SWAP", "spec": spec, "notionalUsd": "1e1000000"})
    checked = value_account(fetch([huge]), Market({}, {"KRW": ONE, "EUR": D(1400), "USD": D("1E-999999")}),
                            classify, compose)
    assert "notional_unchecked:pos:h" in checked.flags and checked.unvalued == []
    swap_leaves = [leaf for leaf in result.leaves if leaf.path == ("ETH-USDT-SWAP",)]
    assert [leaf.quality for leaf in swap_leaves] == ["exact"]
    agg = aggregate(swap_leaves, D(14_000_000), True, result.unvalued, result.derivatives)
    assert agg["effective_leverage"] == D("0.8") and agg["effective_leverage_complete"] is True


def test_regression_swap_price_keys_follow_the_contract_currencies():
    from portfolio_monitor.models import AccountFetch as F, FetchStatus as S
    from portfolio_monitor.snapshot import _price_keys
    spec = {"ctVal": "1", "ctMult": "1", "ctValCcy": "ETH", "ctType": "linear", "settleCcy": "USDC"}
    swap = Position("pos:c", K("swap", "OKX", "ETH-USDC-SWAP"), D(2), None, D(4000), extra={"instType": "SWAP",
                                                                                        "spec": spec})
    keys = _price_keys([F("a", S.OK, None, None, positions=[swap])])
    assert {K("asset", "CRYPTO", "USDC"), K("asset", "CRYPTO", "ETH")} <= set(keys)


def test_categories_pick_specific_industry_without_double_counting():
    IT, SEMI, HC = "Information Technology", "Semiconductors & Equipment", "Health Care"
    FIN = ("Financials", "Diversified Financials", "Consumer & Specialty Finance", "Payments & Transaction Services")

    def equity(entity, *levels):
        return Classification(EQUITY, *levels, entity=entity)

    def leaf(entity, classification, exposure):
        return Leaf(ACC, entity, classification, D(exposure), "exact", (entity,))

    leaves = [
        leaf("MEM", equity("MEM", IT, SEMI, "Semiconductor Devices", "Memory"), 400),
        leaf("SEMIETF", equity("SEMIETF", IT, SEMI), 300),
        leaf("HCONLY", equity("HCONLY", HC), 200),
        leaf("BIO", equity("BIO", HC, "Pharmaceuticals & Biotechnology", "Biotechnology", "Biotechnology"), 100),
        leaf("SPXSHORT", Classification(INDEX, entity="S&P 500"), -250),
        leaf("BTC", Classification(CRYPTO, entity="BTC"), 150),
        leaf("USDT", Classification(STABLECOINS, entity="USDT"), 500),
        leaf("KRW", Classification(CASH, entity="KRW"), 600),
        leaf("MMF", Classification(CASH_EQUIVALENT, entity="MMF"), 700),
        leaf("PAY", equity("PAY", *FIN), 50),
    ]
    result = aggregate(leaves, D(10_000), True)
    cats = categories(result["dimensions"])
    device = f"{IT} > {SEMI} > Semiconductor Devices"
    assert set(cats) == {device, f"{IT} > {SEMI}", HC, f"{HC} > Pharmaceuticals & Biotechnology > Biotechnology",
                         f"{INDEX} > S&P 500", CRYPTO, " > ".join(FIN[:3])}
    totals = result["totals"]
    for field in ("long", "short", "gross", "net"):
        assert sum(c[field] for c in cats.values()) == totals[field]
    assert sum(c["gross_pct"] for c in cats.values()) == totals["gross_pct"]
    assert not any("unspecified" in key or "unspecified" in c["label"] for key, c in cats.items())
    assert [d["label"] for d in cats[device]["sub_industries"]] == ["Memory"]
    assert cats[device]["sector"] == IT and cats[device]["label"] == "Semiconductor Devices"
    group_only = cats[f"{IT} > {SEMI}"]
    assert group_only["sub_industries"] == [] and group_only["gross"] == D(300)
    assert cats[HC]["sector"] is None and cats[HC]["gross"] == D(200)
    assert not {"Stablecoins", "Cash", "Cash equivalents"} & set(cats)
    payments = cats[" > ".join(FIN[:3])]
    assert payments["gross"] == D(50) and [e["label"] for e in payments["entities"]] == ["PAY"]
    assert cats[f"{INDEX} > S&P 500"]["short"] == D(250)


def test_category_entities_split_shared_labels_and_skip_legacy_buckets():
    semi = Classification(EQUITY, "Information Technology", "Semiconductors & Equipment", "Semiconductor Devices",
                          "Memory", entity="DUP")
    bio = Classification(EQUITY, "Health Care", "Pharmaceuticals & Biotechnology", "Biotechnology", "Biotechnology",
                         entity="DUP")
    leaves = [Leaf(ACC, "DUP", semi, D(10), "exact", ("A",)), Leaf(ACC, "DUP", bio, D(20), "exact", ("B",))]
    dims = aggregate(leaves, D(100), True)["dimensions"]
    cats = categories(dims)
    device = "Information Technology > Semiconductors & Equipment > Semiconductor Devices"
    biotech = "Health Care > Pharmaceuticals & Biotechnology > Biotechnology"
    assert [(e["label"], e["gross"]) for e in cats[device]["entities"]] == [("DUP", D(10))]
    assert [(e["label"], e["gross"]) for e in cats[biotech]["entities"]] == [("DUP", D(20))]
    for bucket in dims["entity"].values():
        del bucket["paths"]
    assert all(c["entities"] == [] for c in categories(dims).values())


def test_regression_currency_rows_of_excluded_accounts_stay_visible_outside_nav():
    from types import SimpleNamespace
    from portfolio_monitor.models import CURRENCIES, configure_currencies, currency_config_digest
    from portfolio_monitor.snapshot import merge_currencies
    row = {"currency": "XCG", "kind": "fiat", "native": D(50), "krw": None, "peg": None, "currency_kind": None,
           "iso": None}
    valuations = {"a": SimpleNamespace(currencies={"XCG|fiat": row}, currency_complete=False)}
    merged, complete = merge_currencies(valuations, {"a": {"nav_krw": None, "nav_quality": "indeterminate"}})
    assert merged["XCG|fiat|excluded"]["native"] == D(50) and merged["XCG|fiat|excluded"]["krw"] is None
    assert merged["XCG|fiat|excluded"]["excluded"] is True and complete is False
    valued = {"a": SimpleNamespace(currencies={"XCG|fiat": {**row, "krw": D(10)}}, currency_complete=False)}
    shown, _ = merge_currencies(valued, {"a": {"nav_krw": None, "nav_quality": "indeterminate"}})
    agg = aggregate([], D(100), True, [], currencies=shown, fx_legs=[], currency_complete=False)
    assert agg["currencies"]["XCG|fiat|excluded"]["krw"] == D(10)
    assert agg["currencies"]["XCG|fiat|excluded"]["pct_nav"] is None
    from portfolio_monitor.classification.resolver import Classifier
    usdg = value_account(fetch([Position("usdg", K("asset", "CRYPTO", "USDG"), D(5))], cash={"KRW": D(0)}),
                         Market({}, {"KRW": ONE}), Classifier({}), compose)
    assert usdg.currencies["USDG|stablecoin"]["peg"] == "USD" and usdg.currencies["USDG|stablecoin"]["krw"] is None
    stock = Position("s", K("stock", "US", "AAPL"), D(1), "USD", None, None, extra={"value_krw": "1400"})
    usd = value_account(fetch([stock], cash={"KRW": D(0)}), Market({}, {"KRW": ONE}), classify, compose)
    assert "USD|security" in usd.currencies and "unknown|security" not in usd.currencies
    saved = (tuple(CURRENCIES["fiat"]), dict(CURRENCIES["aliases"]))
    try:
        before = currency_config_digest()
        configure_currencies(saved[0], {"XKRW": "KRW"})
        assert currency_config_digest() != before
    finally:
        configure_currencies(*saved)


def test_regression_currency_subtotals_keep_known_parts():
    from portfolio_monitor.exposure.valuation import AccountValuation, _add_currency
    result = AccountValuation("a", None, "exact")
    _add_currency(result, "GBP", "fiat", D(5), None, None, "fiat")
    _add_currency(result, "GBP", "fiat", None, D(20000), None, "fiat")
    row = result.currencies["GBP|fiat"]
    assert (row["native"], row["krw"], row["native_partial"], row["krw_partial"]) == (D(5), D(20000), True, True)
    assert not result.currency_complete
    agg = aggregate([], D(200000), True, [], currencies=result.currencies, fx_legs=[], currency_complete=False)
    assert agg["currencies"]["GBP|fiat"]["pct_nav"] is None
    _add_currency(result, "unattributed", "unattributed", None, D(1000))
    rest = result.currencies["unattributed|unattributed"]
    assert rest["native"] is None and rest["native_partial"] is False and rest["krw"] == D(1000)


def test_regression_stored_alias_currencies_and_merged_unattributed_rows():
    from types import SimpleNamespace
    from portfolio_monitor.models import CURRENCIES, configure_currencies
    from portfolio_monitor.snapshot import merge_currencies
    saved = (tuple(CURRENCIES["fiat"]), dict(CURRENCIES["aliases"]))
    try:
        configure_currencies(saved[0], {"USX": "USD"})
        aapl = K("stock", "US", "AAPL")
        stored = Position("s", aapl, D(10), "USX", D(170), D(1700))
        result = value_account(fetch([stored], cash={"KRW": D(0)}),
                               Market({aapl: Quote(D(170), "USD", "live")}, {"KRW": ONE, "USD": D(1400)}), classify,
                               compose)
        assert result.currencies["USD|security"]["native"] == D(1700)
    finally:
        configure_currencies(*saved)
    rest = {"currency": "unattributed", "kind": "unattributed", "peg": None, "iso": None, "currency_kind": None,
            "native": None, "krw": D(100), "native_partial": False, "krw_partial": False}
    merged, _ = merge_currencies({"a": SimpleNamespace(currencies={"unattributed|unattributed": rest},
                                                       currency_complete=True)},
                                 {"a": {"nav_krw": D(100), "nav_quality": "exact"}})
    assert merged["unattributed|unattributed"]["native"] is None
    assert merged["unattributed|unattributed"]["native_partial"] is False


def test_regression_quote_currency_identity_and_converted_native_amounts():
    from portfolio_monitor.classification.resolver import Classifier
    btc = Position("btc", BTC, D("0.01"), "BTC")
    result = value_account(fetch([btc], cash={"KRW": D(0)}), Market({BTC: Quote(D(100_000), "USDT", "live")},
                                                                     {"KRW": ONE}), Classifier({}), compose)
    row = result.currencies["USDT|security"]
    assert (row["currency_kind"], row["peg"], row["native"]) == ("stablecoin", "USD", D(1000))
    aapl = K("stock", "US", "AAPL")
    eur = Position("e", aapl, D(10), "EUR", None, None)
    priced = value_account(fetch([eur], cash={"KRW": D(0)}),
                           Market({aapl: Quote(D(100), "USD", "live")}, {"KRW": ONE, "USD": D(1400), "EUR": D(1600)}),
                           classify, compose)
    assert priced.currencies["EUR|security"]["native"] == D(875)
    assert priced.currencies["EUR|security"]["krw"] == D(1_400_000)
    provider = Position("btc", BTC, D("0.01"), "ZZZ", None, D(500))
    zzz = value_account(fetch([provider], cash={"KRW": D(0)}), Market({}, {"KRW": ONE, "ZZZ": D(2)}), Classifier({}),
                        compose)
    assert zzz.currencies["ZZZ|security"]["currency_kind"] is None and not zzz.currency_complete
    from portfolio_monitor.models import CURRENCIES, configure_currencies
    saved = (tuple(CURRENCIES["fiat"]), dict(CURRENCIES["aliases"]))
    try:
        configure_currencies(saved[0], {"EUX": "EUR"})
        eux = Position("x", aapl, D(10), "EUX", None, None)
        alias = value_account(fetch([eux], cash={"KRW": D(0)}),
                              Market({aapl: Quote(D(100), "USD", "live")}, {"KRW": ONE, "USD": D(1400), "EUX": D(1600)}),
                              classify, compose)
        assert alias.currencies["EUR|security"]["native"] == D(875)
    finally:
        configure_currencies(*saved)
