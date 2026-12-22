import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import httpx
import pytest

from portfolio_monitor.etf.sec import ARCHIVE_RE, SecClient, SecError, collect, discover, parse_filing_feed, \
    parse_nport, user_agent
from portfolio_monitor.etf.versions import RegistryEntry, validate
from portfolio_monitor.models import InstrumentKey as K, iso
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate

AGENT = "Example Monitor ops@example.invalid"
NOW = datetime(2026, 12, 19, tzinfo=timezone.utc)
IVV = K("stock", "US", "IVV")


def item(name, cat, val, pct, isin=None, ticker=None, balance=None, payoff="Long", country="US", deriv=""):
    ids = "".join(f'<{k} value="{v}"/>' for k, v in (("isin", isin), ("ticker", ticker)) if v)
    bal = f"<balance>{balance}</balance><units>NS</units>" if balance is not None else ""
    return (f"<invstOrSec><name>{name}</name><identifiers>{ids}</identifiers>{bal}<curCd>USD</curCd>"
            f"<valUSD>{val}</valUSD><pctVal>{pct}</pctVal><payoffProfile>{payoff}</payoffProfile>"
            f"<assetCat>{cat}</assetCat><invCountry>{country}</invCountry>{deriv}</invstOrSec>")


FUTURE = ("<derivativeInfo><futrDeriv derivCat=\"FUT\"><payOffProf>Short</payOffProf>"
          "<notionalAmt>400</notionalAmt></futrDeriv></derivativeInfo>")
DOC = ('<?xml version="1.0"?><edgarSubmission xmlns="http://www.sec.gov/edgar/nport"><formData>'
       "<genInfo><seriesId>S000004310</seriesId><repPdDate>2026-09-30</repPdDate></genInfo>"
       "<fundInfo><totAssets>1010</totAssets><netAssets>1000</netAssets></fundInfo><invstOrSecs>"
       + item("APPLE INC", "EC", "600", "60", "US0378331005", "AAPL", 2)
       + item("APPLE INC", "EC", "300", "30", "US0378331005", "AAPL", 1)
       + item("MONEY FUND", "STIV", "50", "5", "US0000000001")
       + item("S&amp;P FUTURE", "DE", "10", "1", None, None, None, "N/A", deriv=FUTURE)
       + item("CORP BOND", "DBT", "40", "4", "XS0000000002", country="GB")
       + "</invstOrSecs></formData></edgarSubmission>").encode()
FEED = b"""<?xml version="1.0" encoding="ISO-8859-1"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><content type="text/xml"><accession-number>0001752724-26-100001</accession-number>
<filing-date>2026-11-25</filing-date><filing-type>NPORT-P</filing-type></content>
<link href="https://www.sec.gov/Archives/edgar/data/1100663/000175272426100001/0001752724-26-100001-index.htm"/>
</entry><entry><content type="text/xml"><accession-number>0001752724-26-050001</accession-number>
<filing-date>2026-08-26</filing-date><filing-type>NPORT-P</filing-type></content>
<link href="https://www.sec.gov/Archives/edgar/data/1100663/000175272426050001/0001752724-26-050001-index.htm"/>
</entry></feed>"""
TICKERS = json.dumps({"fields": ["cik", "seriesId", "classId", "symbol"],
                      "data": [[1100663, "S000004310", "C000012036", "IVV"]]}).encode()


def transport(seen, doc=DOC):
    def handler(request):
        seen.append((request.url.path, request.headers.get("user-agent")))
        if request.url.path == "/files/company_tickers_mf.json":
            return httpx.Response(200, content=TICKERS)
        if request.url.path == "/cgi-bin/browse-edgar":
            assert request.url.params["CIK"] == "S000004310" and request.url.params["type"] == "NPORT-P"
            return httpx.Response(200, content=FEED)
        if request.url.path == "/Archives/edgar/data/1100663/000175272426100001/primary_doc.xml":
            return httpx.Response(200, content=doc)
        return httpx.Response(404)
    return httpx.MockTransport(handler)


@pytest.mark.parametrize("value, ok", [("", None), ("Example Monitor ops@example.invalid", True),
                                       ("no contact", False), ("bad\u00e9 x@example.invalid", False)])
def test_user_agent_from_environment(value, ok):
    if ok is None:
        assert user_agent({"PEM_SEC_USER_AGENT": value}) is None
    elif ok:
        assert user_agent({"PEM_SEC_USER_AGENT": value}) == value
    else:
        with pytest.raises(SecError):
            user_agent({"PEM_SEC_USER_AGENT": value})


def test_parse_nport_maps_holdings():
    series, parsed = parse_nport(DOC)
    assert series == "S000004310" and parsed.as_of_date == date(2026, 9, 30) and parsed.fund_net_assets == D(1000)
    rows = {h.component_key: h for h in parsed.holdings}
    apple = rows["US0378331005"]
    assert (apple.kind, apple.instrument, apple.quantity, apple.market_value, apple.price) == \
        ("security", K("stock", "US", "AAPL"), D(3), D(900), D(300))
    assert rows["US0000000001"].kind == "cash"
    future = next(h for h in parsed.holdings if h.raw_name == "S&P FUTURE")
    assert (future.kind, future.notional, future.market_value) == ("derivative", D(-400), D(10))
    bond = rows["XS0000000002"]
    assert (bond.kind, bond.instrument) == ("security", None)
    assert validate(parsed, None)[:2] == ("complete", D(1))


