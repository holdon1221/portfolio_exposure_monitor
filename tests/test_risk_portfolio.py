import asyncio
import json
import math
import statistics
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal as D

import httpx
import pytest
from fastapi.testclient import TestClient

from portfolio_monitor.adapters.common import ParseError, ProviderError
from portfolio_monitor.api import create_app
from portfolio_monitor.auth import hash_password
from portfolio_monitor.collector import Collector
from portfolio_monitor.config import Settings
from portfolio_monitor.exposure.lookthrough import CRYPTO, STABLECOINS, Classification
from portfolio_monitor.exposure.valuation import Market as Rates, Quote, value_account
from portfolio_monitor.market.book import QuoteBook
from portfolio_monitor.models import AccountFetch, FetchStatus, InstrumentKey, NavQuality, Position, dumps
from portfolio_monitor.risk.clock import HORIZONS, ZONES
from portfolio_monitor.risk.estimate import VERSION, returns, usd_returns
from portfolio_monitor.risk.exposure import DOLLARS, Estimates, account_payload, contributions, entries, load_days, \
    modeled_volatility, record_day, summarize
from portfolio_monitor.risk.history import BTC_USD, BTC_USDT, OkxCandles, load_series, series_rows, settled_day
from portfolio_monitor.risk.portfolio import correlation, euler, market_volatility, portfolio_view
from portfolio_monitor.risk.updater import WON, eligible, price_keys
from portfolio_monitor.risk.verify import check
from portfolio_monitor.storage.db import connect, migrate
from portfolio_monitor.storage.replica import publish_replica
from test_risk import BY_ID, CALENDAR, NOW, built, estimated, key, ledger, market, newest, noise, world

__all__ = ["built", "ledger", "market", "world"]
SWAP = InstrumentKey("swap", "OKX", "BTC-USDT-SWAP")
SPEC = {"ctVal": "0.01", "ctMult": "1", "ctValCcy": "BTC", "ctType": "linear", "settleCcy": "USDT", "uly": "BTC-USDT",
        "instFamily": "BTC-USDT"}


def coin(symbol):
    return InstrumentKey("asset", "CRYPTO", symbol)


def points(horizon):
    return CALENDAR.clock(horizon, date(2026, 11, 30) if horizon == "monthly" else date(2026, 12, 18))


def accounts_of(**payloads):
    nav = sum(D(p["nav"]) for p in payloads.values())
    status = "ok" if all(p["status"] == "ok" for p in payloads.values()) else "indeterminate"
    return json.loads(dumps({**payloads, "*": {"nav": nav, "status": status, "usd_krw": "1400"}}))


def show(conn, accounts, horizon="weekly", account="*", at=NOW):
    estimates = Estimates(conn, horizon, {e.key for e in entries(accounts, account)})
    return portfolio_view(accounts, account, estimates, at)


def by_symbol(view):
    return {(r["symbol"], r["contract"]): r for r in view["components"]}


def test_candles_are_labelled_by_their_close_and_only_finished_traded_days_count(world):
    world.market.coins["BTC-USDT"][date(2026, 12, 24)] = "1"
    bars, oldest, reached = asyncio.run(world.history.okx.bars(BTC_USDT, date(2021, 10, 1)))
    assert max(bars) == date(2026, 12, 22) and oldest <= date(2021, 10, 1) and not reached
    assert bars[date(2026, 12, 1)] == D(world.market.coins["BTC-USDT"][date(2026, 12, 1)]).__str__().rstrip("0")
    bars, oldest, reached = asyncio.run(world.history.okx.bars(InstrumentKey("fx", "OKX", "USDG-USDT"), date(2021, 10, 1)))
    assert min(bars) == oldest == date(2025, 6, 11) and reached
    opened = [int(datetime(2026, 12, d, tzinfo=timezone.utc).timestamp() * 1000) for d in (3, 2, 1)]

    def served(rows, code="0"):
        client = OkxCandles(httpx.MockTransport(lambda r: httpx.Response(200, json={"code": code, "data": rows})))
        return asyncio.run(client.bars(BTC_USDT, None))[0]

    row = lambda at, volume="5", confirm="1": [str(at), "1", "1", "1", "2", volume, "5", "5", confirm]
    assert served([row(opened[0], confirm="0"), row(opened[1]), row(opened[2], "0")]) == {date(2026, 12, 3): "2"}
    for bad in ([row(opened[2]), row(opened[1])], [row(opened[0] + 3_600_000)], [["x"] * 9], [["1"]]):
        with pytest.raises(ParseError):
            served(bad)
    with pytest.raises(ProviderError):
        served([], "51001")


def test_crypto_days_close_before_the_common_cutoff():
    assert settled_day("OKX", datetime(2026, 12, 20, 0, 9, tzinfo=timezone.utc)) == date(2026, 12, 19)
    assert settled_day("OKX", datetime(2026, 12, 20, 0, 10, tzinfo=timezone.utc)) == date(2026, 12, 20)
    for horizon in HORIZONS:
        for cutoff, us in points(horizon):
            closed = datetime.combine(cutoff, time(), timezone.utc)
            assert datetime.combine(us, time(16), ZONES["US"]) < closed < datetime.combine(cutoff, time(15, 30), ZONES["XKRX"])


