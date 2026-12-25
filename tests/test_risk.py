import asyncio
import json
import random
import statistics
import zlib
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal as D
from fractions import Fraction

import httpx
import pytest
from fastapi.testclient import TestClient

from portfolio_monitor.adapters import common
from portfolio_monitor.adapters.common import ParseError, ProviderError
from portfolio_monitor.adapters.egress_connect import DEFAULT_HOSTS
from portfolio_monitor.adapters.kiwoom import KiwoomAdapter
from portfolio_monitor.adapters.toss import CANDLES, TossAdapter
from portfolio_monitor.api import create_app
from portfolio_monitor.auth import hash_password
from portfolio_monitor.classification.products import ProductLookup, load_products_text, record_products
from portfolio_monitor.classification.resolver import classifier_at, sync_listing_funds
from portfolio_monitor.classification.taxonomy import load_taxonomy
from portfolio_monitor.collector import Collector
from portfolio_monitor.config import AccountConfig, Settings
from portfolio_monitor.market.book import QuoteBook
from portfolio_monitor.models import AccountFetch, CashQuality, FetchStatus, InstrumentKey, NavQuality, Position, \
    dumps, iso
from portfolio_monitor.risk import history as risk_history
from portfolio_monitor.risk.clock import HORIZONS, ExchangeCalendar, UnknownSession, last_completed
from portfolio_monitor.risk.compare import category, compare, fit, last_known, out_of_sample, paired
from portfolio_monitor.risk.estimate import VERSION, Series, benchmark_volatility, estimate, load_benchmarks, observed, \
    ols, returns, sample
from portfolio_monitor.risk.exposure import Estimates, account_payload, contributions, load_days, modeled_volatility, \
    record_day, summarize
from portfolio_monitor.risk.history import FX_KEY, FedRates, OkxCandles, PriceHistory, load_series, released_day, series_rows, \
    settled_day
from portfolio_monitor.risk.updater import WON, RiskUpdater
from portfolio_monitor.snapshot import compute_snapshot, write_snapshot
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate
from portfolio_monitor.storage.replica import publish_replica