def test_short_positions_and_rejections():
    short = DOC.replace(item("CORP BOND", "DBT", "40", "4", "XS0000000002", country="GB").encode(),
                        item("SHORTED", "EC", "40", "4", "US0000000003", "SHRT", 5, "Short").encode())
    rows = {h.component_key: h for h in parse_nport(short)[1].holdings}
    assert (rows["US0000000003"].market_value, rows["US0000000003"].quantity) == (D(-40), D(-5))
    with pytest.raises(SecError, match="document type"):
        parse_nport(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>')
    with pytest.raises(SecError, match="not an N-PORT"):
        parse_nport(b"<x/>")
    with pytest.raises(SecError, match="number"):
        parse_nport(DOC.replace(b"<valUSD>50</valUSD>", b"<valUSD>1e400</valUSD>"))
    with pytest.raises(SecError, match="malformed"):
        parse_nport(b"<x>")


def test_filing_feed_picks_latest_nport():
    filing = parse_filing_feed(FEED)
    assert (filing.accession, filing.cik, filing.filed) == ("0001752724-26-100001", "1100663", date(2026, 11, 25))
    assert parse_filing_feed(FEED.replace(b"NPORT-P", b"N-CSR")) is None


def test_archive_paths_are_pattern_limited():
    client = SecClient(AGENT, transport=transport([]))
    client.http.check("GET", "/Archives/edgar/data/1100663/000175272426100001/primary_doc.xml")
    for path in ("/Archives/edgar/data/1100663/000175272426100001/other.xml",
                 "/Archives/edgar/data/x/1/primary_doc.xml", "/cgi-bin/browse-edgar/../x"):
        with pytest.raises(PermissionError):
            client.http.check("GET", path)
    with pytest.raises(PermissionError):
        client.http.check("POST", "/cgi-bin/browse-edgar")
    assert ARCHIVE_RE.fullmatch("/Archives/edgar/data/1/000000000000000001/primary_doc.xml")


def test_collect_stores_version_and_skips_known_filing(tmp_path):
    conn = connect(tmp_path / "s.db")
    migrate(conn)
    session = [[iso(datetime(2026, 10, 1, 13, 30, tzinfo=timezone.utc)),
                iso(datetime(2026, 10, 1, 20, tzinfo=timezone.utc))]]
    repo.insert_calendar_version(conn, "US", [[iso(datetime(2026, 9, 30, 13, 30, tzinfo=timezone.utc)),
                                               iso(datetime(2026, 9, 30, 20, tzinfo=timezone.utc))]] + session, NOW)
    registry = {IVV: RegistryEntry(IVV, "BlackRock", "sec_nport", "IVV", "S&P 500"),
                K("stock", "US", "OTHER"): RegistryEntry(K("stock", "US", "OTHER"), "x", "manual", "x")}
    seen = []
    client = SecClient(AGENT, transport=transport(seen))
    assert asyncio.run(collect(conn, client, registry, lambda: NOW)) == {"stock:US:IVV": "new"}
    row = conn.execute("SELECT * FROM etf_versions").fetchone()
    assert (row["as_of_date"], row["source_kind"], row["published_at"], row["effective_at"]) == \
        ("2026-09-30", "issuer_full", None, "2026-10-01T13:30:00.000000Z")
    assert all(agent == AGENT for _, agent in seen)
    seen.clear()
    assert asyncio.run(collect(conn, client, registry, lambda: NOW)) == {"stock:US:IVV": "unchanged"}
    assert not any("primary_doc" in path for path, _ in seen)
    assert conn.execute("SELECT COUNT(*) FROM etf_versions").fetchone()[0] == 1


def test_collect_rejects_mismatched_series(tmp_path):
    conn = connect(tmp_path / "s.db")
    migrate(conn)
    registry = {IVV: RegistryEntry(IVV, "BlackRock", "sec_nport", "IVV")}
    client = SecClient(AGENT, transport=transport([], DOC.replace(b"S000004310", b"S000009999")))
    assert asyncio.run(collect(conn, client, registry, lambda: NOW)) == {"stock:US:IVV": "failed: SecError"}


def test_collector_alerts_until_user_agent_is_set(tmp_path, monkeypatch):
    from portfolio_monitor.collector import Collector
    from portfolio_monitor.config import Settings
    from portfolio_monitor.market.book import QuoteBook

    monkeypatch.delenv("PEM_SEC_USER_AGENT", raising=False)
    conn = connect(tmp_path / "c.db")
    migrate(conn)
    c = Collector(Settings(data_dir=tmp_path, secrets_file=tmp_path / "s.toml", accounts=()), conn, {}, None, None,
                  QuoteBook(), clock=lambda: NOW)
    asyncio.run(c.refresh_sec(NOW))
    alert = conn.execute("SELECT message, resolved_at FROM alerts WHERE alert_key = 'sec:user_agent'").fetchone()
    assert "PEM_SEC_USER_AGENT" in alert["message"] and alert["resolved_at"] is None
    assert c.sec is None


def test_cash_placeholders_missing_values_and_forwards():
    extra = (item("FUTURE A", "DE", "5", "0.5", None, None, None, "N/A", deriv=FUTURE).replace(
                 "<identifiers>", "<cusip>000000000</cusip><identifiers>")
             + item("BOND B", "DBT", "5", "0.5").replace("<identifiers>", "<cusip>000000000</cusip><identifiers>")
             + item("EUR FORWARD", "DFE", "-3", "-0.3", deriv="<derivativeInfo><fwdDeriv derivCat=\"FWD\">"
                    "<amtCurSold>100</amtCurSold><curSold>EUR</curSold></fwdDeriv></derivativeInfo>"))
    doc = DOC.replace(b"</invstOrSecs>", extra.encode() + b"</invstOrSecs>").replace(
        b"<netAssets>1000</netAssets>", b"<netAssets>1000</netAssets><cshNotRptdInCorD>7</cshNotRptdInCorD>")
    rows = parse_nport(doc)[1].holdings
    kinds = sorted((h.raw_name, h.kind, h.market_value, h.notional) for h in rows if h.raw_name in
                   ("FUTURE A", "BOND B", "[notional not mapped] EUR FORWARD", "Cash not reported in parts C or D"))
    assert kinds == [("BOND B", "security", D(5), None), ("Cash not reported in parts C or D", "cash", D(7), None),
                     ("FUTURE A", "derivative", D(5), D(-400)),
                     ("[notional not mapped] EUR FORWARD", "derivative", D(-3), None)]
    assert len({h.component_key for h in rows}) == len(rows)
    with pytest.raises(SecError, match="valUSD"):
        parse_nport(DOC.replace(b"<valUSD>50</valUSD>", b""))


def test_dtd_rejected_in_any_encoding():
    body = '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>'.encode("utf-16")
    with pytest.raises(SecError, match="document type|malformed"):
        parse_nport(body)


def test_response_size_is_capped_while_streaming(monkeypatch):
    import portfolio_monitor.etf.sec as sec
    monkeypatch.setattr(sec, "MAX_DOCUMENT", 100)
    client = SecClient(AGENT, transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"x" * 1000)))
    with pytest.raises(Exception, match="exceeds"):
        asyncio.run(client.series_for("IVV"))


