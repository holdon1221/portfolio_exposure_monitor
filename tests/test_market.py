import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import httpx
import pytest

from portfolio_monitor.adapters import common as common_module
from portfolio_monitor.adapters.common import ParseError, ProviderError
from portfolio_monitor.adapters.toss import TossAdapter
from portfolio_monitor.market import book as book_module
from portfolio_monitor.market.book import QuoteBook, ReplayRequired
from portfolio_monitor.market.feeds import (
    Batch,
    Entry,
    PublicFeeds,
    Session,
    toss_prices,
    toss_sessions,
    toss_usd_krw,
)
from portfolio_monitor.models import InstrumentKey as K
from portfolio_monitor.storage.db import connect, migrate

NOW = datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc)
CREDS = {"client_id": "c", "client_secret": "s"}
SAMSUNG, AAPL, BTC = K("stock", "XKRX", "005930"), K("stock", "US", "AAPL"), K("asset", "CRYPTO", "BTC")


@pytest.fixture(autouse=True)
def fresh_state():
    common_module._STATES.clear()
    yield
    common_module._STATES.clear()


def toss(handler):
    def wrapped(request):
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "t", "token_type": "Bearer", "expires_in": 3600})
        assert "X-Tossinvest-Account" not in request.headers
        return handler(request)

    adapter = TossAdapter("acc", CREDS, transport=httpx.MockTransport(wrapped), clock=lambda: NOW)
    for s in adapter.state.spacing.values():
        s.min_interval = 0
    return adapter


def test_toss_prices_batches_by_market_and_200_symbols():
    seen = []

    def handler(request):
        symbols = request.url.params["symbols"].split(",")
        seen.append(symbols)
        rows = [{"symbol": s, "lastPrice": "100", "currency": "USD" if s.isalpha() else "KRW",
                 "timestamp": "2026-12-01T09:59:00+09:00"} for s in symbols]
        return httpx.Response(200, json={"result": rows})

    keys = [K("stock", "XKRX", f"{i:06d}") for i in range(250)] + [AAPL, K("stock", "XKRX", "bad"), BTC]
    batch = asyncio.run(toss_prices(toss(handler), keys))
    assert [len(s) for s in seen] == [200, 50, 1]
    assert len(batch.entries) == 251
    assert batch.entries["stock:US:AAPL"] == Entry(D(100), "USD", datetime(2026, 12, 1, 0, 59, tzinfo=timezone.utc))


@pytest.mark.parametrize("row", [
    {"symbol": "999999", "lastPrice": "1", "currency": "KRW"},
    {"symbol": "005930", "lastPrice": "NaN", "currency": "KRW"},
    {"symbol": "005930", "lastPrice": "1", "currency": "JPY"},
    {"symbol": "005930", "lastPrice": "1", "currency": "KRW", "timestamp": "2026-12-01T09:00:00"},
])
def test_toss_price_rows_validated(row):
    with pytest.raises(ParseError):
        asyncio.run(toss_prices(toss(lambda r: httpx.Response(200, json={"result": [row]})), [SAMSUNG]))


def test_toss_fx_uses_mid_rate():
    body = {"result": {"baseCurrency": "USD", "quoteCurrency": "KRW", "rate": "1380.5", "midRate": "1375",
                       "validFrom": "2026-12-01T09:59:00+09:00", "validUntil": "2026-12-01T10:00:00+09:00"}}
    batch = asyncio.run(toss_usd_krw(toss(lambda r: httpx.Response(200, json=body))))
    assert batch.kind == "fx" and batch.entries["USD"].price == D(1375)


def test_toss_calendar_sessions_skip_holidays():
    reg = lambda d, s, e: {"regularMarket": {"startTime": f"{d}T{s}+09:00", "endTime": f"{d}T{e}+09:00"}}
    body = {"result": {"previousBusinessDay": {"date": "2026-11-30", "integrated": reg("2026-11-30", "09:00:00",
                                                                                         "15:30:00")},
                       "today": {"date": "2026-12-01", "integrated": None},
                       "nextBusinessDay": {"date": "2026-12-02", "integrated": reg("2026-12-02", "09:00:00",
                                                                                     "15:30:00")}}}
    sessions = asyncio.run(toss_sessions(toss(lambda r: httpx.Response(200, json=body)), "KR"))
    assert [s.start.day for s in sessions] == [30, 2]
    bad = {"result": {"previousBusinessDay": {"integrated": reg("2026-11-30", "15:30:00", "09:00:00")},
                      "today": {}, "nextBusinessDay": {}}}
    with pytest.raises(ParseError):
        asyncio.run(toss_sessions(toss(lambda r: httpx.Response(200, json=bad)), "KR"))


def public(handler):
    return PublicFeeds(transport=httpx.MockTransport(handler), clock=lambda: NOW)