@pytest.mark.parametrize("horizon", HORIZONS)
def test_every_asset_type_uses_one_clock_and_genuine_dollar_values(world, horizon):
    world.held |= {SWAP, coin("USDT"), coin("USDC"), coin("USDG"), coin("NOPE")}
    world.run()
    clock, coins = points(horizon), world.market.coins
    index, spot = ([float(coins[s][c]) for c, _ in clock] for s in ("BTC-USD", "BTC-USDT"))
    usdt = [a / b for a, b in zip(index, spot)]
    found = {k: newest(world.conn, k, horizon) for k in (coin("BTC"), coin("USDT"), coin("USDC"), SWAP, WON, key("SPY"))}
    assert {f["window_end"] for f in found.values()} == {"2026-11-30" if horizon == "monthly" else "2026-12-18"}
    assert {len(f["days"]) for f in found.values()} == {HORIZONS[horizon] + 1}
    assert found[coin("BTC")]["days"] == [c.isoformat() for c, _ in clock]
    assert usd_returns(found[coin("BTC")]) == pytest.approx(returns(index))
    assert usd_returns(found[coin("USDT")]) == pytest.approx(returns(usdt))
    assert statistics.stdev(usd_returns(found[coin("USDT")])) > 0
    usdc = [float(coins["USDC-USDT"][c]) * u for (c, _), u in zip(clock, usdt)]
    assert usd_returns(found[coin("USDC")]) == pytest.approx(returns(usdc))
    mark = [float(coins["BTC-USDT-SWAP"][c]) for c, _ in clock]
    profit = [(b - a) * after / (a * before) for a, b, before, after in zip(mark, mark[1:], usdt, usdt[1:])]
    assert usd_returns(found[SWAP]) == pytest.approx(profit)
    assert usd_returns(found[WON]) == pytest.approx(returns([1 / float(world.market.rates[us]) for _, us in clock]))
    line = statistics.linear_regression(returns([float(world.market.bars[key("SPY")][us]) for _, us in clock]), profit)
    assert found[SWAP]["results"]["SP500"][0] == pytest.approx(line.slope, abs=1e-6)
    young = newest(world.conn, coin("USDG"), horizon)
    assert young["reason"] == "insufficient_history" and 0 < young["available"] < HORIZONS[horizon]
    assert "BTC-USD" not in [k.symbol for k in price_keys(WON)]


def test_an_unlisted_coin_has_a_reason_without_an_alert_and_an_exchange_outage_holds_nothing_back(world):
    world.held |= {coin("NOPE"), coin("USDT")}
    world.exchange.fail["BTC-USD"] = "50026"
    for hour in range(3):
        world.clock[0] = NOW + timedelta(hours=hour)
        world.run()
    assert "results" in newest(world.conn, key("LEV2"), "weekly")
    assert newest(world.conn, coin("BTC"), "weekly")["reason"] == "missing_usd_rate"
    alert = world.conn.execute("SELECT message FROM alerts WHERE alert_key = 'risk:history'").fetchone()[0]
    assert "BTC-USD (okx_50026)" in alert and "NOPE" not in alert
    world.exchange.fail.clear()
    world.clock[0] += timedelta(hours=1)
    world.run()
    assert "results" in newest(world.conn, coin("BTC"), "weekly")
    assert newest(world.conn, coin("NOPE"), "weekly")["reason"] == "no_price_history"


def test_a_missing_day_is_not_filled(world):
    clock = points("weekly")
    del world.market.coins["USDC-USDT"][clock[50][0]]
    world.held |= {coin("USDC")}
    world.run()
    assert newest(world.conn, coin("USDC"), "weekly")["reason"] == "missing_prices"
    assert "results" in newest(world.conn, coin("BTC"), "weekly")


def test_a_depegged_stablecoin_carries_its_loss(world):
    clock = points("weekly")
    day = clock[60][0]
    world.market.coins["USDC-USDT"][day] = str(D(world.market.coins["USDC-USDT"][day]) * D("0.9"))
    world.held |= {coin("USDC")}
    world.run()
    moves = usd_returns(newest(world.conn, coin("USDC"), "weekly"))
    assert moves[59] == pytest.approx(-0.1, abs=0.005) and moves[60] == pytest.approx(0.111, abs=0.005)


def test_updates_ask_for_one_page_and_new_weights_need_no_new_estimate(world):
    world.held |= {SWAP, coin("USDC")}
    world.run()
    asked, stored = len(world.exchange.calls), world.conn.execute("SELECT COUNT(*) FROM risk_estimates").fetchone()[0]
    a = account_payload([(coin("BTC"), D(100)), (key("LEV2"), D(900))], D(1000), "ok")
    b = account_payload([(coin("BTC"), D(900)), (key("LEV2"), D(100))], D(1000), "ok")
    first, second = (show(world.conn, accounts_of(a=p)) for p in (a, b))
    assert first["volatility_pct"] != second["volatility_pct"]
    assert by_symbol(first)["BTC", False]["volatility_pct"] == by_symbol(second)["BTC", False]["volatility_pct"]
    world.clock[0] = NOW + timedelta(minutes=61)
    world.run()
    assert len(world.exchange.calls) == asked
    world.clock[0], world.exchange.today = NOW + timedelta(days=1), date(2026, 12, 24)
    world.run()
    assert sorted(world.exchange.calls[asked:]) == ["BTC-USD", "BTC-USDT", "BTC-USDT-SWAP", "USDC-USDT"]
    assert world.conn.execute("SELECT COUNT(*) FROM risk_estimates").fetchone()[0] == stored
    assert load_series(world.conn, series_rows(world.conn)[BTC_USD]).covered_through == date(2026, 12, 23)


