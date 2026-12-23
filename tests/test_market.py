import asyncio
import random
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
from portfolio_monitor.models import InstrumentKey as K, parse_iso
from portfolio_monitor.storage import repo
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
    m, refs, stale, _ = book.market([BTC], NOW - timedelta(minutes=1), NOW)
    assert m.prices[BTC].price == D(100) and m.fx == {"KRW": D(1), "USDT": D(1500)}
    assert refs == [("price", "1#asset:CRYPTO:BTC"), ("fx", "3#USDT")] and stale == []
    m, _, _, _ = book.market([BTC], NOW, NOW)
    assert m.prices[BTC].price == D(100)
    m, _, _, _ = book.market([BTC], NOW, NOW + timedelta(seconds=1))
    assert m.prices[BTC].price == D(110)
    book.add(batch("price", NOW, **{"asset:CRYPTO:BTC": Entry(D(111), "USDT", NOW)}), NOW + timedelta(seconds=5), 4)
    m, refs, _, _ = book.market([BTC], NOW, NOW + timedelta(seconds=10))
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


def test_observations_are_kept_and_corrections_resolve_by_recording():
    book = QuoteBook()
    early, late = NOW - timedelta(minutes=10), NOW
    book.add(batch("price", early, **{"asset:CRYPTO:BTC": Entry(D(1), "USDT", None)}), early, 1)
    book.add(batch("price", late, **{"asset:CRYPTO:BTC": Entry(D(1), "USDT", None)}), late, 2)
    m, _, stale, _ = book.market([BTC], late, late)
    assert m.prices[BTC].quality == "live" and stale == []
    for i, price in enumerate((100, 110, 100)):
        book.add(batch("price", NOW, **{"asset:CRYPTO:BTC": Entry(D(price), "USDT", NOW)}),
                 NOW + timedelta(seconds=i + 1), 10 + i)
    assert book.market([BTC], NOW, NOW + timedelta(seconds=10))[0].prices[BTC].price == D(100)
    assert book.market([BTC], NOW, NOW + timedelta(seconds=2))[0].prices[BTC].price == D(110)


def test_trim_keeps_answers_above_floor_and_requires_replay_below():
    book = QuoteBook()
    t1, t2, floor = NOW - timedelta(hours=3), NOW - timedelta(hours=2), NOW - timedelta(hours=1)
    book.add(batch("price", t1, **{"asset:CRYPTO:BTC": Entry(D(1), "USDT", t1)}), t1, 1)
    book.add(batch("price", t2, **{"asset:CRYPTO:BTC": Entry(D(2), "USDT", t2)}), NOW, 2)
    for i in range(200):
        tt = t1 + timedelta(seconds=i)
        book.add(batch("price", tt, **{"asset:CRYPTO:BTC": Entry(D(0), "USDT", tt - timedelta(days=1))}), tt, 100 + i)
    book.trim(floor)
    assert book.market([BTC], floor, NOW - timedelta(minutes=30))[0].prices[BTC].price == D(1)
    assert book.market([BTC], floor, NOW)[0].prices[BTC].price == D(2)
    assert len(book._rows[("price", "asset:CRYPTO:BTC")]) == 2
    with pytest.raises(ReplayRequired):
        book.market([BTC], floor - timedelta(seconds=1), NOW)
    with pytest.raises(ReplayRequired):
        book.market([BTC], floor, floor - timedelta(seconds=1))