def test_one_failing_fund_does_not_stop_others(tmp_path):
    conn = connect(tmp_path / "s.db")
    migrate(conn)
    bad = K("stock", "US", "BAD")
    registry = {bad: RegistryEntry(bad, "x", "sec_nport", "bad!"),
                IVV: RegistryEntry(IVV, "BlackRock", "sec_nport", "IVV")}
    tickers = json.dumps({"fields": ["cik", "seriesId", "classId", "symbol"],
                          "data": [[1, "S000004310", "C1", "IVV"], "junk", [2, 3]]}).encode()

    def handler(request):
        if request.url.path == "/files/company_tickers_mf.json":
            return httpx.Response(200, content=tickers)
        if request.url.path == "/files/company_tickers.json":
            return httpx.Response(200, content=json.dumps({"0": {"cik_str": 1, "ticker": "OTHER"}}).encode())
        return transport([]).handler(request)

    client = SecClient(AGENT, transport=httpx.MockTransport(handler))
    results = asyncio.run(collect(conn, client, registry, lambda: NOW))
    assert results == {"stock:US:BAD": "not_found", "stock:US:IVV": "new"}


def test_rejected_filing_stays_failed(tmp_path):
    conn = connect(tmp_path / "s.db")
    migrate(conn)
    registry = {IVV: RegistryEntry(IVV, "BlackRock", "sec_nport", "IVV")}
    broken = DOC.replace(b"<pctVal>60</pctVal>", b"<pctVal>60</pctVal>").replace(b"<netAssets>1000", b"<netAssets>5000")
    client = SecClient(AGENT, transport=transport([], broken))
    first = asyncio.run(collect(conn, client, registry, lambda: NOW))["stock:US:IVV"]
    assert first.startswith("failed:")
    assert asyncio.run(collect(conn, client, registry, lambda: NOW)) == {"stock:US:IVV": "failed: unchanged"}


def test_effective_time_without_calendar_coverage():
    from portfolio_monitor.etf.sec import effective_for
    assert effective_for(date(2026, 9, 30), []) == (datetime(2026, 10, 1, 13, 30, tzinfo=timezone.utc), "rule")
    assert effective_for(date(2026, 10, 2), []) == (datetime(2026, 10, 5, 13, 30, tzinfo=timezone.utc), "rule")


def test_eur_future_without_notional_currency_is_unmapped_and_gaps_are_not_coverage():
    from portfolio_monitor.etf.sec import effective_for
    from portfolio_monitor.market.feeds import Session
    eur = item("EUR FUT", "DE", "2", "0.2", None, None, None, "N/A", deriv=FUTURE).replace(
        "<curCd>USD</curCd>", "<curCd>EUR</curCd>")
    rows = parse_nport(DOC.replace(b"</invstOrSecs>", eur.encode() + b"</invstOrSecs>"))[1].holdings
    assert [h.notional for h in rows if h.raw_name.endswith("EUR FUT")] == [None]
    sep1 = datetime(2026, 9, 1, 13, 30, tzinfo=timezone.utc)
    oct20 = datetime(2026, 10, 20, 13, 30, tzinfo=timezone.utc)
    assert effective_for(date(2026, 9, 30), [[Session(sep1, sep1)], [Session(oct20, oct20)]]) == \
        (datetime(2026, 10, 1, 13, 30, tzinfo=timezone.utc), "rule")
    oct1 = datetime(2026, 10, 1, 13, 30, tzinfo=timezone.utc)
    assert effective_for(date(2026, 9, 30), [[Session(sep1, sep1), Session(oct1, oct1)]]) == (oct1, "rule")


def test_ticker_map_with_wrong_shape_is_not_cached(monkeypatch):
    import portfolio_monitor.etf.sec as sec
    clock = {"t": 100.0}
    monkeypatch.setattr(sec, "monotonic", lambda: clock["t"])
    calls = []

    def handler(request):
        calls.append(1)
        body = {"fields": ["cik", "seriesId", "classId", "symbol"], "data": "junk"} if len(calls) == 1 else \
            json.loads(TICKERS)
        return httpx.Response(200, content=json.dumps(body).encode())

    client = SecClient(AGENT, transport=httpx.MockTransport(handler))
    with pytest.raises(SecError):
        asyncio.run(client.series_for("IVV"))
    clock["t"] += sec.FAILURE_BACKOFF + 1
    assert asyncio.run(client.series_for("IVV")) == "S000004310"


def test_compressed_bodies_are_rejected():
    client = SecClient(AGENT, transport=httpx.MockTransport(
        lambda r: httpx.Response(200, content=b"x", headers={"Content-Encoding": "gzip"})))
    with pytest.raises(Exception, match="compressed|encoding"):
        asyncio.run(client.series_for("IVV"))


def test_ticker_map_without_valid_series_is_not_cached(monkeypatch):
    import portfolio_monitor.etf.sec as sec
    clock = {"t": 100.0}
    monkeypatch.setattr(sec, "monotonic", lambda: clock["t"])
    bad = json.dumps({"fields": ["cik", "seriesId", "classId", "symbol"], "data": [[1, "X1", "C1", "IVV"]]}).encode()
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, content=bad if len(calls) == 1 else TICKERS)

    client = SecClient(AGENT, transport=httpx.MockTransport(handler))
    with pytest.raises(SecError):
        asyncio.run(client.series_for("IVV"))
    clock["t"] += sec.FAILURE_BACKOFF + 1
    assert asyncio.run(client.series_for("IVV")) == "S000004310"


def test_unchanged_filing_keeps_unmapped_derivative_status(tmp_path):
    conn = connect(tmp_path / "s.db")
    migrate(conn)
    swap = item("TOTAL RETURN SWAP", "DE", "0", "0", deriv="<derivativeInfo><swapDeriv derivCat=\"SWP\">"
                "<notionalAmt>100</notionalAmt></swapDeriv></derivativeInfo>")
    doc = DOC.replace(b"</invstOrSecs>", swap.encode() + b"</invstOrSecs>")
    registry = {IVV: RegistryEntry(IVV, "BlackRock", "sec_nport", "IVV")}
    client = SecClient(AGENT, transport=transport([], doc))
    first = asyncio.run(collect(conn, client, registry, lambda: NOW))["stock:US:IVV"]
    second = asyncio.run(collect(conn, client, registry, lambda: NOW))["stock:US:IVV"]
    assert first == "new; 1 derivatives without mapped notional"
    assert second == "unchanged; 1 derivatives without mapped notional"