def reference(weights, series, per_year):
    names = list(weights)
    sigma = {(a, b): statistics.covariance(series[a], series[b]) for a in names for b in names}
    product = {a: sum(sigma[a, b] * weights[b] for b in names) for a in names}
    variance = sum(weights[a] * product[a] for a in names)
    return math.sqrt(variance * per_year), {a: weights[a] * product[a] / variance for a in names}


@pytest.mark.parametrize("horizon, per_year", [("monthly", 12), ("weekly", 52)])
def test_euler_contributions_match_an_explicit_covariance_matrix(ledger, horizon, per_year):
    count = HORIZONS[horizon]
    base = noise(1, count)
    moves = {"A": base, "B": [round(-0.6 * m + e, 6) for m, e in zip(base, noise(2, count, 0.01))], "C": noise(3, count),
             "D": [round(2 * m, 6) for m in base]}
    estimated(ledger, horizon, moves, noise(4, count))
    values = {"A": 700, "B": 300, "C": -200, "D": 100}
    view = show(ledger, accounts_of(a=account_payload([(key(s), D(v)) for s, v in values.items()], D(1000), "ok",
                                                      [(DOLLARS, D(100))])), horizon)
    total, shares = reference({s: v / 1000 for s, v in values.items()}, moves, per_year)
    rows = by_symbol(view)
    assert view["volatility_pct"] == pytest.approx(total * 100, rel=1e-6)
    for name, share in shares.items():
        row = rows[name, False]
        assert row["risk_pct"] == pytest.approx(share * 100, rel=1e-6)
        assert row["contribution_pct"] == pytest.approx(share * total * 100, rel=1e-6)
        assert row["marginal_pct"] * values[name] / 1000 == pytest.approx(row["contribution_pct"])
        assert row["volatility_pct"] == pytest.approx(statistics.stdev(moves[name]) * per_year ** 0.5 * 100, rel=1e-4)
    assert sum(r["risk_pct"] for r in view["components"]) == pytest.approx(100, abs=1e-9)
    assert sum(r["contribution_pct"] for r in view["components"]) == pytest.approx(view["volatility_pct"], abs=1e-9)
    assert rows["B", False]["risk_pct"] < 0 and rows["USD", False]["risk_pct"] == rows["USD", False]["volatility_pct"] == 0
    assert view["coverage"]["complete"] and view["coverage"]["unattributed"] == 0
    names = [l["symbol"] for l in view["correlation"]["labels"]]
    assert "USD" not in names
    for i, a in enumerate(names):
        for j, b in enumerate(names):
            assert view["correlation"]["rows"][i][j] == pytest.approx(statistics.correlation(moves[a], moves[b]), abs=1e-4)


def test_single_uncorrelated_and_hedged_portfolios():
    a, b = [0.02, -0.02, 0.02, -0.02] * 15, [0.03, 0.03, -0.03, -0.03] * 15
    total, (one,) = euler([(D(2), a)], "monthly")
    assert total == pytest.approx(2 * statistics.stdev(a) * 12 ** 0.5) and one[2] == pytest.approx(1)
    _, split = euler([(D("0.6"), a), (D("0.4"), b)], "monthly")
    assert [s[2] for s in split] == pytest.approx([0.5, 0.5])
    assert correlation([a, b])[0][1] == pytest.approx(0, abs=1e-12)
    assert euler([(D(1), a), (D(-1), a)], "monthly") == (0.0, [None, None])
    total, split = euler([(D(1), a), (D("-0.999"), a)], "monthly")
    assert [s[2] for s in split] == pytest.approx([1000, -999]) and sum(s[1] for s in split) == pytest.approx(total)
    assert euler([(D(1), [])], "monthly") == (0.0, [None]) and euler([], "monthly") == (None, [])


def test_dollar_cash_alone_has_no_variation_and_undefined_shares(ledger):
    estimated(ledger, "weekly", {"X": noise(1, 104)}, noise(2, 104))
    accounts = accounts_of(a=account_payload([], D(1000), "ok", [(DOLLARS, D(1000))]))
    view = show(ledger, accounts)
    assert view["volatility_pct"] == 0 and view["reason"] == "no_variation"
    assert view["components"][0]["risk_pct"] is None and view["coverage"]["complete"]
    summary = summarize(contributions(accounts, "a", BY_ID["SP500"], Estimates(ledger, "weekly", set()), NOW), accounts, "a", 0.0)
    assert summary["beta"] == 0 and summary["r2"] is None