NOW = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
A1 = AccountConfig(id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", provider="kiwoom", type="general", label="K", secret="k")
A2 = AccountConfig(id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", provider="toss", type="brokerage", label="T", secret="t")
_, BENCHMARKS = load_benchmarks()
BY_ID = {b.id: b for b in BENCHMARKS}
CALENDAR = ExchangeCalendar()
KR_CLOSED, US_CLOSED = CALENDAR.closed["XKRX"], CALENDAR.closed["US"]


def key(symbol, venue="US"):
    return InstrumentKey("stock", venue, symbol)


def weekdays(first, last):
    day = first
    while day <= last:
        if day.weekday() < 5:
            yield day
        day += timedelta(days=1)


class Market:
    def __init__(self):
        rng = random.Random(7)
        self.days = list(weekdays(date(2021, 8, 2), date(2026, 12, 21)))
        us = [d for d in self.days if d not in US_CLOSED]
        kr = [d for d in self.days if d not in KR_CLOSED]
        moves = {d: rng.gauss(0.0004, 0.01) for d in us}
        self.rates = {d: f"{1300 + 60 * rng.random():.2f}" for d in us}
        self.bars = {}
        for i, b in enumerate(BENCHMARKS):
            self.bars[key(b.proxy)] = self.path(us, lambda d: moves[d] * (0.6 + i / 40) + rng.gauss(0, 0.004))
        spy = self.bars[key("SPY")]
        daily = dict(zip(us[1:], returns([float(spy[d]) for d in us])))
        self.bars[key("LEV2")] = self.path(us, lambda d: 2 * daily.get(d, 0))
        self.bars[key("INV3")] = self.path(us, lambda d: -3 * daily.get(d, 0))
        self.bars[key("YOUNG")] = {d: c for d, c in spy.items() if d >= date(2026, 1, 5)}
        self.bars[key("069500", "XKRX")] = self.path(kr, lambda d: rng.gauss(0, 0.01))
        won, last = {}, None
        for d in kr:
            prior = [u for u in us if u < d][-1:]
            if prior:
                won[d] = f"{float(spy[prior[0]]) * float(self.rates[prior[0]]):.8f}"
        self.bars[key("360750", "XKRX")] = won

        every = [date(2021, 3, 1) + timedelta(days=i) for i in range(2130)]
        usdt = {d: 1 + rng.gauss(0, 0.0005) for d in every}
        dollars = {d: float(c) * 400 for d, c in self.path(every, lambda d: rng.gauss(0.0005, 0.03)).items()}
        self.coins = {"BTC-USD": {d: f"{c:.4f}" for d, c in dollars.items()},
                      "BTC-USDT": {d: f"{c / usdt[d]:.4f}" for d, c in dollars.items()},
                      "BTC-USDT-SWAP": {d: f"{c / usdt[d] * (1 + rng.gauss(0, 0.0003)):.4f}" for d, c in dollars.items()},
                      "USDC-USDT": {d: f"{(1 + rng.gauss(0, 0.0004)) / usdt[d]:.6f}" for d in every},
                      "USDG-USDT": {d: f"{1 / usdt[d]:.6f}" for d in every if d >= date(2025, 6, 11)}}

    @staticmethod
    def path(days, move):
        price, out = 100.0, {}
        for d in days:
            price *= 1 + move(d)
            out[d] = f"{price:.6f}"
        return out


@pytest.fixture(scope="module")
def built():
    return Market()


@pytest.fixture
def market(built):
    copy = Market.__new__(Market)
    copy.rates, copy.bars = dict(built.rates), {k: dict(v) for k, v in built.bars.items()}
    copy.coins = {k: dict(v) for k, v in built.coins.items()}
    return copy


class Broker:
    def __init__(self, market):
        self.market, self.calls, self.tokens, self.fail, self.held = market, [], 0, {}, []

    def __call__(self, request):
        if request.url.path == "/oauth2/token":
            self.tokens += 1
            return httpx.Response(200, json={"access_token": f"t{self.tokens}", "expires_in": 864000})
        assert request.headers["authorization"] == f"Bearer t{self.tokens}"
        assert request.url.path == CANDLES
        q = request.url.params
        self.calls.append(q["symbol"])
        assert q["adjusted"] == "true" and q["interval"] == "1d"
        if q["symbol"] in self.fail:
            status, code = self.fail[q["symbol"]]
            return httpx.Response(status, json={"error": {"code": code}})
        found = next((v for k, v in self.market.bars.items() if k.symbol == q["symbol"]), None)
        if found is None:
            return httpx.Response(404, json={"error": {"code": "stock-not-found"}})
        currency = "KRW" if q["symbol"][0].isdigit() else "USD"
        days = sorted((d for d in found if "before" not in q or d.isoformat() <= q["before"][:10]), reverse=True)
        page = days[:int(q["count"])]
        rest = days[len(page):]
        rows = [{"timestamp": f"{d}T00:00:00+09:00", "closePrice": found[d], "volume": "10", "currency": currency}
                for d in page]
        return httpx.Response(200, json={"result": {
            "candles": rows, "nextBefore": f"{rest[0]}T00:00:00+09:00" if rest else None}})


class Exchange:
    paths = {"BTC-USD": "/api/v5/market/history-index-candles",
             "BTC-USDT-SWAP": "/api/v5/market/history-mark-price-candles"}

    def __init__(self, market):
        self.market, self.calls, self.fail, self.today = market, [], {}, date(2026, 12, 23)

    def __call__(self, request):
        q = request.url.params
        symbol = q["instId"]
        self.calls.append(symbol)
        assert request.url.path == self.paths.get(symbol, "/api/v5/market/history-candles")
        assert q["bar"] == "1Dutc" and "ok-access-key" not in request.headers
        code = self.fail.get(symbol) or (None if symbol in self.market.coins else "51001")
        if code:
            return httpx.Response(200, json={"code": code, "data": [], "msg": "x"})
        rows = []
        for day, close in sorted(self.market.coins[symbol].items(), reverse=True):
            opened = int(datetime.combine(day - timedelta(days=1), time(), timezone.utc).timestamp() * 1000)
            if day <= self.today and ("after" not in q or opened < int(q["after"])):
                volume = ["5", "5", "5"] if request.url.path.endswith("market/history-candles") else []
                rows.append([str(opened), close, close, close, close, *volume, "0" if day == self.today else "1"])
        return httpx.Response(200, json={"code": "0", "data": rows[:int(q["limit"])]})


def h10_page(rates, last):
    rows = [f'<tr><th id="r1" headers="a1"> {d.day}-{d:%b}-{d:%y} </th>\n<td headers="a2">{rates.get(d, "ND")}</td></tr>'
            for d in weekdays(min(rates), last)]
    return "<table>" + "".join(rows) + "</table>"


class Fed:
    def __init__(self, market):
        self.market, self.last, self.calls = market, date(2026, 12, 18), 0

    def __call__(self, request):
        self.calls += 1
        assert request.url.path == risk_history.H10
        return httpx.Response(200, text=h10_page(self.market.rates, self.last))


@pytest.fixture
def world(tmp_path, market, monkeypatch):
    monkeypatch.setattr(common, "_STATES", {})
    conn = connect(tmp_path / "live" / "m.db") if (tmp_path / "live").mkdir() is None else None
    migrate(conn)
    clock = [NOW]
    broker, fed = Broker(market), Fed(market)
    toss = TossAdapter("t", {"client_id": "c", "client_secret": "s"}, transport=httpx.MockTransport(broker),
                       clock=lambda: clock[0])
    for spacing in toss.state.spacing.values():
        spacing.min_interval = 0
    exchange = Exchange(market)
    candles = OkxCandles(httpx.MockTransport(exchange))
    candles.spacing.min_interval = 0
    history = PriceHistory(conn, toss, None, FedRates(httpx.MockTransport(fed)), candles)
    updater = RiskUpdater(conn, history, lambda: clock[0])
    held = {key("LEV2"), key("INV3"), key("YOUNG"), key("SPY"), key("360750", "XKRX"),
            InstrumentKey("asset", "CRYPTO", "BTC")}
    world = type("World", (), dict(conn=conn, clock=clock, broker=broker, fed=fed, exchange=exchange, market=market, toss=toss,
                                   updater=updater, history=history, held=held, path=tmp_path))
    world.run = staticmethod(lambda: asyncio.run(updater.run(held)))
    return world


def newest(conn, k, horizon):
    return Estimates(conn, horizon, {k}).at(k, datetime(2027, 1, 4, tzinfo=timezone.utc))


def test_ols_matches_independent_references():
    rng = random.Random(3)
    x = [rng.gauss(0, 0.03) for _ in range(60)]
    y = [0.002 + 1.3 * a + rng.gauss(0, 0.02) for a in x]
    beta, alpha, r2, error = ols(y, x)
    line = statistics.linear_regression(x, y)
    assert beta == pytest.approx(line.slope, rel=1e-12) and alpha == pytest.approx(line.intercept, rel=1e-10)
    assert r2 == pytest.approx(statistics.correlation(x, y) ** 2, rel=1e-12)
    fx, fy, n = [Fraction(a) for a in x], [Fraction(b) for b in y], 60
    det = n * sum(a * a for a in fx) - sum(fx) ** 2
    slope = (n * sum(a * b for a, b in zip(fx, fy)) - sum(fx) * sum(fy)) / det
    level = (sum(fy) - slope * sum(fx)) / n
    variance = sum((b - level - slope * a) ** 2 for a, b in zip(fx, fy)) / (n - 2) * n / det
    assert beta == pytest.approx(float(slope), rel=1e-12) and error == pytest.approx(float(variance) ** 0.5, rel=1e-10)
    assert ols([1.0, 2.0, 3.0], [1.0, 1.0, 1.0]) is None


def test_windows_hold_only_completed_periods():
    assert last_completed(date(2026, 12, 18), "weekly") == date(2026, 12, 11)
    assert last_completed(date(2026, 12, 19), "weekly") == date(2026, 12, 18)
    assert last_completed(date(2026, 12, 31), "monthly") == date(2026, 11, 30)
    assert last_completed(date(2027, 1, 1), "monthly") == date(2026, 12, 31)
    monthly = CALENDAR.clock("monthly", date(2026, 11, 30))
    assert len(monthly) == 61 and monthly[0] == (date(2021, 11, 30), date(2021, 11, 29))
    assert len(CALENDAR.clock("weekly", date(2026, 12, 18))) == 105


def test_registry_holds_the_approved_benchmarks():
    assert len(BENCHMARKS) == 32 and [sum(b.group == g for b in BENCHMARKS) for g in ("market", "sector", "industry")] \
        == [2, 11, 19]
    assert {BY_ID[i].proxy for i in ("REGIONAL_BANKS", "TRANSPORTATION", "HOME_CONSTRUCTION", "OIL_SERVICES", "SOFTWARE",
                                     "MEDICAL_EQUIPMENT", "REIT")} == {"KRE", "IYT", "ITB", "OIH", "IGV", "IHI", "RWR"}
    assert risk_history.FED.removeprefix("https://") in DEFAULT_HOSTS


def test_settled_days_and_release_times():
    assert settled_day("XKRX", datetime(2026, 12, 21, 11, 29, tzinfo=timezone.utc)) == date(2026, 12, 18)
    assert settled_day("XKRX", datetime(2026, 12, 21, 11, 30, tzinfo=timezone.utc)) == date(2026, 12, 21)
    assert settled_day("US", datetime(2026, 12, 21, 23, 0, tzinfo=timezone.utc)) == date(2026, 12, 18)
    assert settled_day("US", datetime(2026, 12, 22, 1, 30, tzinfo=timezone.utc)) == date(2026, 12, 21)
    assert released_day(datetime(2026, 12, 21, 20, 0, tzinfo=timezone.utc)) == date(2026, 12, 11)
    assert released_day(datetime(2026, 12, 21, 22, 30, tzinfo=timezone.utc)) == date(2026, 12, 18)


def test_backfill_then_one_request_a_day_on_one_token(world):
    world.run()
    assert world.broker.tokens == 1 and world.fed.calls == 1
    first = len(world.broker.calls)
    assert world.broker.calls.count("SPY") == 7 and world.broker.calls.count("YOUNG") == 2
    world.clock[0] += timedelta(hours=2)
    world.run()
    assert len(world.broker.calls) == first and world.fed.calls == 1
    for bars in world.market.bars.values():
        bars[date(2026, 12, 22)] = bars[max(bars)]
    world.clock[0] = datetime(2026, 12, 23, 3, 0, tzinfo=timezone.utc)
    world.run()
    daily = world.broker.calls[first:]
    assert len(daily) == len(set(daily)) == 37 and world.broker.tokens == 1 and world.fed.calls == 1


def test_expected_betas_for_leveraged_inverse_and_korean_funds(world):
    world.run()
    spy = newest(world.conn, key("SPY"), "weekly")["results"]["SP500"]
    assert spy[0] == pytest.approx(1) and spy[2] == pytest.approx(1)
    assert newest(world.conn, key("LEV2"), "weekly")["results"]["SP500"][0] == pytest.approx(2, abs=0.06)
    assert newest(world.conn, key("INV3"), "weekly")["results"]["SP500"][0] == pytest.approx(-3, abs=0.12)
    for horizon, count in HORIZONS.items():
        found = newest(world.conn, key("360750", "XKRX"), horizon)
        assert found["results"]["SP500"][0] == pytest.approx(1, abs=1e-6), horizon
        assert len(found["days"]) == count + 1 and found["alignment"] == "korean_close_common_clock"
    found = newest(world.conn, key("360750", "XKRX"), "weekly")
    assert found["days"][-1] == "2026-12-18" and found["rate_days"][-1] == "2026-12-17"


def points_in(horizon, first, last):
    end = last_completed(last + timedelta(days=40), horizon)
    return {cutoff: us for cutoff, us in CALENDAR.clock(horizon, end) if first <= cutoff <= last}


def test_the_clock_follows_both_exchange_calendars():
    weekly = points_in("weekly", date(2025, 9, 1), date(2026, 12, 23))
    assert weekly[date(2026, 12, 18)] == date(2026, 12, 17)
    assert weekly[date(2025, 10, 2)] == date(2025, 10, 1) and weekly[date(2025, 10, 10)] == date(2025, 10, 9)
    assert weekly[date(2025, 11, 28)] == date(2025, 11, 26)
    assert weekly[date(2026, 7, 16)] == date(2026, 7, 15) and date(2026, 7, 17) not in weekly
    assert weekly[date(2026, 4, 3)] == date(2026, 4, 2)
    monthly = points_in("monthly", date(2024, 1, 1), date(2026, 11, 30))
    assert monthly[date(2025, 12, 30)] == date(2025, 12, 29) and monthly[date(2026, 5, 29)] == date(2026, 5, 28)
    assert monthly[date(2024, 9, 30)] == date(2024, 9, 27) and monthly[date(2026, 8, 31)] == date(2026, 8, 28)
    for horizon, count in HORIZONS.items():
        clock = CALENDAR.clock(horizon, date(2026, 11, 30) if horizon == "monthly" else date(2026, 12, 18))
        assert len(clock) == count + 1 and all(us < cutoff for cutoff, us in clock)
        assert sorted(set(clock)) == clock


def record_calendar(conn, market, days, at=NOW):
    hour = "T00:00:00Z" if market == "KR" else "T14:30:00Z"
    repo.insert_calendar_version(conn, market, [[f"{d}{hour}", f"{d}T06:30:00Z"] for d in days], at)


def test_recorded_official_calendars_override_the_listed_closures(world):
    calendar = ExchangeCalendar()
    assert calendar.is_session("XKRX", date(2026, 12, 18)) and not calendar.is_session("XKRX", date(2026, 12, 25))
    record_calendar(world.conn, "KR", ["2026-12-17", "2026-12-21"])
    record_calendar(world.conn, "KR", ["2026-12-24", "2026-12-25"])
    calendar.refresh(world.conn)
    assert not calendar.is_session("XKRX", date(2026, 12, 18)) and calendar.is_session("XKRX", date(2026, 12, 25))
    assert calendar.clock("weekly", date(2026, 12, 18))[-1] == (date(2026, 12, 17), date(2026, 12, 16))
    with pytest.raises(UnknownSession):
        calendar.is_session("XKRX", date(2028, 1, 3))
    record_calendar(world.conn, "KR", ["2028-01-03", "2028-01-04"])
    calendar.refresh(world.conn)
    assert calendar.is_session("XKRX", date(2028, 1, 3))


def test_a_week_without_a_korean_session_is_skipped():
    calendar = ExchangeCalendar()
    calendar.recorded["XKRX"] = {date(2026, 9, d): False for d in range(21, 26)}
    clock = calendar.clock("weekly", date(2026, 10, 2))
    assert len(clock) == 105 and [c for c, _ in clock[-2:]] == [date(2026, 9, 18), date(2026, 10, 2)]


def test_missing_bars_never_move_the_clock():
    clock = CALENDAR.clock("weekly", date(2026, 12, 18))
    days = list(weekdays(date(2024, 11, 1), date(2026, 12, 18)))
    series = lambda days: Series("toss", "c", {d: str(10 + i % 7) for i, d in enumerate(days)}, True, date(2026, 12, 18))
    fx = series(days)
    whole = sample(series(days), "XKRX", clock, fx)
    assert whole["days"] == [c for c, _ in clock] and whole["rate_days"] == [us for _, us in clock]
    assert sample(series(days), "US", clock, None)["days"] == [us for _, us in clock]
    halted = sample(series([d for d in days if d not in (date(2026, 12, 17), date(2026, 12, 18))]), "XKRX", clock, fx)
    assert halted["days"][-1] == date(2026, 12, 16) and halted["early"] == 1
    assert halted["rate_days"] == whole["rate_days"]
    week = [d for d in days if not date(2026, 12, 14) <= d <= date(2026, 12, 18)]
    assert sample(series(week), "XKRX", clock, fx) == {"reason": "missing_prices", "available": 103}
    late = Series("fed", "c", fx.closes, True, date(2026, 12, 11))
    assert sample(series(days), "XKRX", clock, late)["reason"] == "missing_fx"


def test_two_cutoffs_may_share_one_us_session():
    monday, tuesday = date(2026, 12, 14), date(2026, 12, 15)
    assert observed([monday], [monday, monday]) == [monday, monday]
    assert observed([monday], [monday, tuesday]) == [monday, None]


def test_every_security_waits_for_the_exchange_rate_and_then_moves_together(world):
    world.fed.last = date(2026, 12, 11)
    world.run()
    ends = lambda: {newest(world.conn, k, "weekly").get("window_end") for k in world.held if k.kind == "stock"}
    assert ends() == {"2026-12-11"}
    assert "results" in newest(world.conn, key("360750", "XKRX"), "monthly")
    world.fed.last = date(2026, 12, 18)
    world.clock[0] += timedelta(hours=3)
    world.run()
    assert ends() == {"2026-12-18"} and "results" in newest(world.conn, key("360750", "XKRX"), "weekly")


def test_a_missing_exchange_rate_does_not_hold_us_estimates_back_for_long(world):
    world.fed.last = date(2026, 12, 11)
    world.clock[0] = datetime(2026, 12, 24, 3, 0, tzinfo=timezone.utc)
    world.run()
    assert "results" in newest(world.conn, key("LEV2"), "weekly")
    assert newest(world.conn, key("LEV2"), "weekly")["window_end"] == "2026-12-18"
    assert newest(world.conn, key("360750", "XKRX"), "weekly")["reason"] == "missing_fx"
    world.fed.last = date(2026, 12, 18)
    world.clock[0] += timedelta(hours=3)
    world.run()
    assert "results" in newest(world.conn, key("360750", "XKRX"), "weekly")


def test_a_late_security_is_pending_once_the_others_have_moved(world):
    world.run()
    world.held.add(key("SLOW"))
    world.market.bars[key("SLOW")] = dict(world.market.bars[key("LEV2")])
    world.broker.fail["SLOW"] = 500, "internal-error"
    world.run()
    assert newest(world.conn, key("LEV2"), "weekly")["window_end"] == "2026-12-18"
    assert newest(world.conn, key("SLOW"), "weekly") == {"reason": "estimate_pending"}


def test_a_calendar_that_disagrees_with_traded_days_raises_an_alert(world):
    message = lambda: world.conn.execute(
        "SELECT message FROM alerts WHERE alert_key = 'risk:calendar' AND resolved_at IS NULL").fetchone()
    world.run()
    assert message() is None
    record_calendar(world.conn, "KR", ["2026-12-10", "2026-12-14"])
    world.clock[0] += timedelta(hours=1)
    world.run()
    assert "XKRX 2026-12-11" in message()[0]


def test_unavailable_estimates_carry_reasons(world):
    del world.market.bars[key("LEV2")][date(2024, 12, 20)]
    for d in weekdays(date(2023, 5, 1), date(2023, 5, 31)):
        world.market.bars[key("LEV2")].pop(d, None)
    world.run()
    young = newest(world.conn, key("YOUNG"), "monthly")
    assert young["reason"] == "insufficient_history" and young["available"] == 10
    assert newest(world.conn, key("LEV2"), "monthly")["reason"] == "missing_prices"
    assert "results" in newest(world.conn, key("LEV2"), "weekly")
    spy = newest(world.conn, key("SPY"), "monthly")["results"]
    assert spy["REIT"] == "benchmark_history" and isinstance(spy["TRANSPORTATION"], list)
    assert isinstance(newest(world.conn, key("SPY"), "weekly")["results"]["REIT"], list)


def test_one_missing_benchmark_does_not_block_the_others(world):
    world.broker.fail["KIE"] = 500, "internal-error"
    world.run()
    found = newest(world.conn, key("LEV2"), "weekly")["results"]
    assert found["INSURANCE"] == "benchmark_missing" and isinstance(found["SP500"], list)
    alert = world.conn.execute("SELECT * FROM alerts WHERE alert_key = 'risk:history'").fetchone()
    assert "KIE" in alert["message"] and alert["resolved_at"] is None
    world.broker.fail.clear()
    world.clock[0] += timedelta(hours=1)
    world.run()
    assert isinstance(newest(world.conn, key("LEV2"), "weekly")["results"]["INSURANCE"], list)
    assert world.conn.execute("SELECT resolved_at FROM alerts WHERE alert_key = 'risk:history'").fetchone()[0]


def test_split_reloads_the_series_and_corrections_add_revisions(world):
    world.run()
    target = key("LEV2")
    before = newest(world.conn, target, "weekly")
    original = dict(world.market.bars[target])

    def next_day(day, bars):
        world.market.bars[target] = bars
        world.clock[0] = datetime(2026, 12, day, 3, 0, tzinfo=timezone.utc)
        calls = len(world.broker.calls)
        world.run()
        return world.broker.calls[calls:].count("LEV2")

    assert next_day(23, {d: f"{float(c) / 2:.6f}" for d, c in original.items()}) == 8
    after = newest(world.conn, target, "weekly")
    assert after["results"]["SP500"][0] == pytest.approx(before["results"]["SP500"][0], abs=1e-3)
    assert next_day(24, original) == 8
    assert newest(world.conn, target, "weekly") == before
    rows = world.conn.execute("""SELECT revision FROM risk_estimates e JOIN instruments USING (instrument_id)
                                 WHERE symbol = 'LEV2' AND horizon = 'weekly' ORDER BY revision""").fetchall()
    assert [r[0] for r in rows] == [0, 1, 2]
    with pytest.raises(Exception, match="append-only"):
        world.conn.execute("DELETE FROM risk_estimates")


def test_shorter_history_from_the_same_provider_is_refused(world):
    world.run()
    world.market.bars[key("LEV2")] = {d: f"{float(c) * 2:.6f}" for d, c in world.market.bars[key("LEV2")].items()
                                      if d >= date(2025, 1, 2)}
    world.clock[0] += timedelta(days=1)
    world.run()
    row = series_rows(world.conn)[key("LEV2")]
    assert row["error"] == "history_shrunk" and min(load_series(world.conn, row).days) < date(2021, 12, 1)


def with_kiwoom(world, calls):
    kiwoom = KiwoomAdapter("k", {"app_key": "a", "secret_key": "b"}, clock=lambda: world.clock[0],
                           transport=httpx.MockTransport(kiwoom_handler(world.full, calls)))
    for spacing in kiwoom.state.spacing.values():
        spacing.min_interval = 0
    world.history.kiwoom = kiwoom


def test_a_shorter_toss_history_never_replaces_the_fallback(world, built):
    world.full = Market.__new__(Market)
    world.full.bars = {k: dict(v) for k, v in built.bars.items()}
    with_kiwoom(world, [])
    world.run()
    world.market.bars[key("LEV2")] = {d: f"{float(c) * 2:.6f}" for d, c in built.bars[key("LEV2")].items()
                                      if d >= date(2026, 6, 1)}
    for day in (23, 24, 26):
        for bars in (*world.full.bars.values(), *world.market.bars.values()):
            bars[date(2026, 12, day - 1)] = bars[max(bars)]
        for hour in (3, 4, 5):
            world.clock[0] = datetime(2026, 12, day, hour, tzinfo=timezone.utc)
            world.run()
        row = series_rows(world.conn)[key("LEV2")]
        stored = load_series(world.conn, row)
        assert row["provider"] == "kiwoom" and row["failures"] == 0 and len(stored.days) > 1300
        assert stored.days[-1] == date(2026, 12, day - 1)


@pytest.mark.parametrize("fallback, days", [(True, 1), (False, 8)])
def test_a_reused_ticker_replaces_the_old_history(world, fallback, days):
    world.run()
    if fallback:
        world.full = world.market
        with_kiwoom(world, [])
    old = world.market.bars[key("LEV2")]
    world.market.bars[key("LEV2")] = {d: f"{float(c) * 3:.6f}" for d, c in old.items() if d >= date(2026, 11, 2)}
    start = world.clock[0]
    for hour in range(24, 24 * days + 28, 1 if fallback else 12):
        world.clock[0] = start + timedelta(hours=hour)
        world.run()
        if hour == 24:
            assert series_rows(world.conn)[key("LEV2")]["error"] == "history_shrunk"
    row = series_rows(world.conn)[key("LEV2")]
    assert load_series(world.conn, row).days[0] == date(2026, 11, 2)
    assert newest(world.conn, key("LEV2"), "weekly")["reason"] == "insufficient_history"


def test_a_lasting_rate_limit_moves_every_series_to_the_fallback(world):
    world.full = world.market
    with_kiwoom(world, [])
    for symbol in {k.symbol for k in world.market.bars}:
        world.broker.fail[symbol] = 429, "rate-limit-exceeded"
    for run in range(3):
        assert not any(r["provider"] == "kiwoom" for r in series_rows(world.conn).values())
        world.run()
        world.clock[0] += timedelta(hours=1)
    rows = {k: r for k, r in series_rows(world.conn).items() if k.kind == "stock"}
    assert len(rows) >= 33 and {r["provider"] for r in rows.values()} == {"kiwoom"}


def test_a_series_on_the_fallback_asks_toss_once_a_week(world):
    world.full = world.market
    with_kiwoom(world, [])
    world.broker.fail["LEV2"] = 404, "stock-not-found"
    world.run()
    asked = []
    for day in range(22, 32):
        world.clock[0] = datetime(2026, 12, day, 3, tzinfo=timezone.utc) + timedelta(days=1)
        world.broker.calls.clear()
        world.run()
        asked += [day] * ("LEV2" in world.broker.calls)
    assert asked == [25, 26]


def test_an_answer_without_settled_bars_keeps_the_stored_history(world):
    world.run()
    before = newest(world.conn, key("LEV2"), "weekly")
    world.market.bars[key("LEV2")] = {date(2026, 12, 23): "5"}
    world.clock[0] += timedelta(days=1)
    world.run()
    row = series_rows(world.conn)[key("LEV2")]
    assert row["error"] == "history_shrunk" and len(load_series(world.conn, row).days) > 1300
    assert newest(world.conn, key("LEV2"), "weekly") == before


def test_a_late_benchmark_postpones_the_new_window(world):
    friday_night = datetime(2026, 12, 19, 6, 0, tzinfo=timezone.utc)
    world.clock[0] = friday_night - timedelta(days=2)
    world.run()
    world.broker.fail["XLK"] = 500, "internal-error"
    for days, end in ((0, "2026-12-11"), (3, "2026-12-11"), (5, "2026-12-18")):
        world.clock[0] = friday_night + timedelta(days=days)
        world.run()
        found = newest(world.conn, key("LEV2"), "weekly")
        assert found["window_end"] == end and isinstance(found["results"]["SP500"], list)
        assert (found["results"]["XLK"] == "benchmark_missing") == (days == 5)


def test_an_unknown_symbol_gets_a_reason(world):
    world.held.add(key("GONE"))
    for _ in range(3):
        world.run()
        world.clock[0] += timedelta(hours=1)
    assert newest(world.conn, key("GONE"), "weekly")["reason"] == "no_price_history"


def test_a_rate_limit_counts_only_for_the_series_that_met_it(world):
    world.broker.fail["SPY"] = 429, "rate-limit-exceeded"
    world.run()
    rows = series_rows(world.conn)
    assert world.broker.calls == ["SPY"] and [k.symbol for k, r in rows.items() if r["failures"]] == ["SPY"]


def test_an_overdue_exchange_rate_release_is_reported_without_hammering(world):
    world.fed.last = date(2026, 12, 4)
    for _ in range(12):
        world.run()
        world.clock[0] += timedelta(hours=1)
    assert world.fed.calls == 4
    assert "h10_overdue" in world.conn.execute(
        "SELECT message FROM alerts WHERE alert_key = 'risk:history' AND resolved_at IS NULL").fetchone()[0]


def test_replica_picks_up_a_late_revision_of_the_previous_day(world):
    replica = world.path / "replica"
    replica.mkdir()
    night = datetime(2026, 12, 21, 23, 59, tzinfo=timezone.utc)
    nav = lambda value: {"*": {"nav": value, "status": "ok"}}
    record_day(world.conn, night, nav("1"))
    record_day(world.conn, night + timedelta(minutes=1), nav("3"))
    publish_replica(world.path / "live" / "m.db", replica)
    record_day(world.conn, night, nav("1.5"))
    publish_replica(world.path / "live" / "m.db", replica, rebuild=False)
    days = load_days(connect(replica / "monitor.db", readonly=True), "2026-12-01")
    assert [a["*"]["nav"] for _, a in days] == ["1.5", "3"]


def test_estimate_inputs_reproduce_the_result(world):
    world.run()
    found = newest(world.conn, key("LEV2"), "monthly")
    blob = world.conn.execute("SELECT payload FROM risk_inputs WHERE sha256 = ?", (found["benchmarks"],)).fetchone()[0]
    assert estimate(found, json.loads(zlib.decompress(blob))) == found["results"]


def kiwoom_handler(market, calls):
    def handle(request):
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"token": "k", "expires_dt": "20270101000000", "return_code": 0})
        body = json.loads(request.content)
        calls.append((request.headers["api-id"], body.get("stex_tp") or body["stk_cd"]))
        symbol = body["stk_cd"].removesuffix("_AL")
        if body.get("stex_tp") == "ND":
            return httpx.Response(200, json={"return_code": 7, "return_msg": "no data"})
        found = next(v for k, v in market.bars.items() if k.symbol == symbol)
        us = "stex_tp" in body
        days = sorted(found, reverse=True)
        start, size = int(request.headers.get("next-key", 0)), 100 if us else 600
        rows = [{"dt": f"{d:%Y%m%d}", "cur_prc": f"-{found[d]}", "acc_trde_qty" if us else "trde_qty": "5"}
                for d in days[start:start + size]]
        more = start + size < len(days)
        return httpx.Response(200, json={"return_code": 0, "result_list" if us else "stk_dt_pole_chart_qry": rows},
                              headers={"cont-yn": "Y", "next-key": str(start + size)} if more else {"cont-yn": "N"})
    return handle