def test_manual_row_with_same_url_does_not_hide_sec_filing(tmp_path):
    from portfolio_monitor.etf.sec import document_url, parse_filing_feed
    from portfolio_monitor.etf.versions import Holding as H, Parsed as P, store_version
    conn = connect(tmp_path / "s.db")
    migrate(conn)
    url = document_url(parse_filing_feed(FEED))
    manual = P(date(2026, 9, 30), "issuer_full", [H("X", "security", None, weight=D(1))],
               effective_at=datetime(2026, 10, 1, tzinfo=timezone.utc))
    store_version(conn, IVV, manual, url, NOW, [], NOW)
    registry = {IVV: RegistryEntry(IVV, "BlackRock", "sec_nport", "IVV")}
    client = SecClient(AGENT, transport=transport([]))
    assert asyncio.run(collect(conn, client, registry, lambda: NOW)) == {"stock:US:IVV": "new"}


def test_discover_held_funds_only(tmp_path):
    from portfolio_monitor.etf.sec import discover
    held = [IVV, K("stock", "US", "NOTAFUND"), K("stock", "XKRX", "005930"), K("asset", "CRYPTO", "BTC")]
    client = SecClient(AGENT, transport=transport([]))
    found, failure = asyncio.run(discover(client, {}, held))
    assert failure is None and list(found) == [IVV] and found[IVV].source_ref == "IVV"
    assert asyncio.run(discover(client, {IVV: found[IVV]}, held)) == ({}, None)
    broken = SecClient(AGENT, transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    found, failure = asyncio.run(discover(broken, {}, held))
    assert found == {} and failure.startswith("failed:")


def test_collector_registers_discovered_funds(tmp_path, monkeypatch):
    from portfolio_monitor.collector import Collector
    from portfolio_monitor.config import AccountConfig, Settings
    from portfolio_monitor.market.book import QuoteBook
    from portfolio_monitor.models import AccountFetch, CashQuality, FetchStatus, NavQuality, Position

    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "c.db")
    migrate(conn)
    account = AccountConfig(id="dddddddd-dddd-4ddd-8ddd-dddddddddddd", provider="toss", type="brokerage", label="T",
                            secret="t")
    repo.register_account(conn, account, NOW)
    fetch = AccountFetch(account_id=account.id, status=FetchStatus.OK, requested_at=NOW, received_at=NOW, cash={},
                         cash_quality=CashQuality.EXACT, nav_quality=NavQuality.EXACT,
                         positions=[Position("p", IVV, D(1))])
    repo.record_fetch(conn, fetch, NOW, 0, NOW)
    ticks = iter(NOW + timedelta(seconds=30 * i) for i in range(1, 100))
    c = Collector(Settings(data_dir=tmp_path, secrets_file=tmp_path / "s.toml", accounts=(account,)), conn, {}, None,
                  None, QuoteBook(), clock=lambda: next(ticks))
    c.registry = {}
    c.sec = SecClient(AGENT, transport=transport([]))
    asyncio.run(c.refresh_sec(NOW))
    assert conn.execute("SELECT COUNT(*) FROM etf_versions").fetchone()[0] == 1
    row = conn.execute("SELECT valid_from, recorded_at FROM classifications WHERE fund = 1").fetchone()
    assert row[0] > iso(NOW) and row[1] > iso(NOW)


def test_ticker_map_refreshes_after_a_day(monkeypatch):
    import portfolio_monitor.etf.sec as sec
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, content=TICKERS)

    client = SecClient(AGENT, transport=httpx.MockTransport(handler))
    clock = {"t": 1000.0}
    monkeypatch.setattr(sec, "monotonic", lambda: clock["t"])
    asyncio.run(client.series_for("IVV"))
    asyncio.run(client.series_for("IVV"))
    clock["t"] += sec.TICKER_MAP_AGE + 1
    asyncio.run(client.series_for("IVV"))
    assert len(calls) == 2


def test_discovery_stops_after_first_lookup_failure():
    from portfolio_monitor.etf.sec import discover
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503)

    held = [K("stock", "US", s) for s in ("AAA", "BBB", "CCC")]
    found, failure = asyncio.run(discover(SecClient(AGENT, transport=httpx.MockTransport(handler)), {}, held))
    assert found == {} and failure and len(calls) == 1


def test_sec_job_does_not_block_market_refresh(tmp_path, monkeypatch):
    from portfolio_monitor.collector import Collector
    from portfolio_monitor.config import Settings
    from portfolio_monitor.market.book import QuoteBook

    conn = connect(tmp_path / "c.db")
    migrate(conn)
    c = Collector(Settings(data_dir=tmp_path, secrets_file=tmp_path / "s.toml", accounts=()), conn, {}, None, None,
                  QuoteBook(), clock=lambda: NOW)
    started = asyncio.Event()

    async def slow(now):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(c, "refresh_sec", slow)

    async def run():
        await asyncio.wait_for(c.refresh_market(), 5)
        await asyncio.wait_for(started.wait(), 5)
        c.sec_task.cancel()

    asyncio.run(run())


def test_mapped_and_unmapped_legs_stay_separate():
    unmapped = item("SPLIT FUT", "DE", "2", "0.2", "US00000000X1", None, None, "N/A",
                    deriv="<derivativeInfo><swapDeriv derivCat=\"SWP\"><notionalAmt>9</notionalAmt></swapDeriv>"
                          "</derivativeInfo>")
    mapped = item("SPLIT FUT", "DE", "3", "0.3", "US00000000X1", None, None, "N/A", deriv=FUTURE)
    doc = DOC.replace(b"</invstOrSecs>", (unmapped + mapped).encode() + b"</invstOrSecs>")
    legs = sorted((h.notional is None, h.market_value) for h in parse_nport(doc)[1].holdings
                  if "SPLIT FUT" in (h.raw_name or ""))
    assert legs == [(False, D(3)), (True, D(2))]


def test_ticker_map_failure_backs_off(monkeypatch):
    import portfolio_monitor.etf.sec as sec
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503)

    clock = {"t": 5000.0}
    monkeypatch.setattr(sec, "monotonic", lambda: clock["t"])
    client = SecClient(AGENT, transport=httpx.MockTransport(handler))
    for _ in range(3):
        with pytest.raises(Exception):
            asyncio.run(client.series_for("IVV"))
    assert len(calls) == 1
    clock["t"] += sec.FAILURE_BACKOFF + 1
    with pytest.raises(Exception):
        asyncio.run(client.series_for("IVV"))
    assert len(calls) == 2