def test_equity_only_figures_equal_the_previous_version(tmp_path):
    seen = []
    for version in ("risk-2026.2", VERSION):
        conn = connect(tmp_path / f"{version}.db")
        migrate(conn)
        base = noise(5, 104)
        moves = {"A": base, "B": [round(0.5 * m + e, 6) for m, e in zip(base, noise(6, 104))]}
        estimated(conn, "weekly", moves, base)
        conn.execute("DROP TRIGGER no_update_risk_estimates")
        conn.execute("UPDATE risk_estimates SET version = ?", (version,))
        payload = account_payload([(key("A"), D(600)), (key("B"), D(300)), (coin("BTC"), D(50))], D(1000), "ok",
                                  [(DOLLARS, D(50))], [(SWAP, D(500), None)])
        accounts = accounts_of(a=payload)
        keys = {e.key for e in entries(accounts, "a")}
        estimates = Estimates(conn, "weekly", keys)
        rows = contributions(accounts, "a", BY_ID["SP500"], estimates, NOW)
        seen.append(summarize(rows, accounts, "a", modeled_volatility(accounts, "a", estimates, NOW)))
        if version != VERSION:
            assert {r["symbol"]: r["reason"] for r in rows} == {"A": None, "B": None, "BTC": "crypto"}
            assert not seen[0]["complete"] and show(conn, accounts)["reason"] == "estimate_pending"
    for name in ("beta", "exposure", "r2", "benchmark_volatility_pct", "volatility_exposure_pct"):
        assert seen[0][name] == seen[1][name]
    assert not seen[1]["complete"]


def test_extended_beta_and_volatility_describe_one_return_series(world):
    world.held |= {SWAP, coin("USDT"), coin("USDC")}
    world.run()
    a = account_payload([(key("LEV2"), D(300)), (coin("USDT"), D(200)), (coin("BTC"), D(100))], D(700), "ok",
                        [(WON, D(100))], [(SWAP, D(-900), None)])
    b = account_payload([(key("LEV2"), D(100)), (key("360750", "XKRX"), D(150))], D(300), "ok", [(DOLLARS, D(50))],
                        [(SWAP, D(400), None)])
    accounts = accounts_of(a=a, b=b)
    weights = {(key("LEV2"), "*"): .4, (coin("USDT"), "*"): .2, (coin("BTC"), "*"): .1, (WON, "*"): .1, (SWAP, "*"): -.5,
               (key("360750", "XKRX"), "*"): .15}
    for horizon, per_year in (("weekly", 52), ("monthly", 12)):
        estimates = Estimates(world.conn, horizon, {e.key for e in entries(accounts, "*")})
        series = {k: usd_returns(estimates.at(k, NOW)) for k, _ in weights}
        total = [sum(w * series[k][t] for (k, _), w in weights.items()) for t in range(HORIZONS[horizon])]
        spy = returns([float(world.market.bars[key("SPY")][us]) for _, us in points(horizon)])
        line = statistics.linear_regression(spy, total)
        found = summarize(contributions(accounts, "*", BY_ID["SP500"], estimates, NOW), accounts, "*",
                          modeled_volatility(accounts, "*", estimates, NOW))
        assert float(found["beta"]) == pytest.approx(line.slope, abs=1e-8) and found["complete"]
        assert found["r2"] == pytest.approx(statistics.correlation(spy, total) ** 2, rel=1e-6)
        view = portfolio_view(accounts, "*", estimates, NOW)
        assert view["volatility_pct"] == pytest.approx(statistics.stdev(total) * per_year ** 0.5 * 100)
        rows = by_symbol(view)
        assert rows["BTC-USDT-SWAP", True]["exposure_pct"] == -50 and rows["BTC-USDT-SWAP", True]["capital_pct"] is None
        assert sum(r["capital_pct"] or 0 for r in rows.values()) == 100 and view["coverage"]["complete"]
        assert view["coverage"]["contracts"]["gross"] == 1300
        assert sum(r["risk_pct"] for r in rows.values()) == pytest.approx(100)
        own = portfolio_view(accounts, "b", estimates, NOW)
        assert by_symbol(own)["BTC-USDT-SWAP", True]["exposure_pct"] == pytest.approx(D(400) / 3)
        assert sum(r["risk_pct"] for r in own["components"] if r["risk_pct"] is not None) == pytest.approx(100)


def test_unmodeled_parts_are_listed_and_incomplete_nav_shows_no_total(world):
    world.held |= {coin("USDG"), coin("NOPE")}
    world.run()
    payload = account_payload([(key("LEV2"), D(500)), (coin("USDG"), D(200)), (coin("NOPE"), D(50)),
                               (InstrumentKey("fund", "SCRAPED", "F"), D(40))], D(1000), "ok",
                              [(InstrumentKey("cash", "FIAT", "JPY"), D(100)), (DOLLARS, D(60))],
                              [(InstrumentKey("swap", "OKX", "BTC-USD-SWAP"), D(300), "inverse_contract")])
    view = show(world.conn, accounts_of(a=payload), at=NOW + timedelta(minutes=1))
    rows = by_symbol(view)
    assert {k[0]: r["reason"] for k, r in rows.items() if r["reason"]} == {
        "USDG": "insufficient_history", "NOPE": "no_price_history", "F": "unsupported_instrument",
        "JPY": "unsupported_currency", "BTC-USD-SWAP": "inverse_contract"}
    assert all(rows[k]["volatility_pct"] is None and rows[k]["risk_pct"] is None for k in rows if rows[k]["reason"])
    cover = view["coverage"]
    assert not cover["complete"] and cover["unattributed"] == 50 and cover["contracts"]["modeled_pct"] == 0
    assert cover["capital"]["modeled"] == 560 and rows["LEV2", False]["capital_pct"] == 50
    assert view["volatility_pct"] == pytest.approx(rows["LEV2", False]["volatility_pct"] / 2)
    for nav, status in ((D(1000), "indeterminate"), (D(-5), "ok"), (D(0), "ok")):
        broken = show(world.conn, accounts_of(a=payload | {"nav": nav, "status": status}), at=NOW + timedelta(minutes=1))
        assert broken["volatility_pct"] is None and broken["reason"] == "incomplete_nav"
        assert all(r["risk_pct"] is None and r["exposure_pct"] is None for r in broken["components"])