def test_kiwoom_replaces_toss_for_a_whole_series(world):
    calls = []
    kiwoom = KiwoomAdapter("k", {"app_key": "a", "secret_key": "b"}, clock=lambda: world.clock[0],
                           transport=httpx.MockTransport(kiwoom_handler(world.market, calls)))
    for spacing in kiwoom.state.spacing.values():
        spacing.min_interval = 0
    world.history.kiwoom = kiwoom
    world.broker.fail |= {"LEV2": (404, "stock-not-found"), "360750": (404, "stock-not-found"),
                          "INV3": (500, "internal-error")}
    world.run()
    rows = series_rows(world.conn)
    assert rows[key("LEV2")]["provider"] == rows[key("360750", "XKRX")]["provider"] == "kiwoom"
    assert rows[key("INV3")]["provider"] is None and rows[key("INV3")]["failures"] == 1
    assert ("usa06012", "NY") in calls and ("ka10081", "360750_AL") in calls
    assert newest(world.conn, key("LEV2"), "weekly")["results"]["SP500"][0] == pytest.approx(2, abs=0.06)
    for hours in (1, 1):
        world.clock[0] += timedelta(hours=hours)
        world.run()
    assert series_rows(world.conn)[key("INV3")]["provider"] == "kiwoom"
    stored = load_series(world.conn, series_rows(world.conn)[key("LEV2")])
    world.broker.fail.clear()
    world.clock[0] += timedelta(days=1)
    world.run()
    assert series_rows(world.conn)[key("LEV2")]["provider"] == "kiwoom"
    world.clock[0] += timedelta(days=3)
    world.run()
    row = series_rows(world.conn)[key("LEV2")]
    assert row["provider"] == "toss" and set(load_series(world.conn, row).days) >= {d for d in stored.days if d > date(2021, 11, 1)}