def test_malformed_ticker_map_also_backs_off(monkeypatch):
    import portfolio_monitor.etf.sec as sec
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, content=b"not json")

    clock = {"t": 9000.0}
    monkeypatch.setattr(sec, "monotonic", lambda: clock["t"])
    client = SecClient(AGENT, transport=httpx.MockTransport(handler))
    for _ in range(3):
        with pytest.raises(SecError):
            asyncio.run(client.series_for("IVV"))
    assert len(calls) == 1


def test_fund_level_assets_and_liabilities_balance_holdings():
    levered = DOC.replace(b"<totAssets>1010</totAssets><netAssets>1000</netAssets>",
                          b"<totAssets>1150</totAssets><totLiabs>150</totLiabs><netAssets>1000</netAssets>")
    levered = levered.replace(b"<valUSD>600</valUSD>", b"<valUSD>725</valUSD>")
    series, parsed = parse_nport(levered)
    rows = {h.component_key: h for h in parsed.holdings}
    assert rows["other-liabilities"].kind == "cash" and rows["other-liabilities"].market_value == D(-150)
    assert rows["other-assets"].market_value == D(1150) - D(725 + 300 + 50 + 10 + 40)
    assert validate(parsed, None)[:2] == ("complete", D(1))
    unbalanced = DOC.replace(b"<valUSD>600</valUSD>", b"<valUSD>725</valUSD>")
    assert validate(parse_nport(unbalanced)[1], None)[0] == "failed"


def test_balancing_rejects_impossible_or_unexplained_residuals():
    omitted = DOC.replace(item("APPLE INC", "EC", "300", "30", "US0378331005", "AAPL", 1).encode(), b"").replace(
        b"<totAssets>1010</totAssets><netAssets>1000</netAssets>",
        b"<totAssets>1000</totAssets><totLiabs>0</totLiabs><netAssets>1000</netAssets>")
    with pytest.raises(SecError, match="receivables limit"):
        parse_nport(omitted)
    over = DOC.replace(b"<totAssets>1010</totAssets><netAssets>1000</netAssets>",
                       b"<totAssets>900</totAssets><totLiabs>0</totLiabs><netAssets>1000</netAssets>")
    with pytest.raises(SecError, match="inconsistent"):
        parse_nport(over)


def test_previously_rejected_filing_is_reparsed(tmp_path, monkeypatch):
    conn = connect(tmp_path / "s.db")
    migrate(conn)
    registry = {IVV: RegistryEntry(IVV, "BlackRock", "sec_nport", "IVV")}
    bad = DOC.replace(b"<valUSD>600</valUSD>", b"<valUSD>725</valUSD>")
    first = asyncio.run(collect(conn, SecClient(AGENT, transport=transport([], bad)), registry, lambda: NOW))
    assert first["stock:US:IVV"].startswith("failed:")
    fixed = bad.replace(b"<totAssets>1010</totAssets><netAssets>1000</netAssets>",
                        b"<totAssets>1150</totAssets><totLiabs>150</totLiabs><netAssets>1000</netAssets>")
    same = asyncio.run(collect(conn, SecClient(AGENT, transport=transport([], fixed)), registry, lambda: NOW))
    assert same["stock:US:IVV"] == "failed: unchanged"
    import portfolio_monitor.etf.sec as sec
    monkeypatch.setattr(sec, "PARSER_REVISION", "nport-next")
    again = asyncio.run(collect(conn, SecClient(AGENT, transport=transport([], fixed)), registry, lambda: NOW))
    assert again["stock:US:IVV"] in ("new", "correction")


def test_offsetting_unexplained_totals_reject_and_cash_rows_do_not_count():
    offset = DOC.replace(b"<totAssets>1010</totAssets><netAssets>1000</netAssets>",
                         b"<totAssets>1300</totAssets><totLiabs>300</totLiabs><netAssets>1000</netAssets>")
    with pytest.raises(SecError, match="receivables limit"):
        parse_nport(offset)
    small = DOC.replace(b"<totAssets>1010</totAssets><netAssets>1000</netAssets>",
                        b"<totAssets>1020</totAssets><totLiabs>20</totLiabs><netAssets>1000</netAssets>")
    parsed = parse_nport(small)[1]
    non_cash = sum(1 for h in parsed.holdings if h.kind != "cash")
    assert validate(parsed, non_cash)[0] == "complete"


def swap_item(rec_rate="N/A", pay_rate="FEDL01", currency="USD", notional="1600", value="5"):
    deriv = ('<derivativeInfo><swapDeriv derivCat="SWP"><descRefInstrmnt><indexBasketInfo>'
             '<indexName>Synthetic Health Index</indexName><indexIdentifier>X</indexIdentifier></indexBasketInfo>'
             f'</descRefInstrmnt><swapFlag>Y</swapFlag><floatingRecDesc curCd="USD" fixedOrFloating="Floating" '
             f'floatingRtIndex="{rec_rate}"/><floatingPmntDesc curCd="USD" fixedOrFloating="Floating" '
             f'floatingRtIndex="{pay_rate}"/><notionalAmt>{notional}</notionalAmt><curCd>{currency}</curCd>'
             f'<unrealizedAppr>{value}</unrealizedAppr></swapDeriv></derivativeInfo>')
    return item("TRS", "DE", value, "0.5", None, None, None, "N/A", deriv=deriv)


def test_index_total_return_swaps_are_parsed_with_direction():
    for rec, pay, sign in (("N/A", "FEDL01", 1), ("FEDL01", "N/A", -1)):
        doc = DOC.replace(b"</invstOrSecs>", swap_item(rec, pay).encode() + b"</invstOrSecs>")
        swap = next(h for h in parse_nport(doc)[1].holdings if h.raw_name.startswith("[index swap] "))
        assert (swap.kind, swap.notional, swap.market_value) == ("derivative", D(1600) * sign, D(5))
        assert swap.raw_name.split(" | ")[0][30:] == "Synthetic Health Index"
    for bad in (swap_item("N/A", "N/A"), swap_item("A", "B"), swap_item(currency="EUR"), swap_item(notional="-5")):
        doc = DOC.replace(b"</invstOrSecs>", bad.encode() + b"</invstOrSecs>")
        swap = next(h for h in parse_nport(doc)[1].holdings if "TRS" in (h.raw_name or ""))
        assert swap.notional is None and swap.raw_name.startswith("[notional not mapped] ")


