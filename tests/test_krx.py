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
from portfolio_monitor.classification.resolver import classifier_at, equity_row, load_toss_mapping, share_class_rows, sync_toss, \
    toss_rows, toss_targets
from portfolio_monitor.classification.taxonomy import TaxonomyError, load_taxonomy
from portfolio_monitor.collector import Collector
from portfolio_monitor.config import AccountConfig, Settings
from portfolio_monitor.etf.sec import SecError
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
HEALTH = ("Health Care",)
PHARMA = ("Health Care", "Pharmaceuticals & Biotechnology")


def levels(row):
    return tuple(row[f] for f in ("sector", "industry_group", "industry", "sub_industry") if row[f])


def krx(candidates, *industry, reason="conflicting_toss_sectors"):
    found, vetoed = krx_rows(TAX, {}, {A: reason}, {A: set(candidates)}, {A: industry}, MAPPING, NOW)
    assert vetoed == {}
    return found.get(A)


@pytest.mark.parametrize("candidates, industry, expected", [
    ((), ("거래소", "제약"), HEALTH),
    ((), ("리츠", "금융"), ("Real Estate", "Real Estate", "REITs")),
    ((), ("스팩", "코스닥", "금융"), ("Financials",)),
    ((), ("거래소", "금융"), None),
    ((), ("거래소", "전기/전자"), None),
    ((), ("거래소", "처음 보는 업종"), None),
    ((), (), None),
    (("Automobile Manufacturers", "Financials"), ("거래소", "운송장비/부품"),
     ("Consumer Discretionary", "Automobiles", "Automobiles & Components", "Automobile Manufacturers")),
    (("Biotechnology", "Branded Pharmaceuticals", "Personal Care & Cosmetics"), ("제약",), PHARMA),
    (("Medical Devices", "Personal Care & Cosmetics"), ("제약",),
     ("Health Care", "Health Care Equipment & Services", "Medical Devices", "Medical Devices")),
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
        result = handler(request)
        return httpx.Response(503) if result is None else httpx.Response(200, json={"result": result})
    adapter = TossAdapter("a", {"client_id": "i", "client_secret": "s"}, transport=httpx.MockTransport(respond))
    for spacing in adapter.state.spacing.values():
        spacing.min_interval = 0
    return adapter


def listing(symbol, isin, kind="STOCK", common=True):
    return {"symbol": symbol, "isinCode": isin, "securityType": kind, "isCommonShare": common}


KOSPI = [listing("900010", "KR7900010003"), listing("900015", "KR7900011001", common=False),
         listing("900020", "KR7900020002"), listing("900035", "KR7900031009", common=False),
         listing("900040", "KRG900000407", "ETN")]


EXTRA_US = []


def listing_handler(request):
    if request.url.path.endswith("/stocks/all"):
        return {"KOSPI": KOSPI, "NYSE": [listing("BAC", "US0605051046"), listing("BAC-P", "US0605055369", common=False),
                                         listing("TWOA", "US1111111046"), listing("TWOB", "US1111112036"),
                                         listing("TWO-P", "US1111113026", common=False), *EXTRA_US]}.get(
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


class Harness:
    def __init__(self, tmp_path, industries):
        self.conn = connect(tmp_path / "c.db")
        migrate(self.conn)
        self.now, self.calls, self.down = NOW, [], set()
        self.account = AccountConfig(id="dddddddd-dddd-4ddd-8ddd-dddddddddddd", provider="toss", type="brokerage",
                                     label="T", secret="t")
        repo.register_account(self.conn, self.account, NOW)
        self.collector = self.start(tmp_path, industries)

    def start(self, tmp_path, industries):
        c = Collector(Settings(data_dir=tmp_path, secrets_file=tmp_path / "s.toml", accounts=(self.account,)),
                      self.conn, {"k": kiwoom_adapter(industries)}, toss_adapter(self.respond), None, QuoteBook(),
                      clock=lambda: self.now)
        c.calendars_at = c.sec_at = c.rebalance_at = NOW + timedelta(days=9)
        self.collector = c
        return c

    def respond(self, request):
        self.calls.append(request.url.path)
        if request.url.path in self.down:
            return None
        return listing_handler(request)

    def hold(self, *keys):
        self.now += timedelta(minutes=1)
        repo.record_fetch(self.conn, AccountFetch(
            account_id=self.account.id, status=FetchStatus.OK, requested_at=self.now, received_at=self.now, cash={},
            cash_quality=CashQuality.EXACT, nav_quality=NavQuality.EXACT,
            positions=[Position(k.symbol, k, D(1)) for k in keys]), self.now, 0, self.now)

    def tick(self, **later):
        self.now += timedelta(**later)

        async def run():
            await self.collector.refresh_market()
            if self.collector.sectors_task and not self.collector.sectors_task.done():
                await self.collector.sectors_task
        asyncio.run(run())

    def classify(self, key):
        return classifier_at(self.conn, self.now, self.now)(key)

    def alerts(self):
        return {r[0] for r in self.conn.execute("SELECT alert_key FROM alerts WHERE resolved_at IS NULL")}


def upname(**names):
    return {"0": [{"code": code[1:], "upName": name} for code, name in names.items()]}


def test_new_holdings_are_classified_from_memory_and_survive_a_krx_outage(tmp_path):
    h = Harness(tmp_path, upname(k900010="전기/전자", k900015="전기/전자", k900020="제약"))
    h.hold(A)
    h.tick()
    assert h.classify(A).industry_group == "Semiconductors & Equipment"
    h.calls.clear()
    h.hold(A, PREFERRED, LATER)
    h.tick()
    assert not any("/sectors" in path or path.endswith("/stocks/all") for path in h.calls)
    assert h.classify(PREFERRED).industry_group == "Semiconductors & Equipment"
    assert h.classify(PREFERRED).entity == "stock:XKRX:900010" and h.classify(LATER) is None
    state = json.loads(repo.latest_by_source(h.conn, "toss")[("stock", "XKRX", "900020")]["evidence"])
    assert state["reason"] == "krx_industry_disagrees"
    task = h.collector.sectors_task
    h.tick()
    assert h.collector.sectors_task is task
    h.start(tmp_path, None)
    h.tick(days=1)
    assert h.classify(A).sector == "Information Technology" and h.classify(LATER) is None
    assert "classification:krx" in h.alerts()


def test_preferred_share_never_differs_from_its_common_share_through_a_listings_outage(tmp_path):
    h = Harness(tmp_path, upname(k900010="제약", k900015="제약"))
    h.down.add("/api/v1/stocks/all")
    h.hold(A, PREFERRED)
    h.tick()
    h.down.clear()
    h.tick(hours=1)
    assert h.classify(A) is None and h.classify(PREFERRED) is None
    h.down.add("/api/v1/stocks/all")
    for restart in (False, True):
        if restart:
            h.start(tmp_path, upname(k900010="제약", k900015="제약"))
        h.tick(days=1)
        assert h.classify(A) is None and h.classify(PREFERRED) is None


def test_reusing_lists_does_not_close_an_outage_warning(tmp_path):
    h = Harness(tmp_path, upname(k900010="전기/전자"))
    h.hold(A)
    h.tick()
    assert not h.alerts() & {"listings:toss", "classification:toss"}
    for path, alert in (("/api/v1/stocks/all", "listings:toss"), ("/api/v1/sectors", "classification:toss")):
        h.down = {path}
        h.tick(days=1)
        assert alert in h.alerts()
        h.tick(minutes=1)
        assert alert in h.alerts()
        h.down = set()
        h.tick(hours=1)
        assert alert not in h.alerts()


class Sec:
    def __init__(self):
        self.down = False

    async def cik_for(self, symbol):
        if self.down:
            raise SecError("down")
        return "0000000001" if symbol == "TWOC" else None

    async def sic_for(self, cik):
        return "1311"


@pytest.fixture
def us_pair(tmp_path, monkeypatch):
    monkeypatch.setenv("PEM_SEC_USER_AGENT", "Example Monitor ops@example.invalid")
    monkeypatch.setitem(globals(), "EXTRA_US", [listing("TWOC", "US2222221046"),
                                                listing("TWOC-P", "US2222222036", common=False)])
    h = Harness(tmp_path, upname(k900010="전기/전자"))
    h.collector.sec = Sec()
    return h, K("stock", "US", "TWOC-P"), K("stock", "US", "TWOC")


def test_preferred_share_follows_a_common_share_classified_by_sic_in_the_same_refresh(us_pair):
    h, preferred, common = us_pair
    h.hold(preferred)
    h.tick()
    assert h.classify(preferred).industry == h.classify(common).industry == "Oil, Gas & Fuels"


@pytest.mark.parametrize("outage", ["sectors", "sec", "agent"])
def test_own_class_of_a_preferred_share_is_kept_until_the_common_share_is_settled(us_pair, monkeypatch, outage):
    h, preferred, common = us_pair
    row = equity_row(TAX, "Energy", "sec_sic", NOW, D("0.6"), {"sic": "1311"})
    sync_toss(h.conn, {preferred: row}, {}, NOW, TAX.version, source="sec_sic")
    h.hold(preferred)
    if outage == "sectors":
        h.down = {"/api/v1/sectors"}
    elif outage == "sec":
        h.collector.sec.down = True
    else:
        monkeypatch.delenv("PEM_SEC_USER_AGENT")
    h.tick()
    assert h.classify(common) is None and h.classify(preferred).sector == "Energy"
    h.down = set()
    h.collector.sec.down = False
    monkeypatch.setenv("PEM_SEC_USER_AGENT", "Example Monitor ops@example.invalid")
    h.tick(days=1)
    assert h.classify(preferred).industry == h.classify(common).industry == "Oil, Gas & Fuels"
    assert repo.latest_by_source(h.conn, "sec_sic")[("stock", "US", "TWOC-P")]["asset_class"] == repo.REVOKED


def test_failed_industry_list_is_retried_hourly_without_a_sector_crawl(tmp_path):
    h = Harness(tmp_path, None)
    h.hold(LATER)
    h.tick()
    assert h.classify(LATER).sector == "Information Technology"
    h.calls.clear()
    h.collector.adapters = {"k": kiwoom_adapter(upname(k900020="제약"))}
    h.tick(minutes=30)
    assert h.classify(LATER) is not None
    h.tick(minutes=31)
    assert h.classify(LATER) is None and "classification:krx" not in h.alerts()
    assert not any("/sectors" in path or path.endswith("/stocks/all") for path in h.calls)


def test_unlinked_share_drops_the_inherited_class(tmp_path, monkeypatch):
    h = Harness(tmp_path, upname(k900010="전기/전자"))
    h.hold(A, PREFERRED)
    h.tick()
    assert h.classify(PREFERRED).sector == "Information Technology"
    monkeypatch.setitem(globals(), "KOSPI", [row for row in KOSPI if row["symbol"] != "900010"])
    h.tick(days=1)
    assert h.classify(PREFERRED) is None
