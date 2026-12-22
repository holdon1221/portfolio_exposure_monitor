import asyncio
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import httpx
import pytest

from portfolio_monitor.adapters.common import ParseError
from portfolio_monitor.adapters.kiwoom import KiwoomAdapter
from portfolio_monitor.adapters.toss import TossAdapter
from portfolio_monitor.classification.krx import krx_rows, load_krx_mapping
from portfolio_monitor.classification.resolver import classifier_at, load_toss_mapping, share_class_rows, sync_toss, \
    toss_rows, toss_targets
from portfolio_monitor.classification.taxonomy import TaxonomyError, load_taxonomy
from portfolio_monitor.collector import Collector
from portfolio_monitor.config import AccountConfig, Settings
from portfolio_monitor.market.book import QuoteBook
from portfolio_monitor.market.feeds import toss_listings
from portfolio_monitor.models import AccountFetch, CashQuality, FetchStatus, InstrumentKey as K, NavQuality, Position
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate

TAX = load_taxonomy()
MAPPING = load_krx_mapping(TAX)
NOW = datetime(2026, 12, 22, tzinfo=timezone.utc)
A = K("stock", "XKRX", "900010")
PREFERRED = K("stock", "XKRX", "900015")
LATER = K("stock", "XKRX", "900020")
PHARMA = ("Health Care", "Pharmaceuticals & Biotechnology")


def levels(row):
    return tuple(row[f] for f in ("sector", "industry_group", "industry", "sub_industry") if row[f])


def krx(candidates, *industry, reason="conflicting_toss_sectors"):
    found, vetoed = krx_rows(TAX, {}, {A: reason}, {A: set(candidates)}, {A: industry}, MAPPING, NOW)
    assert vetoed == {}
    return found.get(A)


@pytest.mark.parametrize("candidates, industry, expected", [
    ((), ("거래소", "제약"), PHARMA),
    ((), ("리츠", "금융"), ("Real Estate", "Real Estate", "REITs")),
    ((), ("스팩", "코스닥", "금융"), ("Financials",)),
    ((), ("거래소", "금융"), None),
    ((), ("거래소", "전기/전자"), None),
    ((), ("거래소", "처음 보는 업종"), None),
    ((), (), None),
    (("Automobile Manufacturers", "Financials"), ("거래소", "운송장비/부품"),
     ("Consumer Discretionary", "Automobiles", "Automobiles & Components", "Automobile Manufacturers")),
    (("Biotechnology", "Branded Pharmaceuticals", "Personal Care & Cosmetics"), ("제약",), PHARMA),
    (("Health Care", "Personal Care & Cosmetics"), ("제약",), PHARMA),
    (("Steel", "Personal Care & Cosmetics"), ("제약",), None),
    (("Auto Parts", "Industrial Machinery"), ("운송장비/부품",), None)])
def test_krx_industry_fills_gaps_and_settles_conflicts_only_with_agreement(candidates, industry, expected):
    row = krx(candidates, *industry)
    assert (row and levels(row)) == expected
    if row:
        assert row["source"] == "krx_industry" and row["evidence"]["krx_industry"] in industry
        assert ("toss_candidates" in row["evidence"]) == bool(candidates)


def test_contradicting_official_industry_leaves_the_stock_unresolved():
    sectors, members = {"1": ("반도체", None)}, {("KR", A.symbol): {"1"}}
    rows, problems = toss_rows(TAX, sectors, members, load_toss_mapping(TAX), [A], NOW)
    assert problems == {} and levels(rows[A]) == ("Information Technology", "Semiconductors & Equipment")
    assert krx_rows(TAX, rows, {}, {}, {A: ("제약",)}, MAPPING, NOW)[1] == \
        {A: "Information Technology > Semiconductors & Equipment"}
    for industry in (("전기/전자",), ("유통",), ("금속",), ()):
        assert krx_rows(TAX, rows, {}, {}, {A: industry}, MAPPING, NOW) == ({}, {})


@pytest.mark.parametrize("entry", ['name = "A"', 'name = ""\nprefix = "Energy"', 'name = "A"\nsectors = ["Energy"]',
                                   'name = "A"\nsectors = ["Energy", "Nope"]', 'name = "A"\nprefix = "Nope"',
                                   'name = "A"\nprefix = "Energy"\nsectors = ["Energy", "Materials"]',
                                   'name = "A"\nprefix = "Energy"\n[[industry]]\nname = "A"\nprefix = "Energy"'])
def test_krx_mapping_is_validated(tmp_path, entry):
    path = tmp_path / "k.toml"
    path.write_text("[[industry]]\n" + entry + "\n")
    with pytest.raises(TaxonomyError):
        load_krx_mapping(TAX, path)


