import asyncio
import json
import random
import statistics
import zlib
from datetime import date, datetime, timedelta, timezone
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
from portfolio_monitor.collector import Collector
from portfolio_monitor.config import AccountConfig, Settings
from portfolio_monitor.market.book import QuoteBook
from portfolio_monitor.models import AccountFetch, CashQuality, FetchStatus, InstrumentKey, NavQuality, Position
from portfolio_monitor.risk import history as risk_history
from portfolio_monitor.risk.estimate import HORIZONS, Series, benchmark_vectors, estimate, last_completed, \
    load_benchmarks, ols, returns, sample, window
from portfolio_monitor.risk.exposure import Estimates, account_payload, contributions, load_days, record_day, summarize
from portfolio_monitor.risk.history import FX_KEY, FedRates, PriceHistory, load_series, released_day, series_rows, \
    settled_day
from portfolio_monitor.risk.updater import RiskUpdater
from portfolio_monitor.snapshot import compute_snapshot, write_snapshot
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate
from portfolio_monitor.storage.replica import publish_replica

NOW = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
A1 = AccountConfig(id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", provider="kiwoom", type="general", label="K", secret="k")
A2 = AccountConfig(id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", provider="toss", type="brokerage", label="T", secret="t")
_, BENCHMARKS = load_benchmarks()
BY_ID = {b.id: b for b in BENCHMARKS}
KR_CLOSED = {date(2026, 12, 18), date(2026, 2, 16), date(2026, 2, 17), date(2026, 2, 18)}
US_CLOSED = {date(2026, 11, 26), date(2026, 4, 3)}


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
    history = PriceHistory(conn, toss, None, FedRates(httpx.MockTransport(fed)))
    updater = RiskUpdater(conn, history, lambda: clock[0])
    held = {key("LEV2"), key("INV3"), key("YOUNG"), key("SPY"), key("360750", "XKRX"),
            InstrumentKey("asset", "CRYPTO", "BTC")}
    world = type("World", (), dict(conn=conn, clock=clock, broker=broker, fed=fed, market=market, toss=toss,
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
    assert len(window(date(2026, 11, 30), "monthly")) == 61 and window(date(2026, 11, 30), "monthly")[0] == date(2021, 11, 30)
    assert len(window(date(2026, 12, 18), "weekly")) == 105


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
    assert world.broker.calls.count("SPY") == 8 and world.broker.calls.count("YOUNG") == 2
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
        assert len(found["days"]) == count + 1 and found["alignment"] == "previous_us_session"
    found = newest(world.conn, key("360750", "XKRX"), "weekly")
    assert found["days"][-1] == "2026-12-17" and found["rate_days"][-1] == "2026-12-16"


def test_korean_security_pairs_with_the_last_us_session_before_it():
    us = [d for d in weekdays(date(2024, 11, 1), date(2026, 12, 18)) if d != date(2026, 12, 17)]
    kr = list(weekdays(date(2024, 11, 1), date(2026, 12, 18)))
    series = lambda days: Series("toss", "c", {d: "10" for d in days}, True, date(2026, 12, 18))
    found = sample(series(kr), "XKRX", "weekly", date(2026, 12, 18), series(kr), us, series(us))
    assert found["days"][-1] == date(2026, 12, 18) and found["paired"][-1] == date(2026, 12, 16)
    assert all(p < d for p, d in zip(found["paired"], found["days"]))
    halted = [d for d in us if not date(2026, 12, 15) <= d]
    found = sample(series(halted), "US", "weekly", date(2026, 12, 18), series(us), us, series(us))
    assert found["paired"][-1] == found["days"][-1] == date(2026, 12, 14)


def test_unpublished_exchange_rate_delays_only_korean_estimates(world):
    world.fed.last = date(2026, 12, 11)
    world.run()
    assert newest(world.conn, key("LEV2"), "weekly")["window_end"] == "2026-12-18"
    assert newest(world.conn, key("360750", "XKRX"), "weekly") == {"reason": "estimate_pending"}
    assert "results" in newest(world.conn, key("360750", "XKRX"), "monthly")
    world.fed.last = date(2026, 12, 18)
    world.clock[0] += timedelta(hours=3)
    world.run()
    assert newest(world.conn, key("360750", "XKRX"), "weekly")["window_end"] == "2026-12-18"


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

    assert next_day(23, {d: f"{float(c) / 2:.6f}" for d, c in original.items()}) == 9
    after = newest(world.conn, target, "weekly")
    assert after["results"]["SP500"][0] == pytest.approx(before["results"]["SP500"][0], abs=1e-3)
    assert next_day(24, original) == 9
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


def test_a_late_benchmark_postpones_the_new_window_for_a_day(world):
    friday_night = datetime(2026, 12, 19, 6, 0, tzinfo=timezone.utc)
    world.clock[0] = friday_night - timedelta(days=2)
    world.fed.last = date(2026, 12, 11)
    world.run()
    world.broker.fail["XLK"] = 500, "internal-error"
    world.clock[0] = friday_night
    world.run()
    found = newest(world.conn, key("LEV2"), "weekly")
    assert found["window_end"] == "2026-12-11" and isinstance(found["results"]["XLK"], list)
    world.clock[0] = friday_night + timedelta(days=1)
    world.run()
    found = newest(world.conn, key("LEV2"), "weekly")
    assert found["window_end"] == "2026-12-18" and found["results"]["XLK"] == "benchmark_missing"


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
    keys = {key(s) for s in ("LEV2", "INV3", "YOUNG")}
    estimates = Estimates(world.conn, "monthly", keys)
    rows = contributions(accounts, "*", BY_ID["SP500"], estimates, at)
    beta = {k.symbol: D(str(newest(world.conn, k, "monthly")["results"]["SP500"][0])) for k in (key("LEV2"), key("INV3"))}
    total = summarize(rows, accounts["*"])
    assert total["exposure"] == 4000 * beta["LEV2"] + 1000 * beta["INV3"]
    assert D(accounts["*"]["nav"]) == 10000 and total["beta"] == total["exposure"] / 10000
    assert total["supported"] == 4 and total["estimated"] == 3 and not total["complete"]
    assert total["coverage_pct"] == D(5000) / D(5500) * 100
    one = summarize(contributions(accounts, A1.id, BY_ID["SP500"], estimates, at), accounts[A1.id])
    assert one["exposure"] == 1000 * beta["LEV2"] and one["beta"] == one["exposure"] / 2000
    reasons = {(r["symbol"], r["reason"]) for r in rows if r["reason"]}
    assert reasons == {("YOUNG", "insufficient_history"), ("BTC-USDT-SWAP", "derivative")}
    short = account_payload([(key("LEV2"), D(-100))], D(1000), "ok")
    rows = contributions({"a": short}, "a", BY_ID["SP500"], estimates, at)
    assert summarize(rows, short)["exposure"] == -100 * beta["LEV2"]


def test_beta_is_undefined_without_full_nav_and_estimates_expire(world):
    world.run()
    two_accounts(world.conn, NOW + timedelta(minutes=5), NavQuality.INDETERMINATE)
    (at, accounts), = load_days(world.conn)
    estimates = Estimates(world.conn, "weekly", {key("LEV2"), key("INV3"), key("YOUNG")})
    total = summarize(contributions(accounts, "*", BY_ID["SP500"], estimates, at), accounts["*"])
    assert total["beta"] is None and total["exposure"] is not None
    late = contributions(accounts, "*", BY_ID["SP500"], estimates, at + timedelta(days=60))
    assert {r["reason"] for r in late if r["symbol"] == "LEV2"} == {"estimate_expired"}
    gone = summarize(late, accounts["*"])
    assert gone["exposure"] is None and gone["beta"] is None and gone["reason"] is None
    leveraged = summarize([r for r in late if r["symbol"] == "LEV2"], accounts["*"])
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
    assert body["excluded"] == {"derivative": {"count": 1, "value": "0"}}
    detail = client.get("/v1/risk/SP500", params={"horizon": "weekly", "account": A2.id}).json()
    assert [s["symbol"] for s in detail["securities"]] == ["LEV2", "INV3"]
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