def classify(k):
    return Classification(STABLECOINS if k.symbol in ("USDT", "USDC") else CRYPTO, entity=k.symbol)


def test_collateral_profit_and_debt_count_once_and_notional_stays_apart():
    wallet = lambda name, code, qty: Position(f"{name}:{code}", coin(code), D(qty), code, extra={"wallet": name})
    swap = lambda name, qty, spec, usd=None: Position(name, InstrumentKey("swap", "OKX", name), D(qty), "USDT", D(50000),
                                                      margin=D(900), upnl=D(-100),
                                                      extra={"instType": "SWAP", "spec": spec, "notionalUsd": usd})
    fetch = AccountFetch("o", FetchStatus.OK, NOW, NOW, cash={"USD": D(10)}, liabilities={"USDC": D(200)},
                         equity_reported={"USDT": D(9710)}, nav_quality=NavQuality.EXACT, detail={"crypto_exchange": True},
                         positions=[wallet("trading", "USDT", 4000), wallet("trading_upl", "USDT", -100),
                                    wallet("isolated_margin", "USDT", 1000), wallet("trading", "BTC", "0.1"),
                                    swap("BTC-USDT-SWAP", -20, SPEC, "10000"),
                                    swap("ETH-USDT-SWAP", 1, SPEC | {"ctValCcy": "ETH", "uly": "ETH-USDT"}, "9000"),
                                    swap("BTC-USD-SWAP", 1, SPEC | {"ctType": "inverse", "ctValCcy": "USD", "settleCcy": "BTC"}),
                                    swap("SOL-USDC-SWAP", 1, SPEC | {"ctValCcy": "SOL", "settleCcy": "USDC"}),
                                    swap("XRP-USDT-SWAP", 1, {"unavailable": "catalog_pending"}),
                                    Position("o1", InstrumentKey("option", "OKX", "O"), D(1), extra={"instType": "OPTION"})])
    rates = Rates({coin("BTC"): Quote(D(50000), "USDT", "live"), coin("USDC"): Quote(D(1), "USDT", "live")},
                  {"KRW": D(1), "USD": D(1400), "USDT": D(1400), "USDC": D(1400)})
    found = value_account(fetch, rates, classify, lambda k: None)
    payload = account_payload(found.holdings, found.nav_krw, "ok", found.balances, found.contracts)
    capital = {e.key.symbol: e.value / 1400 for e in entries({"o": payload}, "o") if not e.contract}
    assert capital == {"USDT": 4900, "BTC": 5000, "USD": 10, "USDC": -200}
    assert sum(capital.values()) == found.nav_krw / 1400 == 9710
    contracts = {e.key.symbol: (e.value, e.reason) for e in entries({"o": payload}, "o") if e.contract}
    assert contracts["BTC-USDT-SWAP"] == (-10000 * 1400, None)
    assert {k: r for k, (_, r) in contracts.items()} == {
        "BTC-USDT-SWAP": None, "ETH-USDT-SWAP": "notional_mismatch", "BTC-USD-SWAP": "inverse_contract",
        "SOL-USDC-SWAP": "unsupported_contract", "XRP-USDT-SWAP": "missing_contract_spec", "O": "unsupported_contract"}


def test_eligibility_covers_types_rather_than_holdings():
    assert all(map(eligible, (WON, coin("ANY"), key("ZZZ"), key("005930", "XKRX"), InstrumentKey("swap", "OKX", "SOL-USDT-SWAP"))))
    for refused in (InstrumentKey("swap", "OKX", "BTC-USD-SWAP"), InstrumentKey("futures", "OKX", "BTC-USDT-261225"),
                    InstrumentKey("cash", "FIAT", "JPY"), InstrumentKey("fund", "SCRAPED", "X"), DOLLARS, coin("bad/../x")):
        assert not eligible(refused)