def test_unsettled_and_untraded_bars_are_not_stored(world):
    world.market.bars[key("LEV2")][date(2026, 12, 22)] = "999"
    original = world.broker.__call__

    def handle(request):
        response = original(request)
        if request.url.params.get("symbol") == "INV3":
            body = response.json()
            for row in body["result"]["candles"]:
                if row["timestamp"].startswith("2026-12-1"):
                    row["volume"] = "0"
            return httpx.Response(200, json=body)
        return response

    world.toss.client._client = httpx.AsyncClient(base_url="https://openapi.tossinvest.com",
                                                  transport=httpx.MockTransport(handle))
    world.run()
    rows = series_rows(world.conn)
    assert load_series(world.conn, rows[key("LEV2")]).days[-1] == date(2026, 12, 21)
    assert not {d for d in load_series(world.conn, rows[key("INV3")]).days if date(2026, 12, 10) <= d <= date(2026, 12, 19)}


@pytest.mark.parametrize("text", ["", "<th>1-JAN-26</th><td>1400</td>", h10_page({date(2020, 1, 1): "9999"}, date(2026, 1, 1))])
def test_bad_exchange_rate_pages_are_refused(text):
    fed = FedRates(httpx.MockTransport(lambda r: httpx.Response(200, text=text)))
    with pytest.raises(ParseError):
        asyncio.run(fed.won(date(2019, 1, 1)))