def test_trimmed_and_warmed_books_answer_like_the_full_history(tmp_path, monkeypatch):
    monkeypatch.setitem(book_module.SOURCE_PRIORITY, "backup", 5)
    monkeypatch.setattr(book_module, "TRIM_EVERY", 7)
    rng = random.Random(124)
    sessions = [Session(NOW - timedelta(hours=8), NOW - timedelta(minutes=8))]
    for case in range(40):
        conn = connect(tmp_path / f"{case}.db")
        migrate(conn)
        full, trimmed = QuoteBook(), QuoteBook()
        floor = NOW - timedelta(minutes=15)
        for _ in range(120):
            received = NOW - timedelta(seconds=rng.choice((rng.randrange(1800), rng.randrange(90000))))
            entries = {key: Entry(D(rng.randrange(1, 5)), "KRW", None if rng.random() < .1 else
                                  received - timedelta(seconds=rng.choice((-900, 0, 5, 600, 40000))))
                       for key in ("stock:XKRX:005930", "asset:CRYPTO:BTC") if rng.random() < .8}
            b = Batch("price", rng.choice(("toss", "backup")), received, entries)
            batch_id = full.record(conn, b, received + timedelta(seconds=rng.choice((0, 1, 400))))
            recorded = conn.execute("SELECT recorded_at FROM price_batches WHERE batch_id = ?", (batch_id,)).fetchone()[0]
            trimmed.add(b, parse_iso(recorded), batch_id)
            if rng.random() < .1:
                trimmed.trim(floor - timedelta(seconds=rng.randrange(5000)))
        full.record_calendar(conn, "KR", sessions, NOW - timedelta(hours=9))
        trimmed.set_calendar("KR", sessions, NOW - timedelta(hours=9), 1)
        trimmed.trim(floor)
        warmed = QuoteBook()
        warmed.warm(conn, NOW - timedelta(days=2), floor)
        for _ in range(25):
            boundary, knowledge = (floor + timedelta(seconds=rng.randrange(1500)) for _ in range(2))
            answer = full.market([BTC, SAMSUNG], boundary, knowledge)
            assert trimmed.market([BTC, SAMSUNG], boundary, knowledge) == answer
            assert warmed.market([BTC, SAMSUNG], boundary, knowledge) == answer
        assert sum(map(len, trimmed._rows.values())) < sum(map(len, full._rows.values()))
        conn.close()


def test_primary_source_survives_many_backup_quotes(monkeypatch):
    monkeypatch.setitem(book_module.SOURCE_PRIORITY, "backup", 5)
    book = QuoteBook()
    book.add(Batch("price", "okx", NOW - timedelta(hours=2),
                   {"asset:CRYPTO:BTC": Entry(D(1), "USDT", NOW - timedelta(hours=2))}), NOW - timedelta(hours=2), 1)
    for i in range(100):
        tt = NOW - timedelta(minutes=100 - i)
        book.add(Batch("price", "backup", tt, {"asset:CRYPTO:BTC": Entry(D(2), "USDT", tt)}), tt, 10 + i)
    book.trim(NOW - timedelta(minutes=30))
    assert book.market([BTC], NOW, NOW)[0].prices[BTC].price == D(1)


def test_quality_live_close_stale():
    book = QuoteBook()
    session = Session(datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc), datetime(2026, 12, 1, 6, 30, tzinfo=timezone.utc))
    book.set_calendar("KR", [session], datetime(2026, 1, 1, tzinfo=timezone.utc), 0)
    t = datetime(2026, 12, 1, 6, 29, 30, tzinfo=timezone.utc)
    book.add(batch("price", t, **{"stock:XKRX:005930": Entry(D(72000), "KRW", t)}), t, 1)
    assert book.market([SAMSUNG], t + timedelta(seconds=10), t + timedelta(seconds=10))[0].prices[SAMSUNG].quality == "live"
    later = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    m, _, stale, _ = book.market([SAMSUNG], later, later)
    assert m.prices[SAMSUNG].quality == "stale"
    polled = later - timedelta(minutes=1)
    book.add(batch("price", polled, **{"stock:XKRX:005930": Entry(D(72000), "KRW", t)}), polled, 2)
    m, _, stale, _ = book.market([SAMSUNG], later, later)
    assert m.prices[SAMSUNG].quality == "close" and stale == []
    assert book.market([SAMSUNG], later, polled - timedelta(seconds=1))[0].prices[SAMSUNG].quality == "stale"
    after = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    book.add(batch("price", after, **{"stock:XKRX:005930": Entry(D(72100), "KRW", after)}), after, 3)
    m, _, stale, _ = book.market([SAMSUNG], later, later)
    assert m.prices[SAMSUNG].quality == "extended" and stale == ["stock:XKRX:005930"]
    inside = datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)
    early = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)
    book2 = QuoteBook()
    book2.set_calendar("KR", [session], datetime(2026, 1, 1, tzinfo=timezone.utc), 0)
    book2.add(batch("price", early, **{"stock:XKRX:005930": Entry(D(1), "KRW", early)}), early, 1)
    m, _, stale, _ = book2.market([SAMSUNG], inside, inside)
    assert m.prices[SAMSUNG].quality == "stale" and stale == ["stock:XKRX:005930"]
    book3 = QuoteBook()
    book3.add(batch("price", early, **{"stock:XKRX:005930": Entry(D(1), "KRW", early)}), early, 1)
    assert book3.market([SAMSUNG], inside, inside)[0].prices[SAMSUNG].quality == "stale"