def test_portfolio_endpoint_reads_the_replica(world, monkeypatch):
    monkeypatch.setattr("portfolio_monitor.api.utc_now", lambda: NOW + timedelta(hours=1))
    world.held |= {SWAP}
    world.run()
    payload = account_payload([(key("LEV2"), D(900)), (coin("BTC"), D(100))], D(1000), "ok", (), [(SWAP, D(-100), None)])
    record_day(world.conn, NOW + timedelta(minutes=5), {"a": payload, "*": {"nav": D(1000), "status": "ok", "usd_krw": D(1400)}})
    replica = world.path / "replica"
    replica.mkdir()
    publish_replica(world.path / "live" / "m.db", replica)
    client = TestClient(create_app(replica / "monitor.db", hash_password("long enough password"), "k" * 48),
                        base_url="https://testserver", client=("127.0.0.1", 1))
    assert client.get("/v1/risk/portfolio").status_code == 401
    client.post("/v1/login", json={"password": "long enough password"})
    body = client.get("/v1/risk/portfolio", params={"horizon": "weekly"}).json()
    assert body["version"] == VERSION and body["portfolio"]["reason"] is None
    market = body["market"]
    assert market["id"] == "SP500" and market["reason"] is None
    assert market["relative_volatility"] == pytest.approx(body["portfolio"]["volatility_pct"] / market["volatility_pct"])
    assert sum(r["risk_pct"] for r in body["portfolio"]["components"]) == pytest.approx(100)
    assert client.get("/v1/risk/portfolio", params={"horizon": "daily"}).status_code == 422
    assert client.get("/v1/risk/SP500", params={"horizon": "weekly"}).json()["securities"][0]["symbol"] == "LEV2"


def test_a_day_recorded_before_the_change_keeps_its_scope(ledger):
    estimated(ledger, "weekly", {"X": noise(1, 104)}, noise(2, 104))
    old = {"nav": "1000", "status": "ok", "positions": [["stock", "US", "X", "900"], ["swap", "OKX", "BTC-USDT-SWAP", None]]}
    record_day(ledger, NOW, {"a": old, "*": {"nav": "1000", "status": "ok"}})
    (at, accounts), = load_days(ledger)
    estimates = Estimates(ledger, "weekly", {key("X")})
    rows = contributions(accounts, "*", BY_ID["SP500"], estimates, at)
    assert {r["symbol"]: r["reason"] for r in rows} == {"X": None, "BTC-USDT-SWAP": "derivative"}
    assert portfolio_view(accounts, "*", estimates, at)["reason"] == "estimate_pending"


def test_the_check_reads_only_and_reports_no_amounts(world, monkeypatch):
    world.held |= {SWAP, coin("USDG")}
    monkeypatch.setattr("portfolio_monitor.risk.estimate.VERSION", "risk-2026.2")
    monkeypatch.setattr("portfolio_monitor.risk.updater.VERSION", "risk-2026.2")
    world.run()
    monkeypatch.undo()
    world.updater.done.clear()
    world.clock[0] = NOW + timedelta(minutes=1)
    world.run()
    payload = account_payload([(key("LEV2"), D(812345)), (coin("BTC"), D(100000)), (coin("USDG"), D(5000))], D(917345),
                              "ok", (), [(SWAP, D(-300000), None)])
    record_day(world.conn, NOW + timedelta(minutes=5), {"a": payload, "*": {"nav": D(917345), "status": "ok"}})
    changes = world.conn.total_changes
    text = "\n".join(check(connect(world.path / "live" / "m.db", readonly=True)))
    assert world.conn.total_changes == changes and "812345" not in text and "917345" not in text
    assert text.count("replay on identical observations: 5 of 5 stock estimates equal") == 2
    assert text.count("their sum is 100.000000%") == 4 and "crypto or stablecoin: insufficient_history 1" in text


def test_borrowed_coins_are_estimated_through_the_collector(world):
    payload = account_payload([(coin("BTC"), D(900))], D(700), "ok", [(coin("USDC"), D(-200))])
    record_day(world.conn, NOW - timedelta(minutes=1), {"a": payload, "*": {"nav": D(700), "status": "ok"}})
    settings = Settings(data_dir=world.path, secrets_file=world.path / "s.toml", accounts=())
    collector = Collector(settings, world.conn, {}, None, None, QuoteBook(), clock=lambda: NOW, risk=world.updater)

    async def scenario():
        collector.start_risk()
        await collector.risk_task

    asyncio.run(scenario())
    view = show(world.conn, accounts_of(a=payload))
    rows = by_symbol(view)
    assert view["coverage"]["complete"] and float(rows["USDC", False]["capital_pct"]) == pytest.approx(-200 / 7)
    series = {s: usd_returns(newest(world.conn, coin(s), "weekly")) for s in ("BTC", "USDC")}
    total, shares = reference({"BTC": 9 / 7, "USDC": -2 / 7}, series, 52)
    assert view["volatility_pct"] == pytest.approx(total * 100)
    assert rows["USDC", False]["risk_pct"] == pytest.approx(shares["USDC"] * 100)


def test_opposite_contracts_keep_their_gross_notional_and_a_refused_one_stays_apart(world):
    world.held |= {SWAP}
    world.run()
    a = account_payload([(coin("BTC"), D(100))], D(100), "ok", (), [(SWAP, D(500), None), (SWAP, D(-200), None)])
    b = account_payload([], D(100), "ok", [(DOLLARS, D(100))], [(SWAP, D(-300), None), (SWAP, D(40), "notional_mismatch")])
    accounts = accounts_of(a=a, b=b)
    view = show(world.conn, accounts)
    contracts = view["coverage"]["contracts"]
    assert contracts["gross"] == 1040 and contracts["net"] == 40 and contracts["modeled"] == 1000
    assert {r["reason"]: r["risk_pct"] for r in view["components"] if r["contract"]} == {None: 0, "notional_mismatch": None}
    assert view["volatility_pct"] == pytest.approx(by_symbol(view)["BTC", False]["volatility_pct"] / 2)
    record_day(world.conn, NOW + timedelta(minutes=1), accounts)
    assert "their sum is 100.000000%" in "\n".join(check(world.conn))