def fetched(account, positions, at, quality=NavQuality.EXACT, cash="0"):
    return AccountFetch(account_id=account.id, status=FetchStatus.OK, requested_at=at, received_at=at,
                        cash={"KRW": D(cash)}, cash_quality=CashQuality.EXACT, nav_quality=quality, positions=positions)


def won(symbol, venue, value, kind="stock"):
    return Position(f"{venue}:{symbol}", InstrumentKey(kind, venue, symbol), D(1), "KRW", D(value), D(value))


def snapshot(conn, minute, first, second):
    for account in (A1, A2):
        repo.register_account(conn, account, minute)
    at = minute + timedelta(seconds=10)
    for fetch in (first(at), second(at)):
        repo.record_fetch(conn, fetch, minute, 0, at)
    boundary = minute + timedelta(seconds=50)
    snap = compute_snapshot(conn, [A1, A2], QuoteBook(), minute, boundary, boundary, lambda k: None,
                            timedelta(seconds=60), timedelta(seconds=60))
    write_snapshot(conn, snap, "timely", boundary, boundary)
    record_day(conn, minute, snap.risk)
    return snap


def two_accounts(conn, minute, quality=NavQuality.EXACT):
    swap = Position("SWAP:X", InstrumentKey("swap", "OKX", "BTC-USDT-SWAP"), D(1), "USDT")
    return snapshot(conn, minute,
                    lambda at: fetched(A1, [won("LEV2", "US", 1000), won("YOUNG", "US", 500), swap], at, cash="500"),
                    lambda at: fetched(A2, [won("LEV2", "US", 3000), won("INV3", "US", 1000)], at, quality, "4000"))


def test_exposure_uses_actual_value_direct_beta_and_full_nav(world):
    world.run()
    minute = NOW + timedelta(minutes=5)
    snap = two_accounts(world.conn, minute)
    assert "risk" not in snap.exposures["*"] and set(snap.exposures) == {"*", A1.id, A2.id}
    (at, accounts), = load_days(world.conn)
    keys = {key(s) for s in ("LEV2", "INV3", "YOUNG")} | {WON}
    estimates = Estimates(world.conn, "monthly", keys)
    rows = contributions(accounts, "*", BY_ID["SP500"], estimates, at)
    beta = {k.symbol: D(str(newest(world.conn, k, "monthly")["results"]["SP500"][0])) for k in (key("LEV2"), key("INV3"), WON)}
    total = summarize(rows, accounts, "*")
    assert total["exposure"] == 4000 * beta["LEV2"] + 1000 * beta["INV3"] + 4500 * beta["KRW"]
    assert D(accounts["*"]["nav"]) == 10000 and total["beta"] == total["exposure"] / 10000
    assert total["supported"] == 6 and total["estimated"] == 5 and not total["complete"]
    assert total["coverage_pct"] == total["nav_coverage_pct"] == 95
    one = summarize(contributions(accounts, A1.id, BY_ID["SP500"], estimates, at), accounts, A1.id)
    assert one["exposure"] == 1000 * beta["LEV2"] + 500 * beta["KRW"] and one["beta"] == one["exposure"] / 2000
    reasons = {(r["symbol"], r["reason"]) for r in rows if r["reason"]}
    assert reasons == {("YOUNG", "insufficient_history"), ("BTC-USDT-SWAP", "missing_contract_spec")}
    short = account_payload([(key("LEV2"), D(-100))], D(1000), "ok")
    rows = contributions({"a": short}, "a", BY_ID["SP500"], estimates, at)
    assert summarize(rows, {"a": short}, "a")["exposure"] == -100 * beta["LEV2"]


def test_beta_is_undefined_without_full_nav_and_estimates_expire(world):
    world.run()
    two_accounts(world.conn, NOW + timedelta(minutes=5), NavQuality.INDETERMINATE)
    (at, accounts), = load_days(world.conn)
    estimates = Estimates(world.conn, "weekly", {key("LEV2"), key("INV3"), key("YOUNG")})
    total = summarize(contributions(accounts, "*", BY_ID["SP500"], estimates, at), accounts, "*")
    assert total["beta"] is None and total["exposure"] is not None
    late = contributions(accounts, "*", BY_ID["SP500"], estimates, at + timedelta(days=60))
    assert {r["reason"] for r in late if r["symbol"] == "LEV2"} == {"estimate_expired"}
    gone = summarize(late, accounts, "*")
    assert gone["exposure"] is None and gone["beta"] is None and gone["reason"] == "no_estimate"
    leveraged = summarize([r for r in late if r["symbol"] == "LEV2"], accounts, "*")
    assert leveraged["reason"] == "estimate_expired"
    early = contributions(accounts, "*", BY_ID["SP500"], estimates, NOW - timedelta(days=1))
    assert {r["reason"] for r in early if r["symbol"] == "LEV2"} == {"estimate_pending"}


def test_only_the_last_minute_of_a_day_is_kept(world):
    for minute in (NOW, NOW + timedelta(minutes=1), NOW - timedelta(minutes=3)):
        record_day(world.conn, minute, {"*": {"nav": str(minute.minute), "status": "ok"}})
    assert [(at, a["*"]["nav"]) for at, a in load_days(world.conn)] == [(NOW + timedelta(minutes=1), "1")]


def test_api_serves_risk_from_the_replica(world, monkeypatch):
    monkeypatch.setattr("portfolio_monitor.api.utc_now", lambda: NOW + timedelta(hours=1))
    world.run()
    replica = world.path / "replica"
    replica.mkdir()
    two_accounts(world.conn, NOW + timedelta(minutes=5))
    publish_replica(world.path / "live" / "m.db", replica)
    two_accounts(world.conn, NOW + timedelta(minutes=6))
    publish_replica(world.path / "live" / "m.db", replica, rebuild=False)
    copy = connect(replica / "monitor.db", readonly=True)
    tables = {r[0] for r in copy.execute("SELECT name FROM sqlite_master")}
    assert "risk_prices" not in tables and "risk_inputs" not in tables
    client = TestClient(create_app(replica / "monitor.db", hash_password("long enough password"), "k" * 48),
                        base_url="https://testserver", client=("127.0.0.1", 1))
    assert client.get("/v1/risk").status_code == 401
    client.post("/v1/login", json={"password": "long enough password"})
    body = client.get("/v1/risk", params={"horizon": "weekly"}).json()
    assert body["as_of"].startswith("2026-12-22T03:06") and len(body["benchmarks"]) == 32
    assert body["excluded"] == {"missing_contract_spec": {"count": 1, "value": "0"}}
    detail = client.get("/v1/risk/SP500", params={"horizon": "weekly", "account": A2.id}).json()
    assert [s["symbol"] for s in detail["securities"]] == ["LEV2", "INV3", "KRW"]
    assert detail["securities"][0]["observations"] == 104 and detail["securities"][0]["account_label"] == "T"
    assert sum(D(s["exposure"]) for s in detail["securities"]) == D(detail["summary"]["exposure"])
    past = client.get("/v1/risk/SP500/history", params={"days": 366}).json()
    assert [(p["as_of"][:16], p["exposure"] is not None) for p in past["points"]] == [("2026-12-22T03:06", True)]
    assert client.get("/v1/risk/NOPE").status_code == 404