@pytest.mark.parametrize("entry", ['path = "A"\nprefix = "Memory"', 'path = "A"\nsub_industry = "Energy"',
                                   'path = []\nprefix = "Energy"', 'path = ["A", 1]\nprefix = "Energy"',
                                   'path = "A"\nprefix = "Energy"\nsub_industry = "Memory"',
                                   'path = ["A", "A"]\nprefix = "Energy"', 'path = "A"\nprefix = "Energy > Nope"'])
def test_toss_prefix_mapping_is_validated(tmp_path, entry):
    path = tmp_path / "t.toml"
    path.write_text("[[sector]]\n" + entry + "\n")
    with pytest.raises(TaxonomyError):
        load_toss_mapping(TAX, path)


def test_nested_targets_use_the_deepest_and_market_specific_entries_win():
    sectors = {"1": ("의료", None), "2": ("제약", "1"), "3": ("전문의약품", "2"), "4": ("의료기기", "1")}
    mapping = {"의료": "Health Care", "의료/제약/전문의약품": "Branded Pharmaceuticals",
               "KR:의료/제약/전문의약품": "Health Care > Pharmaceuticals & Biotechnology > Pharmaceuticals"}
    us = K("stock", "US", "AAA")
    members = {("KR", A.symbol): {"1", "2", "3"}, ("US", "AAA"): {"3", "4"}}
    paths, unknown, targets = toss_targets(TAX, sectors, members, mapping, A)
    assert (paths, unknown, targets) == (["의료/제약/전문의약품"], [], {mapping["KR:의료/제약/전문의약품"]})
    assert toss_targets(TAX, sectors, members, mapping, us)[2] == {"Branded Pharmaceuticals"}


def toss_adapter(handler):
    def respond(request):
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "t", "token_type": "Bearer", "expires_in": 86400})
        return httpx.Response(200, json={"result": handler(request)})
    adapter = TossAdapter("a", {"client_id": "i", "client_secret": "s"}, transport=httpx.MockTransport(respond))
    for spacing in adapter.state.spacing.values():
        spacing.min_interval = 0
    return adapter


def listing(symbol, isin, kind="STOCK", common=True):
    return {"symbol": symbol, "isinCode": isin, "securityType": kind, "isCommonShare": common}


KOSPI = [listing("900010", "KR7900010003"), listing("900015", "KR7900011001", common=False),
         listing("900020", "KR7900020002"), listing("900035", "KR7900031009", common=False),
         listing("900040", "KRG900000407", "ETN")]


def listing_handler(request):
    if request.url.path.endswith("/stocks/all"):
        return {"KOSPI": KOSPI, "NYSE": [listing("BAC", "US0605051046"), listing("BAC-P", "US0605055369", common=False),
                                         listing("TWOA", "US1111111046"), listing("TWOB", "US1111112036"),
                                         listing("TWO-P", "US1111113026", common=False)]}.get(
            request.url.params["market"], [listing("999990" if request.url.params["market"] == "KOSDAQ" else "ZZZ", None)])
    if request.url.path == "/api/v1/sectors":
        return {"sectors": [{"sectorId": "1", "name": "반도체", "parentSectorId": None}]}
    symbols = ["900010", "900020"] if request.url.params["marketCountry"] == "KR" else ["BAC"]
    return {"stocks": [{"symbol": s} for s in symbols]}


def test_preferred_shares_link_to_the_only_common_share_of_the_same_issuer():
    _, funds, commons = asyncio.run(toss_listings(toss_adapter(listing_handler)))
    assert commons == {PREFERRED: A, K("stock", "US", "BAC-P"): K("stock", "US", "BAC")}
    assert funds[K("stock", "XKRX", "900040")] is True


def test_share_class_follows_the_common_share_and_its_removal(tmp_path):
    conn = connect(tmp_path / "s.db")
    migrate(conn)
    row = krx((), "제약")
    sync_toss(conn, {A: row}, {}, NOW, TAX.version, source="krx_industry")
    rows, problems = share_class_rows(TAX, {PREFERRED: A}, repo.classifications_at(conn, NOW, NOW), NOW)
    assert problems == {} and levels(rows[PREFERRED]) == levels(row)
    assert (rows[PREFERRED]["entity"], rows[PREFERRED]["evidence"]) == \
        ("stock:XKRX:900010", {"common_share": "900010", "common_source": "krx_industry"})
    sync_toss(conn, rows, problems, NOW, TAX.version, source="share_class")
    later = NOW + timedelta(days=1)
    rows, problems = share_class_rows(TAX, {PREFERRED: A}, {}, later)
    sync_toss(conn, rows, problems, later, TAX.version, source="share_class")
    assert classifier_at(conn, later, later)(PREFERRED) is None
    assert classifier_at(conn, NOW, NOW)(PREFERRED).sector == "Health Care"