def test_swap_legs_must_match_the_supported_shape_and_stay_separate():
    fixed_leg = swap_item().replace('fixedOrFloating="Floating" floatingRtIndex="N/A"', 'fixedOrFloating="Fixed"')
    doc = DOC.replace(b"</invstOrSecs>", fixed_leg.encode() + b"</invstOrSecs>")
    swap = next(h for h in parse_nport(doc)[1].holdings if "TRS" in (h.raw_name or ""))
    assert swap.notional is None
    shared = swap_item().replace("<identifiers></identifiers>", '<identifiers><isin value="US00000000Z9"/></identifiers>')
    future = item("FUT", "DE", "1", "0.1", "US00000000Z9", None, None, "N/A", deriv=FUTURE)
    for order in ((shared, future), (future, shared)):
        rows = parse_nport(DOC.replace(b"</invstOrSecs>", "".join(order).encode() + b"</invstOrSecs>"))[1].holdings
        legs = sorted(((h.raw_name or "").startswith("[index swap] "), h.notional) for h in rows
                      if h.component_key.startswith("US00000000Z9"))
        assert legs == [(False, D(-400)), (True, D(1600))]


def test_known_version_lookup_breaks_timestamp_ties_by_id(tmp_path):
    import portfolio_monitor.etf.sec as sec
    from portfolio_monitor.etf.sec import document_url
    from portfolio_monitor.etf.versions import store_version
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    url = document_url(parse_filing_feed(FEED))
    parsed = parse_nport(DOC)[1]
    parsed.origin, parsed.effective_at = "sec", NOW
    parsed.parser_revision = "old"
    store_version(conn, IVV, parsed, url, NOW, [], NOW)
    parsed.parser_revision = sec.PARSER_REVISION
    store_version(conn, IVV, parsed, url, NOW, [], NOW)
    seen = []
    client = SecClient(AGENT, transport=transport(seen))
    registry = {IVV: RegistryEntry(IVV, "BlackRock", "sec_nport", "IVV")}
    assert asyncio.run(collect(conn, client, registry, lambda: NOW)) == {"stock:US:IVV": "unchanged"}
    assert not any("primary_doc" in path for path, _ in seen)


def test_swap_rates_index_identity_and_merge_by_index():
    for pay in ("   ", "NONE", "n/a", ""):
        doc = DOC.replace(b"</invstOrSecs>", swap_item("N/A", pay).encode() + b"</invstOrSecs>")
        swap = next(h for h in parse_nport(doc)[1].holdings if "TRS" in (h.raw_name or ""))
        assert swap.notional is None, pay
    a = swap_item().replace("<identifiers></identifiers>", '<identifiers><isin value="US00000000Q1"/></identifiers>')
    b = a.replace("Synthetic Health Index", "Other Index").replace('floatingRtIndex="N/A"/><floatingPmntDesc curCd="USD" '
                                                                    'fixedOrFloating="Floating" floatingRtIndex="FEDL01"',
                                                                    'floatingRtIndex="FEDL01"/><floatingPmntDesc '
                                                                    'curCd="USD" fixedOrFloating="Floating" '
                                                                    'floatingRtIndex="N/A"')
    rows = parse_nport(DOC.replace(b"</invstOrSecs>", (a + b).encode() + b"</invstOrSecs>"))[1].holdings
    swaps = sorted((h.raw_name.split(" | ")[0][30:], h.notional) for h in rows
                   if h.component_key.startswith("US00000000Q1"))
    assert swaps == [("Other Index", D(-1600)), ("Synthetic Health Index", D(1600))]


def test_index_identity_uses_identifier_and_full_name():
    def doc(*items):
        return DOC.replace(b"</invstOrSecs>", "".join(items).encode() + b"</invstOrSecs>")
    base = swap_item().replace("<identifiers></identifiers>", '<identifiers><isin value="US00000000Q1"/></identifiers>')
    other_id = base.replace("<indexIdentifier>X</indexIdentifier>", "<indexIdentifier>Y</indexIdentifier>")
    long_a = base.replace("Synthetic Health Index", "L" * 130 + "A")
    long_b = base.replace("Synthetic Health Index", "L" * 130 + "B")
    for pair in ((base, other_id), (long_a, long_b)):
        rows = [h for h in parse_nport(doc(*pair))[1].holdings if h.component_key.startswith("US00000000Q1")]
        assert len(rows) == 2 and all(h.notional == D(1600) for h in rows)
        assert len({h.raw_name.split(" | ")[0] for h in rows}) == 2
    piped = base.replace("Synthetic Health Index", "Alpha | Beta")
    swap = next(h for h in parse_nport(doc(piped))[1].holdings if h.component_key.startswith("US00000000Q1"))
    assert swap.raw_name.split(" | ")[0].endswith("Alpha / Beta")


def test_repurchase_agreements_are_cash():
    repo_row = item("Repo", "RA", "50", "5", None, None, None, "Long")
    doc = DOC.replace(b"<totAssets>1010</totAssets>", b"<totAssets>1060</totAssets>")
    holdings = parse_nport(doc.replace(b"</invstOrSecs>", repo_row.encode() + b"</invstOrSecs>"))[1].holdings
    assert next(h for h in holdings if (h.raw_name or "").startswith("Repo")).kind == "cash"


def test_regression_later_accession_with_identical_holdings_is_downloaded_once(tmp_path):
    conn = connect(tmp_path / "s.db")
    migrate(conn)
    registry = {IVV: RegistryEntry(IVV, "BlackRock", "sec_nport", "IVV")}
    assert asyncio.run(collect(conn, SecClient(AGENT, transport=transport([])), registry, lambda: NOW)) == \
        {"stock:US:IVV": "new"}
    newer = FEED.replace(b"26-100001", b"26-100002").replace(b"26100001", b"26100002") \
        .replace(b"2026-11-25", b"2026-11-26")
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path == "/files/company_tickers_mf.json":
            return httpx.Response(200, content=TICKERS)
        if request.url.path == "/cgi-bin/browse-edgar":
            return httpx.Response(200, content=newer)
        if request.url.path == "/Archives/edgar/data/1100663/000175272426100002/primary_doc.xml":
            return httpx.Response(200, content=DOC)
        return httpx.Response(404)
    client = SecClient(AGENT, transport=httpx.MockTransport(handler))
    for _ in range(3):
        assert asyncio.run(collect(conn, client, registry, lambda: NOW)) == {"stock:US:IVV": "unchanged"}
    assert sum(1 for p in seen if p.endswith("primary_doc.xml")) == 1