def test_us_session_across_utc_midnight():
    book = QuoteBook()
    us = Session(datetime(2026, 12, 1, 14, 30, tzinfo=timezone.utc), datetime(2026, 12, 1, 21, 0, tzinfo=timezone.utc))
    book.set_calendar("US", [us], datetime(2026, 1, 1, tzinfo=timezone.utc), 0)
    last_trade = datetime(2026, 12, 1, 20, 59, 58, tzinfo=timezone.utc)
    polled = datetime(2026, 12, 2, 0, 30, tzinfo=timezone.utc)
    book.add(batch("price", polled, **{"stock:US:AAPL": Entry(D(170), "USD", last_trade)}), polled, 1)
    assert book.market([AAPL], polled, polled)[0].prices[AAPL].quality == "close"
    book.add(batch("price", polled, **{"stock:US:AAPL": Entry(D(171), "USD", us.end + timedelta(minutes=30))}),
             polled, 2)
    assert book.market([AAPL], polled, polled)[0].prices[AAPL].quality == "extended"


def test_missing_fx_stays_missing_and_stale_fx_listed():
    book = QuoteBook()
    old = NOW - timedelta(minutes=30)
    book.add(batch("fx", old, USD=Entry(D(1400), "KRW", old)), old, 1)
    m, _, stale, _ = book.market([], NOW, NOW)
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
    fresh.warm(conn, NOW - timedelta(days=1), NOW - timedelta(minutes=15))
    assert fresh.market([BTC], NOW, NOW)[0].prices[BTC].price == D("100000.5")


def test_loading_stored_batches_needs_no_temporary_storage(tmp_path):
    conn = connect(tmp_path / "m.db")
    migrate(conn)
    statements = []
    conn.set_trace_callback(statements.append)
    list(repo.recent_price_batches(conn, NOW))
    conn.set_trace_callback(None)
    assert len(statements) == 2
    for statement in statements:
        plan = " ".join(r["detail"] for r in conn.execute(f"EXPLAIN QUERY PLAN {statement}"))
        assert "TEMP B-TREE" not in plan and "ix_price_batches" in plan
    conn.close()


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


def test_malformed_integrated_session_rejected():
    body = {"result": {"previousBusinessDay": {"integrated": "closed"}, "today": {}, "nextBusinessDay": {}}}
    with pytest.raises(ParseError):
        asyncio.run(toss_sessions(toss(lambda r: httpx.Response(200, json=body)), "KR"))


def test_retry_of_trimmed_batch_is_not_reinserted(tmp_path):
    conn = connect(tmp_path / "r.db")
    migrate(conn)
    book = QuoteBook()
    old = NOW - timedelta(hours=3)
    first = batch("price", old, **{"asset:CRYPTO:BTC": Entry(D(1), "USDT", old)})
    book.record(conn, first, old)
    book.record(conn, batch("price", old, **{"asset:CRYPTO:BTC": Entry(D(2), "USDT", NOW - timedelta(hours=2))}), old)
    book.trim(NOW - timedelta(hours=1))
    assert len(book._rows[("price", "asset:CRYPTO:BTC")]) == 1
    book.record(conn, first, NOW)
    assert len(book._rows[("price", "asset:CRYPTO:BTC")]) == 1