def kiwoom_adapter(lists, seen=None):
    def handler(request):
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"return_code": 0, "token": "k", "expires_dt": "20271202180000"})
        assert (request.url.path, request.headers["api-id"]) == ("/api/dostk/stkinfo", "ka10099")
        market = json.loads(request.content)["mrkt_tp"]
        if seen is not None:
            seen.append(market)
        if lists is None:
            return httpx.Response(503)
        return httpx.Response(200, json={"return_code": 0, "list": lists.get(market, [])})
    adapter = KiwoomAdapter("k", {"app_key": "a", "secret_key": "s"}, transport=httpx.MockTransport(handler))
    for spacing in adapter.state.spacing.values():
        spacing.min_interval = 0
    return adapter


def test_kiwoom_industries_are_read_from_both_markets():
    lists = {"0": [{"code": "900010", "companyClassName": "", "marketName": "거래소", "upName": "제약"}],
             "10": [{"code": "900030", "companyClassName": "스팩", "marketName": "코스닥", "upName": "금융"}]}
    assert asyncio.run(kiwoom_adapter(lists).industries()) == {"900010": ("거래소", "제약"),
                                                               "900030": ("스팩", "코스닥", "금융")}
    for bad in ({}, {"0": [{"code": None}]}, {"0": [{"code": "900010"}]}):
        with pytest.raises(ParseError):
            asyncio.run(kiwoom_adapter(bad).industries())


def test_new_holdings_are_classified_from_memory_and_survive_a_krx_outage(tmp_path):
    conn = connect(tmp_path / "c.db")
    migrate(conn)
    account = AccountConfig(id="dddddddd-dddd-4ddd-8ddd-dddddddddddd", provider="toss", type="brokerage", label="T",
                            secret="t")
    repo.register_account(conn, account, NOW)
    clock = lambda: clock.now  # noqa: E731
    clock.now = NOW
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return listing_handler(request)

    def hold(*keys):
        clock.now += timedelta(minutes=1)
        fetch = AccountFetch(account_id=account.id, status=FetchStatus.OK, requested_at=clock.now,
                             received_at=clock.now, cash={}, cash_quality=CashQuality.EXACT,
                             nav_quality=NavQuality.EXACT, positions=[Position(k.symbol, k, D(1)) for k in keys])
        repo.record_fetch(conn, fetch, clock.now, 0, clock.now)

    industry = {"0": [{"code": s, "upName": "전기/전자"} for s in ("900010", "900015")]
                + [{"code": "900020", "upName": "제약"}]}
    c = Collector(Settings(data_dir=tmp_path, secrets_file=tmp_path / "s.toml", accounts=(account,)), conn,
                  {"k": kiwoom_adapter(industry)}, toss_adapter(handler), None, QuoteBook(), clock=clock)

    async def tick():
        await c.refresh_market()
        if c.sectors_task:
            await c.sectors_task

    c.calendars_at = c.sec_at = c.rebalance_at = NOW + timedelta(days=9)
    hold(A)
    asyncio.run(tick())
    assert classifier_at(conn, clock(), clock())(A).industry_group == "Semiconductors & Equipment"
    calls.clear()
    hold(A, PREFERRED, LATER)
    asyncio.run(tick())
    assert not any("/sectors" in path or path.endswith("/stocks/all") for path in calls)
    classify = classifier_at(conn, clock(), clock())
    assert classify(PREFERRED).industry_group == "Semiconductors & Equipment"
    assert classify(PREFERRED).entity == "stock:XKRX:900010" and classify(LATER) is None
    state = json.loads(repo.latest_by_source(conn, "toss")[("stock", "XKRX", "900020")]["evidence"])
    assert state["reason"] == "krx_industry_disagrees"
    task = c.sectors_task
    asyncio.run(tick())
    assert c.sectors_task is task
    c.adapters = {"k": kiwoom_adapter(None)}
    c.industries = {}
    clock.now += timedelta(days=1)
    asyncio.run(tick())
    assert classifier_at(conn, clock(), clock())(A).sector == "Information Technology"
    assert classifier_at(conn, clock(), clock())(LATER) is None
    assert "classification:krx" in {r[0] for r in conn.execute("SELECT alert_key FROM alerts WHERE resolved_at IS NULL")}