def test_regression_opposite_swaps_on_same_index_keep_long_and_short():
    a = swap_item().replace("<identifiers></identifiers>", '<identifiers><isin value="US00000000Q1"/></identifiers>')
    b = a.replace('floatingRtIndex="N/A"/><floatingPmntDesc curCd="USD" fixedOrFloating="Floating" '
                  'floatingRtIndex="FEDL01"', 'floatingRtIndex="FEDL01"/><floatingPmntDesc curCd="USD" '
                  'fixedOrFloating="Floating" floatingRtIndex="N/A"')
    for order in ((a, b), (b, a)):
        rows = parse_nport(DOC.replace(b"</invstOrSecs>", "".join(order).encode() + b"</invstOrSecs>"))[1].holdings
        assert sorted(h.notional for h in rows if h.component_key.startswith("US00000000Q1")) == [D(-1600), D(1600)]


@pytest.mark.parametrize("rate", ["UNKNOWN", "N.A.", "N.A", "TBD", "OTHER", "NONE", "NULL", "NA"])
def test_regression_placeholder_financing_rates_stay_unmapped(rate):
    doc = DOC.replace(b"</invstOrSecs>", swap_item("N/A", rate).encode() + b"</invstOrSecs>")
    swap = next(h for h in parse_nport(doc)[1].holdings if "TRS" in (h.raw_name or ""))
    assert swap.notional is None


TRUST = K("stock", "US", "TRST")
TRUST_DOC = DOC.replace(b"<seriesId>S000004310</seriesId>", b"<regCik>1100663</regCik>")


def trust_client(doc=TRUST_DOC, feed=FEED):
    def handler(request):
        if request.url.path == "/files/company_tickers.json":
            return httpx.Response(200, content=json.dumps({"0": {"cik_str": 1100663, "ticker": "TRST"},
                                                           "1": {"cik_str": "x", "ticker": "BADC"}}).encode())
        if request.url.path == "/cgi-bin/browse-edgar" and request.url.params["CIK"] == "0001100663":
            assert request.url.params["type"] == "NPORT-P"
            return httpx.Response(200, content=feed)
        return transport([], doc).handler(request)
    return SecClient(AGENT, transport=httpx.MockTransport(handler))


def test_trust_without_a_series_is_collected_by_registrant(tmp_path):
    conn = connect(tmp_path / "s.db")
    migrate(conn)
    registry = {TRUST: RegistryEntry(TRUST, "x", "sec_nport", "TRST")}
    client = trust_client()
    assert asyncio.run(collect(conn, client, registry, lambda: NOW)) == {"stock:US:TRST": "new"}
    assert asyncio.run(collect(conn, client, registry, lambda: NOW)) == {"stock:US:TRST": "unchanged"}


@pytest.mark.parametrize("doc", [DOC, TRUST_DOC.replace(b"1100663", b"1100664"),
                                 TRUST_DOC.replace(b"<regCik>1100663</regCik>", b"")])
def test_trust_filing_of_another_registrant_or_series_is_rejected(tmp_path, doc):
    conn = connect(tmp_path / "s.db")
    migrate(conn)
    registry = {TRUST: RegistryEntry(TRUST, "x", "sec_nport", "TRST")}
    assert asyncio.run(collect(conn, trust_client(doc), registry, lambda: NOW))["stock:US:TRST"].startswith("failed")
    assert conn.execute("SELECT COUNT(*) FROM etf_versions").fetchone()[0] == 0


def test_discovery_adds_held_trust_funds_only_when_they_report_holdings():
    bad, held = K("stock", "US", "BADC"), [K("stock", "US", "BADC"), TRUST]
    found, failure = asyncio.run(discover(trust_client(), {}, held, {TRUST, bad}))
    assert list(found) == [TRUST] and failure == "failed: SecError"
    assert asyncio.run(discover(trust_client(), {}, held, set())) == ({}, None)
    empty = FEED.replace(b"NPORT-P", b"N-CSR")
    assert asyncio.run(discover(trust_client(feed=empty), {}, [TRUST], {TRUST})) == ({}, None)