def test_okx_spot_keeps_usdt_quotes_only():
    rows = [{"instId": "BTC-USDT", "last": "100000", "ts": "1764550740000"},
            {"instId": "ETH-BTC", "last": "0.04"}, {"instId": "USDC-USDT", "last": "0.9998"},
            {"instId": "XYZ-USDT", "last": ""}]
    feeds = public(lambda r: httpx.Response(200, json={"code": "0", "data": rows}))
    feeds.okx_spacing.min_interval = 0
    batch = asyncio.run(feeds.okx_spot())
    assert set(batch.entries) == {"asset:CRYPTO:BTC", "asset:CRYPTO:USDC"}
    assert batch.entries["asset:CRYPTO:USDC"].price == D("0.9998")
    feeds = public(lambda r: httpx.Response(200, json={"code": "50011", "data": []}))
    with pytest.raises(ProviderError):
        asyncio.run(feeds.okx_spot())


def test_upbit_usdt_krw():
    body = [{"market": "KRW-USDT", "trade_price": 1452.5, "trade_timestamp": 1764550740000}]
    feeds = public(lambda r: httpx.Response(200, json=body))
    feeds.upbit_spacing.min_interval = 0
    batch = asyncio.run(feeds.upbit_usdt_krw())
    assert batch.entries["USDT"].price == D("1452.5") and batch.entries["USDT"].currency == "KRW"
    with pytest.raises(ParseError):
        asyncio.run(public(lambda r: httpx.Response(200, json=[{"market": "KRW-BTC", "trade_price": 1}])
                        ).upbit_usdt_krw())


def test_public_feeds_allowlist():
    feeds = PublicFeeds()
    with pytest.raises(PermissionError):
        feeds.okx.check("GET", "/api/v5/account/balance")
    with pytest.raises(PermissionError):
        feeds.upbit.check("POST", "/v1/orders")


def batch(kind, received, **entries):
    return Batch(kind, "test", received, dict(entries))


def test_point_in_time_selection_and_corrections():
    book = QuoteBook()
    t0 = NOW - timedelta(minutes=3)
    book.add(batch("price", t0, **{"asset:CRYPTO:BTC": Entry(D(100), "USDT", t0)}), t0, 1)
    book.add(batch("price", NOW, **{"asset:CRYPTO:BTC": Entry(D(110), "USDT", NOW)}), NOW + timedelta(seconds=1), 2)
    book.add(batch("fx", t0, USDT=Entry(D(1500), "KRW", t0)), t0, 3)
    m, refs, stale = book.market([BTC], NOW - timedelta(minutes=1), NOW)
    assert m.prices[BTC].price == D(100) and m.fx == {"KRW": D(1), "USDT": D(1500)}
    assert refs == [("price", "1#asset:CRYPTO:BTC"), ("fx", "3#USDT")] and stale == []
    m, _, _ = book.market([BTC], NOW, NOW)
    assert m.prices[BTC].price == D(100)
    m, _, _ = book.market([BTC], NOW, NOW + timedelta(seconds=1))
    assert m.prices[BTC].price == D(110)
    book.add(batch("price", NOW, **{"asset:CRYPTO:BTC": Entry(D(111), "USDT", NOW)}), NOW + timedelta(seconds=5), 4)
    m, refs, _ = book.market([BTC], NOW, NOW + timedelta(seconds=10))
    assert m.prices[BTC].price == D(111) and refs[0] == ("price", "4#asset:CRYPTO:BTC")


def test_future_quote_time_keeps_its_eligibility_time():
    book = QuoteBook()
    later = NOW + timedelta(hours=1)
    book.add(batch("price", NOW, **{"asset:CRYPTO:BTC": Entry(D(1), "USDT", later)}), NOW, 1)
    assert BTC not in book.market([BTC], NOW, NOW)[0].prices
    assert book.market([BTC], later, later)[0].prices[BTC].price == D(1)


def test_numeric_batch_id_breaks_ties():
    book = QuoteBook()
    book.add(batch("price", NOW, **{"asset:CRYPTO:BTC": Entry(D(9), "USDT", NOW)}), NOW, 9)
    book.add(batch("price", NOW, **{"asset:CRYPTO:BTC": Entry(D(10), "USDT", NOW)}), NOW, 10)
    assert book.market([BTC], NOW, NOW)[0].prices[BTC].price == D(10)


def test_source_priority_applies_before_recency(monkeypatch):
    monkeypatch.setitem(book_module.SOURCE_PRIORITY, "backup", 5)
    book = QuoteBook()
    book.add(Batch("price", "okx", NOW - timedelta(minutes=1),
                   {"asset:CRYPTO:BTC": Entry(D(1), "USDT", NOW - timedelta(minutes=1))}), NOW, 1)
    book.add(Batch("price", "backup", NOW, {"asset:CRYPTO:BTC": Entry(D(2), "USDT", NOW)}), NOW, 2)
    assert book.market([BTC], NOW, NOW)[0].prices[BTC].price == D(1)