def test_a_silent_exchange_costs_one_timeout_and_stocks_come_first(world, monkeypatch):
    world.held |= {coin("USDC"), SWAP}
    order = []
    refresh = world.history.refresh

    async def watched(k, row, now):
        order.append(k)
        return await refresh(k, row, now)

    def silent(request):
        world.exchange.calls.append("x")
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(world.history, "refresh", watched)
    world.history.okx.http._client._transport = httpx.MockTransport(silent)
    world.run()
    venues = [k.venue for k in order]
    assert len(world.exchange.calls) == 1 
    assert set(venues[venues.index("OKX"):]) == {"OKX"}


@pytest.mark.parametrize("cash", [[], [(WON, D(0))], [(DOLLARS, D(0))], [(DOLLARS, D(10))], [(WON, D(0)), (DOLLARS, D(10))]])
@pytest.mark.parametrize("horizon", HORIZONS)
def test_riskless_or_empty_rows_never_stand_in_for_unestimated_holdings(world, horizon, cash):
    world.run()
    nav = D(1000) + sum(v for _, v in cash)
    accounts = accounts_of(a=account_payload([(key("YOUNG"), D(1000))], nav, "ok", cash))
    view = show(world.conn, accounts, horizon)
    assert view["volatility_pct"] is None and view["reason"] == "no_estimate" and not view["coverage"]["complete"]
    assert all(r["risk_pct"] is None for r in view["components"])
    estimates = Estimates(world.conn, horizon, {e.key for e in entries(accounts, "*")})
    found = summarize(contributions(accounts, "*", BY_ID["SP500"], estimates, NOW), accounts, "*",
                      modeled_volatility(accounts, "*", estimates, NOW))
    assert found["beta"] is None and found["r2"] is None and found["reason"] == "insufficient_history"


def test_a_fully_estimated_flat_position_keeps_its_zero(world):
    world.held |= {SWAP}
    world.run()
    accounts = accounts_of(a=account_payload([], D(100), "ok", [(DOLLARS, D(100))], [(SWAP, D(5), None), (SWAP, D(-5), None)]))
    view = show(world.conn, accounts)
    assert view["volatility_pct"] == 0 and view["reason"] == "no_variation" and view["coverage"]["complete"]


def test_unreadable_recorded_positions_do_not_stop_the_market_refresh(world):
    record_day(world.conn, NOW, {"*": {"nav": D(1), "status": "ok"}})
    world.conn.execute("UPDATE risk_days SET payload = x'00'")
    settings = Settings(data_dir=world.path, secrets_file=world.path / "s.toml", accounts=())
    collector = Collector(settings, world.conn, {}, None, None, QuoteBook(), clock=lambda: NOW, risk=world.updater)

    async def scenario():
        collector.start_risk()
        await collector.risk_task

    asyncio.run(scenario())
    assert "results" in newest(world.conn, WON, "weekly")


FUND = InstrumentKey("stock", "KRFUND", "F1")


def both(world, payload, horizon="weekly"):
    accounts = accounts_of(a=payload)
    estimates = Estimates(world.conn, horizon, {e.key for e in entries(accounts, "*")})
    beta = summarize(contributions(accounts, "*", BY_ID["SP500"], estimates, NOW), accounts, "*",
                     modeled_volatility(accounts, "*", estimates, NOW))
    return beta, show(world.conn, accounts, horizon)


@pytest.mark.parametrize("horizon", HORIZONS)
@pytest.mark.parametrize("positions, nav, cash, contracts, reason", [
    ([(FUND, D(990))], 1000, [(DOLLARS, D(10))], [], "unsupported_instrument"),
    ([(FUND, D(1000))], 1000, [], [], "unsupported_instrument"),
    ([(FUND, None)], 10, [(DOLLARS, D(10))], [], "unsupported_instrument"),
    ([], 10, [(DOLLARS, D(10))], [(SWAP, D(400), "inverse_contract")], "inverse_contract"),
    ([(FUND, D(500)), (key("YOUNG"), D(490))], 1000, [(DOLLARS, D(10))], [], "no_estimate"),
    ([], 1000, [(DOLLARS, D(10))], [], "no_estimate"),
    ([], 1000, [(DOLLARS, D(1000))], [(SWAP, D(400), "inverse_contract"), (SWAP, D(-400), "inverse_contract")], "inverse_contract"),
    ([(FUND, D(9989))], 10000, [(DOLLARS, D(10)), (WON, D(1))], [], "unsupported_instrument"),
    ([(key("YOUNG"), D(990))], 1000, [(DOLLARS, D(10))], [(SWAP, D(500), None), (SWAP, D(-500), None)], "insufficient_history"),
])
def test_unavailable_risk_is_never_a_zero(world, horizon, positions, nav, cash, contracts, reason):
    world.held |= {SWAP}
    world.run()
    beta, view = both(world, account_payload(positions, D(nav), "ok", cash, contracts), horizon)
    assert beta["beta"] is None and beta["exposure"] is None and beta["volatility_exposure_pct"] is None
    assert beta["reason"] == reason and not beta["complete"]
    assert view["volatility_pct"] is None and view["reason"] == "no_estimate" and not view["coverage"]["complete"]