@pytest.mark.parametrize("held, open_alerts", [(True, ["sec:holdings"]), (False, [])])
def test_holdings_warning_covers_only_held_funds(tmp_path, monkeypatch, held, open_alerts):
    from portfolio_monitor.collector import Collector
    from portfolio_monitor.config import Settings
    from portfolio_monitor.market.book import QuoteBook

    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "s.db")
    migrate(conn)
    c = Collector(Settings(data_dir=tmp_path, secrets_file=tmp_path / "s.toml", accounts=()), conn, {}, None, None,
                  QuoteBook(), clock=lambda: NOW)
    c.registry = {IVV: RegistryEntry(IVV, "BlackRock", "sec_nport", "IVV")}
    c.sec = SecClient(AGENT, transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    keys = {IVV}
    monkeypatch.setattr(repo, "latest_position_keys", lambda *a: keys)
    asyncio.run(c.refresh_sec(NOW))
    assert conn.execute("SELECT COUNT(*) FROM alerts WHERE resolved_at IS NULL").fetchone()[0] == 1
    if not held:
        keys.clear()
    asyncio.run(c.refresh_sec(NOW))
    assert [r[0] for r in conn.execute("SELECT alert_key FROM alerts WHERE resolved_at IS NULL")] == open_alerts


def rights(value, *amounts, currency="USD"):
    notional = "".join(f'<notionalAmt amt="{a}" curCd="{currency}"/>' for a in amounts)
    return item("CONTRA RIGHT", "DE", value, "0", "US0000000R01", payoff="N/A", deriv=(
        f'<derivativeInfo><othDeriv derivCat="OTH" othDesc="rights"><notionalAmts>{notional}</notionalAmts>'
        "</othDeriv></derivativeInfo>"))


def swap(value, notional):
    return item("SWAP", "DE", value, "0", "US0000000S01", payoff="N/A", deriv=(
        f'<derivativeInfo><swapDeriv derivCat="SWP"><notionalAmt>{notional}</notionalAmt><curCd>USD</curCd>'
        "</swapDeriv></derivativeInfo>"))


@pytest.mark.parametrize("legs, count", [
    (rights("0.01", "1"), 0),
    (rights("0.01"), 1),
    (rights("0.01", "1", "0.2"), 1),
    (rights("2", "0.5"), 1),
    (rights("0.01", "0.5", currency="EUR"), 1),
    (rights("0.01", "XXXX"), 1),
    (swap("0", "500"), 1),
    (rights("0.01", "0.6") + swap("0", "0.3"), 0),
    (rights("0.01", "0.6") + swap("0", "0.6"), 2),
    (rights("0.01", "0.1") + item("OPTION", "DE", "0.01", "0", deriv="<derivativeInfo><optionSwaptionWarrantDeriv/>"
                                  "</derivativeInfo>"), 2)])
def test_only_material_or_unsized_unmapped_derivatives_are_reported(tmp_path, legs, count):
    conn = connect(tmp_path / "s.db")
    migrate(conn)
    doc = DOC.replace(b"</invstOrSecs>", legs.encode() + b"</invstOrSecs>")
    client = SecClient(AGENT, transport=transport([], doc))
    registry = {IVV: RegistryEntry(IVV, "BlackRock", "sec_nport", "IVV")}
    suffix = f"; {count} derivatives without mapped notional" if count else ""
    for status in ("new", "unchanged"):
        assert asyncio.run(collect(conn, client, registry, lambda: NOW)) == {"stock:US:IVV": status + suffix}
    names = [r[0] for r in conn.execute("SELECT raw_name FROM etf_holdings WHERE raw_name LIKE '[notional %'")]
    assert len(names) == legs.count("<invstOrSec>")
    assert all(("[immaterial]" in n) == (count == 0) for n in names)


def test_amended_notional_changes_the_stored_materiality(tmp_path):
    conn = connect(tmp_path / "s.db")
    migrate(conn)
    registry = {IVV: RegistryEntry(IVV, "BlackRock", "sec_nport", "IVV")}
    amended = FEED.replace(b"0001752724-26-100001", b"0001752724-26-100002").replace(
        b"000175272426100001", b"000175272426100002")
    results = []
    for feed, notional in ((FEED, "0.5"), (amended, "500"), (amended, "500")):
        doc = DOC.replace(b"</invstOrSecs>", rights("0.01", notional).encode() + b"</invstOrSecs>")

        def handler(request, feed=feed, doc=doc):
            if request.url.path == "/cgi-bin/browse-edgar":
                return httpx.Response(200, content=feed)
            return httpx.Response(200, content=TICKERS if request.url.path.endswith(".json") else doc)
        client = SecClient(AGENT, transport=httpx.MockTransport(handler))
        results.append(asyncio.run(collect(conn, client, registry, lambda: NOW))["stock:US:IVV"])
    gap = "; 1 derivatives without mapped notional"
    assert results == ["new", "correction" + gap, "unchanged" + gap]


@pytest.fixture
def held_fund(tmp_path, monkeypatch):
    from portfolio_monitor.collector import Collector
    from portfolio_monitor.config import AccountConfig, Settings
    from portfolio_monitor.market.book import QuoteBook
    from portfolio_monitor.models import AccountFetch, CashQuality, FetchStatus, NavQuality, Position

    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "c.db")
    migrate(conn)
    account = AccountConfig(id="dddddddd-dddd-4ddd-8ddd-dddddddddddd", provider="toss", type="brokerage", label="T",
                            secret="t")
    repo.register_account(conn, account, NOW)
    clock = [NOW]
    c = Collector(Settings(data_dir=tmp_path, secrets_file=tmp_path / "s.toml", accounts=(account,)), conn, {}, None,
                  None, QuoteBook(), clock=lambda: clock[0])
    c.registry = {IVV: RegistryEntry(IVV, "BlackRock", "sec_nport", "IVV")}
    c.sectors_at = c.rebalance_at = NOW + timedelta(days=9)

    def step(doc, *held):
        clock[0] += timedelta(minutes=1)
        repo.record_fetch(conn, AccountFetch(
            account_id=account.id, status=FetchStatus.OK, requested_at=clock[0], received_at=clock[0], cash={},
            cash_quality=CashQuality.EXACT, nav_quality=NavQuality.EXACT,
            positions=[Position(k.symbol, k, D(1)) for k in held]), clock[0], 0, clock[0])
        c.sec = SecClient(AGENT, transport=transport([], doc) if doc else httpx.MockTransport(
            lambda r: httpx.Response(503)))

        async def run():
            await c.refresh_market()
            if c.sec_task is not None:
                await c.sec_task
        asyncio.run(run())
        return [r[0] for r in conn.execute("SELECT message FROM alerts WHERE alert_key = 'sec:holdings' "
                                           "AND resolved_at IS NULL")]
    return c, step


def test_holdings_warning_names_its_cause_and_ends_with_the_position(held_fund, caplog):
    c, step = held_fund
    doc = DOC.replace(b"</invstOrSecs>", swap("0", "500").encode() + b"</invstOrSecs>")
    cause = "SEC holdings incomplete (derivatives without mapped notional) for"
    assert step(doc, IVV) == [f"{cause} stock:US:IVV"]
    c.sec_task = None
    assert step(doc) == [] and c.sec_task is None
    assert step(doc, IVV) == [f"{cause} stock:US:IVV"] and c.sec_task is None
    c.sec_at = None
    assert step(doc) == []
    assert f"{cause.replace(' for', '')} for reference ETFs: stock:US:IVV" in caplog.text
    c.sec_at = None
    assert step(None, IVV) == ["SEC holdings unavailable or rejected for stock:US:IVV"]


def test_immaterial_position_of_a_held_fund_raises_nothing(held_fund):
    c, step = held_fund
    doc = DOC.replace(b"</invstOrSecs>", rights("0.01", "0.5").encode() + b"</invstOrSecs>")
    assert step(doc, IVV) == [] and not any(c.sec_gaps.values())


def test_sec_check_accepts_trust_funds(monkeypatch, capsys):
    from portfolio_monitor.etf import importer
    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    monkeypatch.setattr(importer, "SecClient", lambda agent: trust_client())
    assert asyncio.run(importer.sec_check("TRST")) == 0
    assert "TRST: fund 0001100663, filing 0001752724-26-100001" in capsys.readouterr().out


def test_failed_collection_warning_outlives_a_sale(held_fund, monkeypatch):
    import portfolio_monitor.collector as module
    c, step = held_fund
    doc = DOC.replace(b"</invstOrSecs>", swap("0", "500").encode() + b"</invstOrSecs>")
    step(doc, IVV)

    async def broken(*_):
        raise SecError("x")
    monkeypatch.setattr(module, "collect", broken)
    c.sec_at = None
    failed = ["SEC holdings collection failed (SecError)"]
    assert step(doc, IVV) == failed and step(doc) == failed