def test_risk_never_blocks_collection(world, monkeypatch):
    settings = Settings(data_dir=world.path, secrets_file=world.path / "s.toml", accounts=())
    collector = Collector(settings, world.conn, {}, None, None, QuoteBook(), clock=lambda: NOW, risk=world.updater)

    async def broken(held):
        raise RuntimeError("no")

    monkeypatch.setattr(world.updater, "run", broken)

    async def scenario():
        await collector.refresh_market()
        await collector.risk_task

    asyncio.run(scenario())
    monkeypatch.setattr("portfolio_monitor.collector.record_day", lambda *a: (_ for _ in ()).throw(ValueError()))
    assert collector.snapshot(NOW, "timely", NOW + timedelta(seconds=50))
    assert {r[0] for r in world.conn.execute("SELECT alert_key FROM alerts")} >= {"risk:update", "risk:positions"}


def bars_from(returns_, first="100"):
    prices = [D(first)]
    for r in returns_:
        prices.append(prices[-1] * (1 + D(str(r))))
    return prices


def estimated(conn, horizon, moves, benchmark, version=VERSION):
    clock = CALENDAR.clock(horizon, date(2026, 11, 30) if horizon == "monthly" else date(2026, 12, 18))
    vector = {"days": [], "benchmarks": {"SP500": {"provider": "toss", "closes": [str(p) for p in bars_from(benchmark)]}}}
    for symbol, returns_ in moves.items():
        found = {"days": [us.isoformat() for _, us in clock], "closes": [str(p) for p in bars_from(returns_)]}
        payload = found | {"benchmarks": "x", "results": estimate(found, vector)}
        if version == VERSION:
            payload["volatility"] = benchmark_volatility(vector, horizon)
        conn.execute("""INSERT INTO risk_estimates (instrument_id, horizon, window_end, revision, recorded_at, version,
                          inputs_sha256, payload) VALUES (?, ?, ?, 0, ?, ?, '', ?)""",
                     (repo.instrument_id(conn, key(symbol), NOW), horizon, clock[-1][1].isoformat(), iso(NOW), version,
                      repo.pack(payload)))


def view(conn, horizon, values, nav="1000", status="ok"):
    payload = json.loads(dumps(account_payload([(key(s), v if v is None else D(v)) for s, v in values.items()],
                                               None if nav is None else D(nav), status)))
    accounts = {"a": payload}
    estimates = Estimates(conn, horizon, {key(s) for s in values})
    rows = contributions(accounts, "a", BY_ID["SP500"], estimates, NOW)
    return summarize(rows, accounts, "a", modeled_volatility(accounts, "a", estimates, NOW))


def noise(seed, count, scale=0.03):
    rng = random.Random(seed)
    return [round(rng.gauss(0.002, scale), 6) for _ in range(count)]


@pytest.fixture
def ledger(tmp_path):
    conn = connect(tmp_path / "m.db")
    migrate(conn)
    return conn


@pytest.mark.parametrize("horizon, per_year", [("monthly", 12), ("weekly", 52)])
def test_portfolio_figures_equal_one_regression_of_the_portfolio_returns(ledger, horizon, per_year):
    count = HORIZONS[horizon]
    market = noise(1, count)
    moves = {"A": [round(1.4 * m + e, 6) for m, e in zip(market, noise(2, count))], "B": noise(3, count),
             "C": [round(0.7 * m + e, 6) for m, e in zip(market, noise(4, count, 0.01))],
             "INV": [round(-2 * m, 6) for m in market]}
    estimated(ledger, horizon, moves, market)
    values = {"A": "400", "B": "300", "C": "-150", "INV": "100"}
    found = view(ledger, horizon, values)
    series = [sum(float(D(v) / 1000) * moves[s][t] for s, v in values.items()) for t in range(count)]
    line = statistics.linear_regression(market, series)
    residual = [y - line.intercept - line.slope * x for x, y in zip(market, series)]
    r2 = 1 - sum(e * e for e in residual) / (statistics.variance(series) * (count - 1))
    sigma, total = (statistics.stdev(v) * per_year ** 0.5 for v in (market, series))
    assert float(found["beta"]) == pytest.approx(line.slope, rel=1e-6) and found["r2"] == pytest.approx(r2, rel=1e-6)
    assert found["benchmark_volatility_pct"] == pytest.approx(sigma * 100, rel=1e-6)
    assert found["volatility_exposure_pct"] == pytest.approx(abs(line.slope) * sigma * 100, rel=1e-6)
    assert found["volatility_exposure_pct"] == pytest.approx(found["r2"] ** 0.5 * total * 100, rel=1e-6)
    assert found["nav_coverage_pct"] == 95 and found["coverage_pct"] == 100
    singles = [view(ledger, horizon, {s: v}) for s, v in values.items()]
    assert sum(one["beta"] for one in singles) == found["beta"]
    average = sum(abs(float(v)) * one["r2"] for v, one in zip(values.values(), singles)) / 950
    assert abs(average - found["r2"]) > 0.05


def test_exact_and_absent_correlation(ledger):
    market = [0.02, -0.02, 0.02, -0.02] * 15
    moves = {"SAME": market, "TWICE": [2 * m for m in market], "MINUS": [-m for m in market],
             "NONE": [0.03, 0.03, -0.03, -0.03] * 15, "FLAT": [0.0] * 60}
    estimated(ledger, "monthly", moves, market)
    sigma = statistics.stdev(market) * 12 ** 0.5 * 100
    for symbol, beta, r2 in (("SAME", 1, 1), ("TWICE", 2, 1), ("MINUS", -1, 1), ("NONE", 0, 0)):
        found = view(ledger, "monthly", {symbol: "1000"})
        assert float(found["beta"]) == pytest.approx(beta, abs=1e-9) and found["r2"] == pytest.approx(r2, abs=1e-9)
        assert found["volatility_exposure_pct"] == pytest.approx(abs(beta) * sigma, abs=1e-6)
    flat = view(ledger, "monthly", {"FLAT": "1000"})
    assert flat["beta"] == 0 and flat["r2"] is None and flat["volatility_exposure_pct"] == 0
    hedged = view(ledger, "monthly", {"SAME": "500", "MINUS": "500"})
    assert float(hedged["beta"]) == pytest.approx(0, abs=1e-12) and hedged["r2"] is None
    half = view(ledger, "monthly", {"TWICE": "250"})
    assert float(half["beta"]) == pytest.approx(0.5) and half["r2"] == pytest.approx(1)


def test_volatility_exposure_separates_benchmarks_with_equal_beta(tmp_path):
    seen = []
    for name, scale in (("calm", 1), ("wild", 3)):
        conn = connect(tmp_path / f"{name}.db")
        migrate(conn)
        market = [scale * m for m in noise(5, 60, 0.01)]
        estimated(conn, "monthly", {"X": [1.2 * m for m in market]}, market)
        seen.append(view(conn, "monthly", {"X": "1000"}))
    assert float(seen[0]["beta"]) == pytest.approx(float(seen[1]["beta"]))
    assert seen[1]["volatility_exposure_pct"] == pytest.approx(3 * seen[0]["volatility_exposure_pct"])


def test_a_flat_benchmark_and_an_incomplete_nav_stay_unavailable(ledger):
    estimated(ledger, "monthly", {"X": noise(6, 60)}, [0.0] * 60)
    found = view(ledger, "monthly", {"X": "1000"})
    assert found["reason"] == "no_variation"
    fields = ("beta", "r2", "volatility_exposure_pct")
    assert [found[f] for f in fields] == [None] * 3
    estimated(ledger, "weekly", {"X": noise(7, 104)}, noise(8, 104))
    for nav, status in (("1000", "indeterminate"), (None, "ok"), ("0", "ok"), ("-5", "ok")):
        assert [view(ledger, "weekly", {"X": "1000"}, nav, status)[f] for f in fields] == [None] * 3


def test_partial_coverage_describes_only_the_modeled_part(ledger):
    market = noise(9, 104)
    estimated(ledger, "weekly", {"X": [round(m + e, 6) for m, e in zip(market, noise(10, 104))]}, market)
    whole, part = view(ledger, "weekly", {"X": "400"}), view(ledger, "weekly", {"X": "400", "NEW": "100", "ODD": None})
    assert part["r2"] == whole["r2"] and part["volatility_exposure_pct"] == whole["volatility_exposure_pct"]
    assert part["coverage_pct"] == 80 and part["nav_coverage_pct"] == 40 and not part["complete"]