@pytest.mark.parametrize("contracts", [[], [(SWAP, D(5), None), (SWAP, D(-5), None)]])
def test_an_estimated_zero_stays_a_zero(world, contracts):
    world.held |= {SWAP}
    world.run()
    beta, view = both(world, account_payload([], D(100), "ok", [(DOLLARS, D(100)), (WON, D(0))], contracts))
    assert beta["beta"] == 0 and beta["complete"] and beta["reason"] is None
    assert view["volatility_pct"] == 0 and view["reason"] == "no_variation" and view["coverage"]["complete"]


def test_an_unsupported_asset_beside_an_estimate_makes_the_beta_partial(world):
    world.run()
    beta, view = both(world, account_payload([(FUND, D(500)), (coin("BTC"), D(500))], D(1000), "ok"))
    assert beta["beta"] and not beta["complete"] and beta["coverage_pct"] == 100 and beta["nav_coverage_pct"] == 50
    assert view["volatility_pct"] > 0 and not view["coverage"]["complete"]


@pytest.mark.parametrize("a, b", [((100000, 100000), (40, 10)), ((1000, 900), (900, 1000))])
def test_a_gap_in_one_account_is_not_hidden_by_the_total(world, a, b):
    world.run()
    accounts = accounts_of(**{name: account_payload([], D(nav), "ok", [(DOLLARS, D(cash))])
                              for name, (nav, cash) in (("a", a), ("b", b))})
    estimates = Estimates(world.conn, "weekly", {DOLLARS})
    beta = summarize(contributions(accounts, "*", BY_ID["SP500"], estimates, NOW), accounts, "*")
    view = show(world.conn, accounts)
    assert beta["beta"] is None and not beta["complete"]
    assert view["volatility_pct"] is None and not view["coverage"]["complete"]


def test_dust_without_an_estimate_leaves_a_dollar_account_at_a_partial_zero(world):
    world.run()
    beta, view = both(world, account_payload([(FUND, D(1))], D(10000), "ok", [(DOLLARS, D(9999))]))
    assert beta["beta"] == 0 and not beta["complete"]
    assert view["volatility_pct"] == 0 and not view["coverage"]["complete"]


def test_a_missing_part_of_nav_makes_the_beta_partial(world):
    world.run()
    beta, view = both(world, account_payload([(key("LEV2"), D(800))], D(1000), "ok"))
    assert beta["beta"] and not beta["complete"] and not view["coverage"]["complete"]


def market_of(conn, accounts, horizon, account="*", at=NOW):
    estimates = Estimates(conn, horizon, {e.key for e in entries(accounts, account)})
    view = portfolio_view(accounts, account, estimates, at)
    return view, market_volatility(view, accounts, account, estimates, at, "SP500")


@pytest.mark.parametrize("horizon,count,per_year", [("weekly", 104, 52), ("monthly", 60, 12)])
def test_relative_volatility_divides_two_volatilities_of_the_same_weeks(ledger, horizon, count, per_year):
    a, b, spy = noise(1, count), noise(2, count), noise(3, count)
    estimated(ledger, horizon, {"A": a, "B": b}, spy)
    accounts = accounts_of(a=account_payload([(key("A"), D(700)), (key("B"), D(-300))], D(1000), "ok", [(DOLLARS, D(600))]))
    view, market = market_of(ledger, accounts, horizon)
    portfolio = statistics.stdev(0.7 * float(x) - 0.3 * float(y) for x, y in zip(a, b)) * math.sqrt(per_year)
    benchmark = statistics.stdev(float(x) for x in spy) * math.sqrt(per_year)
    assert market["volatility_pct"] == pytest.approx(benchmark * 100, rel=1e-6)
    assert market["relative_volatility"] == pytest.approx(portfolio / benchmark, rel=1e-6) and market["reason"] is None
    assert view["volatility_pct"] == pytest.approx(portfolio * 100, rel=1e-6)


def test_relative_volatility_is_unavailable_with_a_reason_rather_than_zero(ledger):
    estimated(ledger, "weekly", {"A": noise(1, 104)}, noise(3, 104))
    broken = accounts_of(a=account_payload([(key("A"), D(700))], D(1000), "indeterminate", [(DOLLARS, D(300))]))
    pending = accounts_of(a=account_payload([(key("Z"), D(700))], D(1000), "ok", [(DOLLARS, D(300))]))
    for accounts in (broken, pending):
        view, market = market_of(ledger, accounts, "weekly")
        assert market == {"volatility_pct": None, "relative_volatility": None, "reason": view["reason"]} and view["reason"]
    accounts = accounts_of(a=account_payload([(key("A"), D(700))], D(1000), "ok", [(DOLLARS, D(300))]))
    estimates = Estimates(ledger, "weekly", {key("A")})
    view = portfolio_view(accounts, "*", estimates, NOW)
    assert market_volatility(view, accounts, "*", estimates, NOW, "UNKNOWN")["reason"] == "benchmark_missing"
    cash = accounts_of(a=account_payload([], D(1000), "ok", [(DOLLARS, D(1000))]))
    view, market = market_of(ledger, cash, "weekly")
    assert view["volatility_pct"] == 0 and market["relative_volatility"] is None and market["reason"] == "benchmark_missing"