def test_identical_quotes_deduplicate_and_trim_signals_replay():
    book = QuoteBook()
    for i in range(10):
        t = NOW + timedelta(minutes=i)
        book.add(batch("price", t, **{"asset:CRYPTO:BTC": Entry(D(1), "USDT", NOW)}), t, i + 1)
    assert len(book._rows[("price", "asset:CRYPTO:BTC")]) == 1
    for i in range(book_module.HISTORY + 5):
        t = NOW + timedelta(hours=1, minutes=i)
        book.add(batch("price", t, **{"asset:CRYPTO:BTC": Entry(D(i + 2), "USDT", t)}), t, 100 + i)
    with pytest.raises(ReplayRequired):
        book.market([BTC], NOW + timedelta(minutes=30), NOW + timedelta(days=1))


def test_quality_live_close_stale():
    book = QuoteBook()
    session = Session(datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc), datetime(2026, 12, 1, 6, 30, tzinfo=timezone.utc))
    book.sessions["KR"] = [session]
    t = datetime(2026, 12, 1, 6, 29, 30, tzinfo=timezone.utc)
    book.add(batch("price", t, **{"stock:XKRX:005930": Entry(D(72000), "KRW", t)}), t, 1)
    assert book.market([SAMSUNG], t + timedelta(seconds=10), t + timedelta(seconds=10))[0].prices[SAMSUNG].quality == "live"
    later = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    m, _, stale = book.market([SAMSUNG], later, later)
    assert m.prices[SAMSUNG].quality == "stale"
    book.add(batch("price", later, **{"stock:XKRX:005930": Entry(D(72000), "KRW", t)}), later, 2)
    m, _, stale = book.market([SAMSUNG], later, later)
    assert m.prices[SAMSUNG].quality == "close" and stale == []
    after = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    book.add(batch("price", after, **{"stock:XKRX:005930": Entry(D(72100), "KRW", after)}), after, 3)
    m, _, stale = book.market([SAMSUNG], later, later)
    assert m.prices[SAMSUNG].quality == "extended" and stale == ["stock:XKRX:005930"]
    inside = datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)
    early = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)
    book2 = QuoteBook()
    book2.sessions["KR"] = [session]
    book2.add(batch("price", early, **{"stock:XKRX:005930": Entry(D(1), "KRW", early)}), early, 1)
    m, _, stale = book2.market([SAMSUNG], inside, inside)
    assert m.prices[SAMSUNG].quality == "stale" and stale == ["stock:XKRX:005930"]
    book3 = QuoteBook()
    book3.add(batch("price", early, **{"stock:XKRX:005930": Entry(D(1), "KRW", early)}), early, 1)
    assert book3.market([SAMSUNG], inside, inside)[0].prices[SAMSUNG].quality == "stale"


def test_missing_fx_stays_missing_and_stale_fx_listed():
    book = QuoteBook()
    old = NOW - timedelta(minutes=30)
    book.add(batch("fx", old, USD=Entry(D(1400), "KRW", old)), old, 1)
    m, _, stale = book.market([], NOW, NOW)
    assert m.fx == {"KRW": D(1), "USD": D(1400)} and "USDT" not in m.fx and stale == ["fx:USD"]


def test_persistence_round_trip(tmp_path):
    conn = connect(tmp_path / "m.db")
    migrate(conn)
    book = QuoteBook()
    b = batch("price", NOW, **{"asset:CRYPTO:BTC": Entry(D("100000.5"), "USDT", NOW)})
    first = book.record(conn, b, NOW)
    assert book.record(conn, b, NOW + timedelta(minutes=5)) == first
    assert book._rows[("price", "asset:CRYPTO:BTC")][0].recorded_at == NOW
    fresh = QuoteBook()
    fresh.warm(conn, NOW - timedelta(days=1))
    assert fresh.market([BTC], NOW, NOW)[0].prices[BTC].price == D("100000.5")


def test_upbit_decimal_precision_and_strict_times():
    feeds = public(lambda r: httpx.Response(200, text='[{"market": "KRW-USDT", "trade_price": 1452.12345678901234567,'
                                                       ' "trade_timestamp": 1764550740000}]'))
    feeds.upbit_spacing.min_interval = 0
    assert asyncio.run(feeds.upbit_usdt_krw()).entries["USDT"].price == D("1452.12345678901234567")
    bad = public(lambda r: httpx.Response(200, json=[{"market": "KRW-USDT", "trade_price": 1,
                                                      "trade_timestamp": "1764550740000.5"}]))
    with pytest.raises(ParseError):
        asyncio.run(bad.upbit_usdt_krw())


@pytest.mark.parametrize("row", [
    {"symbol": "005930", "lastPrice": "0", "currency": "KRW"},
    {"symbol": "005930", "lastPrice": "1", "currency": "USD"},
])
def test_toss_price_sign_and_venue_currency(row):
    with pytest.raises(ParseError):
        asyncio.run(toss_prices(toss(lambda r: httpx.Response(200, json={"result": [row]})), [SAMSUNG]))