def test_mixed_portfolio_agrees_across_accounts(world):
    world.run()
    minute = NOW + timedelta(minutes=5)
    snapshot(world.conn, minute,
             lambda at: fetched(A1, [won("LEV2", "US", 1000), won("360750", "XKRX", 2000)], at, cash="1000"),
             lambda at: fetched(A2, [won("INV3", "US", 500), won("360750", "XKRX", 1500)], at, cash="4000"))
    (at, accounts), = load_days(world.conn)
    for horizon, count in HORIZONS.items():
        estimates = Estimates(world.conn, horizon, {key("LEV2"), key("INV3"), key("360750", "XKRX"), WON})
        found = {a: summarize(contributions(accounts, a, BY_ID["SP500"], estimates, at), accounts, a,
                              modeled_volatility(accounts, a, estimates, at)) for a in ("*", A1.id, A2.id)}
        assert found["*"]["beta"] * 10000 == pytest.approx(found[A1.id]["beta"] * 4000 + found[A2.id]["beta"] * 6000)
        assert len({f["benchmark_volatility_pct"] for f in found.values()}) == 1
        assert found[A1.id]["r2"] > 0.8 and found["*"]["complete"]
        clock = [us for _, us in CALENDAR.clock(horizon, date(2026, 11, 30) if count == 60 else date(2026, 12, 18))]
        bars = world.market.bars
        spy = returns([float(bars[key("SPY")][d]) for d in clock])
        cash = returns([1 / float(world.market.rates[d]) for d in clock])
        total = [a * .1 + b * .05 + c * .35 + k * .5 for a, b, c, k in zip(
            *(returns([float(bars[key(s)][d]) for d in clock]) for s in ("LEV2", "INV3")), spy, cash)]
        line = statistics.linear_regression(spy, total)
        assert float(found["*"]["beta"]) == pytest.approx(line.slope, abs=1e-6)
        assert found["*"]["r2"] == pytest.approx(statistics.correlation(spy, total) ** 2, abs=1e-6)


def test_earlier_estimates_keep_their_method_and_show_no_r2(ledger):
    market = noise(11, 104)
    estimated(ledger, "weekly", {"X": market}, market, version="risk-2026.1")
    old = view(ledger, "weekly", {"X": "1000"})
    assert float(old["beta"]) == pytest.approx(1) and old["r2"] is None and old["volatility_exposure_pct"] is None
    row = dict(ledger.execute("SELECT * FROM risk_estimates").fetchone())
    payload = json.loads(zlib.decompress(row["payload"])) | {"volatility": {"SP500": 0.2}}
    ledger.execute("""INSERT INTO risk_estimates (instrument_id, horizon, window_end, revision, recorded_at, version,
                        inputs_sha256, payload) VALUES (?, 'weekly', '2026-12-04', 0, ?, ?, '', ?)""",
                   (row["instrument_id"], iso(NOW + timedelta(hours=2)), VERSION, repo.pack(payload)))
    estimates = Estimates(ledger, "weekly", {key("X")})
    assert estimates.basis(NOW) == ("risk-2026.1", None) and estimates.at(key("X"), NOW)["version"] == "risk-2026.1"
    later = NOW + timedelta(hours=3)
    assert estimates.basis(later) == (VERSION, "2026-12-04") and estimates.at(key("X"), later)["version"] == VERSION
    ledger.execute("""INSERT INTO risk_estimates (instrument_id, horizon, window_end, revision, recorded_at, version,
                        inputs_sha256, payload) VALUES (?, 'weekly', '2026-12-04', 1, ?, 'risk-2026.1', '', ?)""",
                   (row["instrument_id"], iso(NOW + timedelta(hours=4)), repo.pack(payload)))
    rolled_back = Estimates(ledger, "weekly", {key("X")})
    assert rolled_back.basis(later)[0] == VERSION
    assert rolled_back.at(key("X"), NOW + timedelta(hours=5))["version"] == "risk-2026.1"


def test_alignment_check_reads_stored_prices_only(world):
    world.run()
    calls = len(world.broker.calls)
    changes = world.conn.total_changes
    text = compare(connect(world.path / "live" / "m.db", readonly=True), date(2026, 12, 21))
    assert len(world.broker.calls) == calls and world.conn.total_changes == changes
    assert "XKRX sessions against traded days of 069500: no difference" in text
    assert "Imported index compositions without a factor: none" in text
    split = text.index("Median per class") if "Median per class" in text else len(text)
    betas = {tuple(line[42:67].split()): line[67:].split() for line in text[:split] if line[42:48] in ("360750", "LEV2  ")
             and ("weekly" in line or "monthly" in line)}
    calendar, per_market, common = (float(betas["360750", "SPY", "weekly"][i]) for i in (0, 2, 4))
    assert common == per_market == 1 and calendar < 0.95
    assert float(betas["LEV2", "SPY", "monthly"][4]) == pytest.approx(2, abs=0.1)
    tested = [line.split()[-3:] for line in text if line[42:48] == "360750" and "SPY   common" in line]
    assert float(tested[0][2]) < 0.001 < float(tested[0][0])


METHODS = ("calendar", "per_market", "common")


def weekly_points(security, venue, market, fx, count=140):
    clock = CALENDAR.clock("weekly", date(2026, 12, 18), count)
    return clock, {m: paired(m, security, venue, market, fx, "weekly", clock) for m in METHODS}


def test_alignment_check_uses_nothing_published_after_the_hedge_starts(built):
    spy = {d: float(c) for d, c in built.bars[key("SPY")].items()}
    whole = lambda bars: Series("t", "c", {d: str(c) for d, c in bars.items()}, True, date(2026, 12, 21))
    zone = {"US": risk_history.NEW_YORK, "XKRX": risk_history.SEOUL}
    settled = lambda venue, d: datetime.combine(d, time(20, 30), zone[venue])
    released = lambda d: datetime.combine(d - timedelta(days=d.weekday()) + timedelta(days=8), time(17), zone["US"])
    for venue, symbol in (("XKRX", "360750"), ("US", "LEV2")):
        own = {d: float(c) for d, c in built.bars[key(symbol, venue)].items()}
        clock, points = weekly_points(whole(own), venue, whole(spy), whole(built.rates))
        for target in METHODS[::2]:
            for start in range(106, 136, 3):
                begins = points[target][start].traded
                end = last_known(points, start, begins)
                assert 104 <= end < start and start - end <= 2
                shock = lambda bars, at: {d: float(c) * (1 + (d.toordinal() % 97) / 100 if at(d) > begins else 1)
                                          for d, c in bars.items()}
                _, moved = weekly_points(whole(shock(own, lambda d: settled(venue, d))), venue,
                                         whole(shock(spy, lambda d: settled("US", d))), whole(shock(built.rates, released)))
                assert last_known(moved, start, begins) == end
                for m in METHODS:
                    assert fit(points[m][end - 104:end + 1]) == fit(moved[m][end - 104:end + 1])


def test_alignment_check_waits_for_the_exchange_rate_release(built):
    series = lambda bars: Series("t", "c", dict(bars), True, date(2026, 12, 21))
    clock, points = weekly_points(series(built.bars[key("360750", "XKRX")]), "XKRX", series(built.bars[key("SPY")]),
                                  series(built.rates))
    monday = datetime(2026, 12, 14, 12, tzinfo=risk_history.NEW_YORK)
    at = next(i for i, (cutoff, _) in enumerate(clock) if cutoff == date(2026, 12, 11))
    assert last_known(points, at + 1, monday) == at - 1
    assert last_known(points, at + 1, monday + timedelta(days=1, hours=4)) == at - 1
    assert last_known(points, at + 1, monday + timedelta(days=1, hours=5)) == at
    missing = points | {"calendar": [None if i == at - 5 else p for i, p in enumerate(points["calendar"])]}
    assert last_known(missing, at + 1, monday) is None


def test_alignment_check_hedge_ratios_match_a_separate_calculation(built):
    series = lambda bars: Series("t", "c", dict(bars), True, date(2026, 12, 21))
    _, points = weekly_points(series(built.bars[key("LEV2")]), "US", series(built.bars[key("XLK")]), None, 264)
    held, left = [], []
    target = points["common"]
    for start in range(106, 261, 4):
        end = max(e for e in range(start) if all(p.published <= target[start].traded for m in METHODS
                                                 for p in points[m][:e + 1]))
        past = [returns([p[i] for p in target[end - 104:end + 1]]) for i in (0, 1)]
        gain = [target[start + 4][i] / target[start][i] - 1 for i in (0, 1)]
        held.append(gain[0])
        left.append(gain[0] - statistics.linear_regression(past[1], past[0]).slope * gain[1])
    count, ratio = out_of_sample(points, target)
    assert count == len(held) == 39
    assert ratio["common"] == pytest.approx(statistics.variance(left) / statistics.variance(held))


