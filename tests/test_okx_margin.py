from decimal import Decimal as D

import httpx
import pytest
from test_okx import FIXTURES, Recorder, make, ok, run

from portfolio_monitor.exposure.aggregate import aggregate
from portfolio_monitor.exposure.lookthrough import CRYPTO, STABLECOINS, Classification
from portfolio_monitor.exposure.valuation import Market, Quote, value_account
from portfolio_monitor.models import InstrumentKey, NavQuality

KRW, DOLLAR = D(1400), D(1370)
BTC, ETH, USDT = (InstrumentKey("asset", "CRYPTO", c) for c in ("BTC", "ETH", "USDT"))
MARKET = Market({BTC: Quote(D(100_000), "USDT", "live"), ETH: Quote(D(4000), "USDT", "live")},
                {"KRW": D(1), "USDT": KRW, "USD": DOLLAR})
CLASSES = {BTC: Classification(CRYPTO, entity="BTC"), ETH: Classification(CRYPTO, entity="ETH"),
           USDT: Classification(STABLECOINS, entity="USDT")}
LINEAR = {"inst": "ETH-USDT-SWAP", "ccy": "USDT", "usd": D(1), "mark": "4000", "contracts": D(5),
          "exposure_usd": D(2000), "cash": D(10_000), "rate": KRW, "margin": D(200), "upl": D("-12.5")}
INVERSE = {"inst": "BTC-USD-SWAP", "ccy": "BTC", "usd": D(100_000), "mark": "100000", "contracts": D(7),
           "exposure_usd": D(700), "cash": D("0.5"), "rate": DOLLAR, "margin": D("0.0007"), "upl": D("0.00002")}


def leg(case, mode, side, lever="10", pos_id="1"):
    row = {"instType": "SWAP", "instId": case["inst"], "posId": pos_id, "mgnMode": mode, "markPx": case["mark"],
           "posSide": side, "pos": str(-case["contracts"] if side == "net" else case["contracts"]),
           "notionalUsd": str(case["exposure_usd"]), "upl": str(case["upl"]), "ccy": case["ccy"], "lever": lever}
    return {**row, **({"margin": str(case["margin"]), "imr": ""} if mode == "isolated" else
                      {"margin": "", "imr": str(case["margin"])})}


def account(rows, legs):
    total = sum(D(r["eqUsd"]) for r in rows)
    payloads = {
        "/api/v5/account/balance": ok([{"totalEq": str(total), "details": rows}]),
        "/api/v5/account/positions": ok(legs),
        "/api/v5/asset/balances": ok([]),
        "/api/v5/finance/savings/balance": ok([]),
        "/api/v5/asset/asset-valuation": ok([{"totalBal": str(total), "details": {
            "funding": "0", "trading": str(total), "earn": "0", "classic": "0"}}]),
    }
    assert set(payloads) == set(FIXTURES)
    return run(make(Recorder({path: lambda _, body=body: httpx.Response(200, json=body)
                              for path, body in payloads.items()})))


def row(case, legs, equity=None):
    isolated = sum(D(p["margin"]) for p in legs if p["mgnMode"] == "isolated")
    upl = sum(D(p["upl"]) for p in legs)
    eq = case["cash"] + upl if equity is None else equity
    return {"ccy": case["ccy"], "eq": str(eq), "eqUsd": str(eq * case["usd"]), "cashBal": str(case["cash"] - isolated),
            "upl": str(upl), "liab": ""}


def value(fetch):
    return value_account(fetch, MARKET, CLASSES.get, lambda key: None)


@pytest.mark.parametrize("side", ["long", "short", "net"])
@pytest.mark.parametrize("mode", ["cross", "isolated"])
@pytest.mark.parametrize("case", [LINEAR, INVERSE], ids=["linear", "inverse"])
def test_swap_equity_margin_profit_and_exposure_are_counted_once(case, mode, side):
    seen = []
    for lever in ("10", "50"):
        legs = [leg(case, mode, side, lever)]
        fetch = account([row(case, legs)], legs)
        assert fetch.nav_quality is NavQuality.EXACT and fetch.detail["row_mismatches"] == []
        result = value(fetch)
        equity_usd = (case["cash"] + case["upl"]) * case["usd"]
        assert result.flags == [] and result.nav_quality == "exact" and result.nav_krw == equity_usd * KRW
        assert not [k for k in result.currencies if k.startswith("unattributed")]
        [derivative] = result.derivatives
        signed = case["exposure_usd"] * case["rate"] * (1 if side == "long" else -1)
        assert derivative["notional_krw"] == signed and derivative["side"] == ("long" if side == "long" else "short")
        assert derivative["upnl"] == case["upl"] and derivative["margin_mode"] == mode
        if mode == "isolated":
            assert derivative["margin"] == case["margin"]
            assert derivative["position_leverage"] == abs(signed) / (case["margin"] * case["usd"] * KRW)
        else:
            assert derivative["margin"] is None and derivative["position_leverage"] is None
            assert derivative["initial_margin_requirement"] == case["margin"]
        collateral = sum(x.exposure for x in result.leaves) - signed
        assert collateral == case["cash"] * case["usd"] * KRW
        seen.append((result.nav_krw, sum(x.exposure for x in result.leaves), derivative["notional_krw"]))
        assert aggregate(result.leaves, result.nav_krw, True, [], result.derivatives)["futures_gross"] == abs(signed)
    assert seen[0] == seen[1]


def test_isolated_margin_of_several_positions_is_summed_per_currency():
    linear = [leg(LINEAR, "isolated", "long", pos_id="1"), leg(LINEAR, "isolated", "short", pos_id="2"),
              leg(LINEAR, "cross", "long", pos_id="3")]
    inverse = [leg(INVERSE, "isolated", "short", pos_id="4")]
    fetch = account([row(LINEAR, linear), row(INVERSE, inverse)], linear + inverse)
    margins = {p.position_key: p.quantity for p in fetch.positions if p.extra.get("wallet") == "isolated_margin"}
    assert margins == {"isolated_margin:USDT": D(400), "isolated_margin:BTC": D("0.0007")}
    assert fetch.nav_quality is NavQuality.EXACT and value(fetch).nav_quality == "exact"


@pytest.mark.parametrize("change", [
    {"margin": "199"}, {"margin": ""}, {"mgnMode": "cross"}, {"ccy": "BTC"}, {"ccy": None}, {"instType": "FUTURES"},
])
def test_margin_that_does_not_explain_the_equity_stays_indeterminate(change):
    legs = [leg(LINEAR, "isolated", "long")]
    rows = [row(LINEAR, legs)]
    fetch = account(rows, [{**legs[0], **change}])
    assert fetch.nav_quality is NavQuality.INDETERMINATE and "USDT" in fetch.detail["row_mismatches"]


def test_margin_in_a_currency_without_a_balance_row_stays_indeterminate():
    legs = [leg(LINEAR, "isolated", "long")]
    fetch = account([row(LINEAR, legs)], legs + [leg(INVERSE, "isolated", "long", pos_id="2")])
    assert fetch.nav_quality is NavQuality.INDETERMINATE and fetch.detail["row_mismatches"] == ["BTC"]