def test_alignment_check_reads_the_classes_production_uses(ledger):
    info = {key("390390", "XKRX"): ("KODEX 미국반도체", D(1)), key("453640", "XKRX"): ("KODEX 미국S&P500헬스케어", D(1)),
            key("RXL"): ("ProShares Ultra Health Care", D(2)), key("USD"): ("ProShares Ultra Semiconductors", D(2)),
            key("SH"): ("ProShares Short S&P500", D(-1)), key("QLD"): ("ProShares Ultra QQQ", None),
            key("900001", "XKRX"): ("SYN 미국S&P500(H)", D(1)), key("900002", "XKRX"): ("SYN 은행", D(1)),
            key("900003", "XKRX"): ("SYN 골드선물(H)", D(1)), key("VTI"): ("Vanguard Total", D(1)),
            key("900004", "XKRX"): ("SYN 미국달러선물", D(1)), key("900005", "XKRX"): ("SYN 미국채10년선물", D(1))}
    tracked = {key("900003", "XKRX"): ("S&P GSCI Gold Index(TR)", None)}
    taxonomy = load_taxonomy()
    sync_listing_funds(ledger, taxonomy, set(info), dict.fromkeys(info, True), NOW, info, tracked, {})
    products = load_products_text(taxonomy, """[[product]]
kind = "stock"
venue = "US"
symbol = "TQQQ"
type = "index"
multiple = "3"
index = "NASDAQ 100"
document = "https://example.com/doc"
statement = "three times"
document_date = "2026-12-01"
""")
    record_products(ledger, products, NOW)
    for symbol, venue in (("AAPL", "US"), ("005930", "XKRX")):
        repo.insert_classification(ledger, repo.instrument_id(ledger, key(symbol, venue), NOW),
                                   {"taxonomy_version": taxonomy.version, "asset_class": "Equity", "source": "toss",
                                    "evidence": {}, "confidence": D(1), "valid_from": NOW}, NOW)
    classify, lookup = classifier_at(ledger, NOW, NOW), ProductLookup(ledger, NOW)
    found = {s: category(key(s, v), classify, lookup, None, {key("SPY")}) for s, v in (
        *((k.symbol, k.venue) for k in info), ("TQQQ", "US"), ("AAPL", "US"), ("005930", "XKRX"), ("SPY", "US"),
        ("NEW", "US"))}
    geared = "Leveraged or inverse ETF"
    assert found == {
        "390390": ("Korean ETF, US index, unhedged", "factor 1"), "453640": ("Korean ETF, US index, unhedged", "factor 1"),
        "RXL": (geared, "factor 2"), "USD": (geared, "factor 2"), "SH": (geared, "factor -1"), "QLD": (geared, ""),
        "900001": ("Korean ETF, US index, hedged", "factor 1"), "TQQQ": (geared, "factor 3"),
        "900002": ("Korean ETF, domestic or other index", "factor 1"), "VTI": ("US ETF", "factor 1"),
        **{s: ("Korean ETF, domestic or other index", "factor 1") for s in ("900003", "900004", "900005")}, "AAPL": ("US stock", ""),
        "005930": ("Korean stock", ""), "SPY": ("US ETF", ""), "NEW": ("Not classified", "")}


def test_alignment_check_refuses_an_unpublished_exchange_rate():
    clock = CALENDAR.clock("weekly", date(2026, 12, 18))
    days = {d: "10" for d in weekdays(date(2024, 11, 1), date(2026, 12, 18))}
    whole, late = (Series("t", "c", {d: c for d, c in days.items() if d <= end}, True, end)
                   for end in (date(2026, 12, 18), date(2026, 12, 11)))
    for method in ("calendar", "per_market", "common"):
        assert paired(method, whole, "XKRX", whole, whole, "weekly", clock)[-1][:2] == (1, 10)
        assert paired(method, whole, "XKRX", whole, late, "weekly", clock)[-1] is None


def test_a_stale_window_or_other_benchmark_data_is_never_mixed_in(ledger):
    market = noise(13, 104)
    estimated(ledger, "weekly", {"X": market, "Y": market}, market)
    row = dict(ledger.execute("""SELECT e.* FROM risk_estimates e JOIN instruments USING (instrument_id)
                                 WHERE symbol = 'X'""").fetchone())
    payload = json.loads(zlib.decompress(row["payload"]))

    def add(window_end, revision, benchmarks):
        ledger.execute("""INSERT INTO risk_estimates (instrument_id, horizon, window_end, revision, recorded_at,
                            version, inputs_sha256, payload) VALUES (?, 'weekly', ?, ?, ?, ?, '', ?)""",
                       (row["instrument_id"], window_end, revision, iso(NOW), VERSION,
                        repo.pack(payload | {"benchmarks": benchmarks})))

    add(row["window_end"], 1, "z")
    mixed = view(ledger, "weekly", {"X": "500", "Y": "500"})
    assert mixed["beta"] is not None and mixed["r2"] is None and mixed["volatility_exposure_pct"] is None
    add("2026-12-25", 0, "x")
    moved = view(ledger, "weekly", {"X": "500", "Y": "500"})
    assert moved["estimated"] == 1 and moved["reason"] is None and moved["coverage_pct"] == 50
    assert Estimates(ledger, "weekly", {key("Y")}).at(key("Y"), NOW) == {"reason": "estimate_pending"}


FRIDAY_NIGHT = datetime(2026, 12, 19, 6, 0, tzinfo=timezone.utc)


def test_a_failing_security_is_waited_for_only_until_its_third_failure(world):
    world.fed.last = date(2026, 12, 18)
    world.clock[0] = FRIDAY_NIGHT - timedelta(days=2)
    world.run()
    world.broker.fail["INV3"] = 500, "internal-error"
    ends = []
    for hour in range(4):
        world.clock[0] = FRIDAY_NIGHT + timedelta(hours=hour)
        world.run()
        ends.append(newest(world.conn, key("LEV2"), "weekly")["window_end"])
    assert ends == ["2026-12-11", "2026-12-11", "2026-12-18", "2026-12-18"]
    assert newest(world.conn, key("INV3"), "weekly") == {"reason": "estimate_pending"}


def test_a_started_window_is_kept_when_a_new_holding_fails(world):
    world.clock[0] = FRIDAY_NIGHT
    world.run()
    world.held.add(key("SLOW"))
    world.broker.fail["SLOW"] = 500, "internal-error"
    world.market.bars[key("LEV2")] = {d: f"{float(c) * 2:.6f}" for d, c in world.market.bars[key("LEV2")].items()}
    for bars in world.market.bars.values():
        bars[date(2026, 12, 21)] = bars[max(d for d in bars if d < date(2026, 12, 21))]
    world.clock[0] = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
    world.run()
    ends = world.conn.execute("""SELECT window_end FROM risk_estimates JOIN instruments USING (instrument_id)
                                 WHERE symbol = 'LEV2' AND horizon = 'weekly' ORDER BY recorded_at""").fetchall()
    assert [r[0] for r in ends] == ["2026-12-18", "2026-12-18"]


def test_a_lasting_spy_failure_leaves_the_other_benchmarks_working(world):
    world.clock[0] = FRIDAY_NIGHT - timedelta(days=2)
    world.run()
    world.broker.fail["SPY"] = 500, "internal-error"
    world.clock[0] = FRIDAY_NIGHT + timedelta(days=5)
    world.run()
    found = newest(world.conn, key("LEV2"), "weekly")
    assert found["window_end"] == "2026-12-18" and found["results"]["SP500"] == "benchmark_missing"
    assert isinstance(found["results"]["NDX"], list)


@pytest.mark.parametrize("benchmarks_only", [False, True])
def test_an_outage_of_every_benchmark_keeps_the_last_estimates(world, benchmarks_only):
    world.clock[0] = FRIDAY_NIGHT - timedelta(days=2)
    world.run()
    held = [k for k in world.held if k.kind == "stock"]
    before = {(k, h): newest(world.conn, k, h) for k in held for h in HORIZONS}
    assert before[key("360750", "XKRX"), "weekly"]["window_end"] == "2026-12-11"
    down = {b.proxy for b in BENCHMARKS} if benchmarks_only else {k.symbol for k in world.market.bars if k.venue == "US"}
    world.broker.fail |= {symbol: (500, "internal-error") for symbol in down}
    for days in (5, 9, 14, 24, 45, 60):
        world.clock[0] = FRIDAY_NIGHT + timedelta(days=days)
        world.run()
        assert {k: newest(world.conn, *k) for k in before} == before


def test_a_first_run_without_benchmark_prices_records_nothing(world):
    world.broker.fail |= {b.proxy: (500, "internal-error") for b in BENCHMARKS}
    world.run()
    assert world.conn.execute("SELECT COUNT(*) FROM risk_estimates").fetchone()[0] == 0
    world.broker.fail.clear()
    world.clock[0] += timedelta(hours=1)
    world.run()
    assert "results" in newest(world.conn, key("LEV2"), "weekly")
