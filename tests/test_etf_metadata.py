import asyncio
import json
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from portfolio_monitor.adapters import common as common_module
from portfolio_monitor.adapters.common import AuthError, ParseError, ProviderError
from portfolio_monitor.adapters.kiwoom import KiwoomAdapter
from portfolio_monitor.adapters.toss import TossAdapter
from portfolio_monitor.api import create_app
from portfolio_monitor.auth import hash_password
from portfolio_monitor.classification.etf_names import classify_name
from portfolio_monitor.classification.products import load_products_text, record_products
from portfolio_monitor.classification.resolver import classifier_at, sync_listing_funds
from portfolio_monitor.classification.taxonomy import load_taxonomy
from portfolio_monitor.collector import Collector
from portfolio_monitor.config import AccountConfig, Settings
from portfolio_monitor.exposure.aggregate import aggregate
from portfolio_monitor.exposure.lookthrough import Component, Composition, expand
from portfolio_monitor.market.book import QuoteBook
from portfolio_monitor.market.feeds import Batch, Entry, toss_fund_info
from portfolio_monitor.models import InstrumentKey as K, iso
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate

TAX = load_taxonomy()
M = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
TOSS = AccountConfig(id="55555555-5555-4555-8555-555555555555", provider="toss", type="brokerage", label="T", secret="t",
                     nav_confirmed=True)
KIWOOM = AccountConfig(id="77777777-7777-4777-8777-777777777777", provider="kiwoom", type="general", label="K",
                       secret="k", nav_confirmed=True)
INVERSE, MIXED, STOCK, LATE = (K("stock", "XKRX", s) for s in ("900001", "900002", "900003", "900004"))
FUNDS = {"900001": ("SYN 국채선물5년인버스", "-1"), "900002": ("SYN 낯선테마", "1"),
         "900004": ("SYN 국고채30년액티브", "1")}
PROFILES = {"900001": ("SYN KTB", "보유기간과세")}
WEB = Path(__file__).resolve().parents[1] / "src/portfolio_monitor/web"


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    monkeypatch.delenv("PEM_SEC_USER_AGENT", raising=False)
    common_module._STATES.clear()
    yield
    common_module._STATES.clear()


def facts(name, multiple="1", *evidence):
    found = classify_name(name, D(multiple), *evidence)
    return found and (found.asset_class, "/".join(found.levels) or found.entity)


@pytest.mark.parametrize("name,multiple,expected", [
    ("SYN 국채선물5년인버스", "-1", ("Fixed Income", None)),
    ("SYN 국채30년레버리지(합성)", "2", ("Fixed Income", None)),
    ("SYN 28-12 회사채(AA-이상)액티브", "1", ("Fixed Income", None)),
    ("SYN 미국30년국채커버드콜(합성)", "1", ("Fixed Income", None)),
    ("SYN CD1년금리액티브(합성)", "1", ("Fixed Income", None)),
    ("SYN 초단기채권액티브", "1", ("Fixed Income", None)),
    ("SYN 머니마켓액티브", "1", ("Cash equivalents", "mmf")),
    ("SYN KOFR금리액티브(합성)", "1", ("Cash equivalents", "ultra_short_bond")),
    ("SYN 미국초단기(3개월이하)국채", "1", ("Cash equivalents", "ultra_short_bond")),
    ("SYN 미국국채(13개월이하)", "1", ("Fixed Income", None)),
    ("SYN CD금리&국고채30년액티브", "1", ("Fixed Income", None)),
    ("SYN 머니마켓&미국30년국채", "1", ("Fixed Income", None)),
    ("SYN KOFR금리&국채선물", "1", ("Fixed Income", None)),
    ("SYN 초단기하이일드", "1", ("Fixed Income", None)),
    ("SYN 1년3개월이하국채", "1", ("Fixed Income", None)),
    ("SYN 미국채권액티브(H)", "1", ("Fixed Income", None)),
    ("SYN 초단기국채레버리지", "2", ("Fixed Income", None)),
    ("SYN 골드선물인버스(H)", "-1", ("Commodities", "Gold")),
    ("SYN 골드원유선물(H)", "1", ("Commodities", None)), ("SYN 일본엔선물", "1", ("FX", "JPY/KRW")),
    ("SYN AI반도체핵심장비", "1", ("Equity", "Information Technology/Semiconductors & Equipment")),
    ("SYN 건설장비", "1", None), ("SYN 싱가포르리츠", "1", ("Equity", "Real Estate")),
    ("SYN 3대농산물선물(H)", "1", ("Commodities", "Agriculture")),
    ("SYN 미국달러선물인버스2X", "-2", ("FX", "USD/KRW")),
    ("SYN 200선물인버스2X", "-2", ("Index", "KOSPI 200")),
    ("SYN 코스닥150 레버리지", "2", ("Index", "KOSDAQ 150")),
    ("SYN 200타겟위클리커버드콜", "1", ("Index", "KOSPI 200")),
    ("SYN 미국S&P500(H)", "1", ("Index", "S&P 500")),
    ("SYN 200액티브", "1", ("Equity", None)),
    ("SYN 미국S&P500동일가중", "1", ("Equity", None)),
    ("SYN 반도체인버스", "-1", ("Equity", "Information Technology/Semiconductors & Equipment")),
    ("SYN 조선TOP3플러스레버리지", "2", ("Equity", "Industrials/Capital Goods/Shipbuilding")),
    ("SYN 바이오헬스케어액티브", "1", ("Equity", "Health Care")),
    ("SYN 글로벌금채굴기업", "1", ("Equity", "Materials/Materials/Metals & Mining")),
    ("SYN 반도체&2차전지핵심소재액티브", "1", ("Equity", None)),
    ("SYN 은행&반도체", "1", ("Equity", None)),
    ("SYN 금융&지주고배당", "1", ("Equity", None)),
    ("SYN 비트코인밸류체인", "1", None),
    ("SYN 삼성전자단일종목레버리지", "2", ("Equity", None)),
    ("SYN 200미국채혼합50", "1", ("Multi-Asset", None)),
    ("SYN TDF2050액티브 적격", "1", ("Multi-Asset", None)),
    ("SYN 팔란티어미국채커버드콜", "1", None),
    ("SYN 리츠부동산인프라채권", "1", None),
    ("SYN 200롱코스닥150숏선물", "1", None),
    ("SYN 미국S&P500&GOLD", "1", None),
    ("SYN 금은행", "1", None),
    ("SYN 레버리지", "2", None),
    ("SYN 선물(H)", "1", None),
    ("국채선물10년인버스", "-1", None),
    ("SYN 국채선물5년인버스", "1", None),
    ("SYN 국채선물10년", "-1", None),
    ("SYN 반도체레버리지", "1", None),
    ("SYN 국채선물10년", "2", None),
])
def test_names_are_classified_only_when_every_token_and_the_factor_agree(name, multiple, expected):
    assert facts(name, multiple) == expected


@pytest.mark.parametrize("name,country,years,issuer,matures", [
    ("SYN 국채선물5년", "KR", 5, "government", None), ("SYN 미국30년국채액티브(H)", "US", 30, "government", None),
    ("SYN 28-12 회사채(AA-이상)액티브", None, None, "corporate", (2028, 12)),
    ("SYN 종합채권(AA-이상)액티브", None, None, "aggregate", None),
    ("SYN 단기통안채", "KR", None, "central_bank", None), ("SYN 단기특수은행채액티브", "KR", None, "agency", None),
    ("SYN 종합통안채", "KR", None, "central_bank", None), ("SYN 통안채&회사채", "KR", None, None, None), ("SYN 국공채", None, None, None, None), ("SYN CD1년금리액티브(합성)", "KR", None, None, None),
    ("SYN 미국&일본국채10년", None, 10, "government", None), ("SYN 국채&회사채", None, None, None, None),
    ("SYN 미국채10년선물", "US", 10, "government", None),
])
def test_bond_details_come_only_from_what_the_name_states(name, country, years, issuer, matures):
    found = classify_name(name, D(1))
    assert (found.country, found.years and found.years[0], found.issuer, found.matures) == \
        (country, years, issuer, matures)


def test_provider_index_and_tax_type_fill_only_what_the_name_leaves_open():
    assert facts("SYN 레버리지", "2", "KOSPI200") == ("Index", "KOSPI 200")
    assert facts("SYN 인버스", "-1", "F-KOSPI200") == ("Index", "KOSPI 200")
    assert facts("SYN 레버리지", "2", "Unheard 30") is None
    assert facts("SYN 은행", "1", "KOSPI200") == ("Equity", "Financials/Banks")
    assert facts("SYN 동학개미") is None and facts("SYN 동학개미", "1", None, True) == ("Equity", None)
    assert classify_name("SYN 동학개미", D(1), None, True).country == "KR"
    assert facts("SYN 국고채10년", "1", None, True) is None
    assert facts("SYN 미국반도체", "1", None, True) is None
    assert facts("SYN 낯선이름인버스", "-1", None, True) is None
    assert classify_name("SYN 일본반도체소부장", D(1)).country == "JP"
    assert facts("SYN " + "가" * 200, "1", None, True) is None


@pytest.mark.parametrize("name, multiple, expected", [
    ("SYN 인버스 2X 코스닥 150 선물 ETN", "-2", ("Index", "KOSDAQ 150")),
    ("SYN -2X 미국채울트라30년 선물 ETN", "-2", ("Fixed Income", None)),
    ("SYN 3X레버리지국채30년 ETN", "3", ("Fixed Income", None)),
    ("SYN 1.5X 천연가스 선물 ETN(H) B", "1.5", ("Commodities", "Natural Gas")),
    ("SYN 레버리지 S&P500 선물 ETN", "2", ("Index", "S&P 500")),
    ("SYN 레버리지 미국달러 선물 ETN", "2", ("FX", "USD/KRW")),
    ("SYN CD금리투자 ETN", "1", ("Fixed Income", None)),
    ("SYN -2X 반도체 ETN", "2", None),
    ("SYN 인버스 2X 반도체 ETN", "-1", None),
    ("SYN S&P500 VIX S/T 선물 ETN", "1", None)])
def test_etn_names_follow_the_fund_rules(name, multiple, expected):
    found = classify_name(name, D(multiple))
    assert (found and (found.asset_class, found.entity)) == expected


def test_name_matching_is_linear_on_overlapping_tokens():
    started = time.monotonic()
    for part in ("채권", "금은", "국채", "그룹", "가", "A", "밸류체인", "9", "혼", "삼성전자"):
        for end in ("", "x", "단일종목", "그룹"):
            classify_name(f"SYN {part * 5000}{end}", D(1))
            classify_name("SYN " + (part * 110)[:110] + end, D(1))
    assert time.monotonic() - started < 2


def ok(result):
    return httpx.Response(200, json={"result": result})


class TossFake:
    def __init__(self):
        self.held, self.fail, self.calls = [("900001", "100")], set(), []

    def __call__(self, request):
        path = request.url.path
        self.calls.append(path)
        if path in self.fail:
            return httpx.Response(503)
        if path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "t", "token_type": "Bearer", "expires_in": 86400})
        if path == "/api/v1/accounts":
            return ok([{"accountNo": "1", "accountSeq": 7, "accountType": "BROKERAGE"}])
        if path == "/api/v1/holdings":
            return ok({"marketValue": {"amount": {"krw": str(sum(int(q) * 10000 for _, q in self.held)), "usd": "0"}},
                       "items": [{"symbol": s, "marketCountry": "KR", "currency": "KRW", "quantity": q,
                                  "lastPrice": "10000", "marketValue": {"amount": str(int(q) * 10000)}}
                                 for s, q in self.held]})
        if path == "/api/v1/buying-power":
            currency = request.url.params["currency"]
            return ok({"currency": currency, "cashBuyingPower": "500000" if currency == "KRW" else "0"})
        if path == "/api/v1/stocks/all":
            if request.url.params["market"] != "KOSPI":
                venue = "US" if request.url.params["market"] in ("NYSE", "NASDAQ", "AMEX") else "KR"
                return ok([{"symbol": "ZZZ" if venue == "US" else "999999", "securityType": "STOCK"}])
            return ok([{"symbol": s, "securityType": "ETF"} for s in FUNDS]
                      + [{"symbol": "900003", "securityType": "STOCK"}])
        if path == "/api/v1/stocks":
            return ok([{"symbol": s, "name": FUNDS[s][0], "market": "KOSPI", "securityType": "ETF",
                        "leverageFactor": FUNDS[s][1]} for s in request.url.params["symbols"].split(",")])
        if path == "/api/v1/sectors":
            return ok({"sectors": [{"sectorId": "1", "name": "반도체", "parentSectorId": None},
                                   {"sectorId": "2", "name": "반도체파운드리", "parentSectorId": "1"}]})
        if path in ("/api/v1/sectors/1/stocks", "/api/v1/sectors/2/stocks"):
            return ok({"stocks": [{"symbol": "900003" if request.url.params["marketCountry"] == "KR" else "ZZZ"}]})
        return httpx.Response(404)


INDUSTRIES = [{"code": "900003", "marketName": "거래소", "upName": "전기/전자"}]


def kiwoom_fake(request):
    base = {"return_code": 0, "return_msg": ""}
    if request.url.path == "/oauth2/token":
        return httpx.Response(200, json=dict(base, token="k", expires_dt="20261202180000"))
    if request.headers["api-id"] == "ka40002":
        profile = PROFILES.get(json.loads(request.content)["stk_cd"], ("", "보유기간과세"))
        return httpx.Response(503) if profile is None else httpx.Response(
            200, json=dict(base, etfobjt_idex_nm=profile[0], etftxon_type=profile[1]))
    return httpx.Response(200, json=dict(base, **{
        "ka10099": {"list": INDUSTRIES},
        "kt00018": {"tot_evlt_amt": "500000", "prsm_dpst_aset_amt": "1000000", "tot_loan_amt": "0",
                    "tot_crd_loan_amt": "0", "tot_crd_ls_amt": "0", "acnt_evlt_remn_indv_tot": [
                        {"stk_cd": "A900001", "rmnd_qty": "50", "cur_prc": "-10000", "evlt_amt": "500000"}]},
        "kt00001": {"entr": "500000", "d2_entra": "500000", "ch_uncla_tot": "0", "crd_int_npay": "0",
                    "etc_loan_tot": "0", "stk_entr_prst": []}}[request.headers["api-id"]]))


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "m.db"
    conn = connect(db)
    migrate(conn)
    clock = lambda: clock.now  # noqa: E731
    clock.now = M + timedelta(seconds=5)
    fake = TossFake()
    toss = TossAdapter(TOSS.id, {"client_id": "i", "client_secret": "s"}, transport=httpx.MockTransport(fake),
                       clock=clock, nav_confirmed=True)
    kiwoom = KiwoomAdapter(KIWOOM.id, {"app_key": "a", "secret_key": "s", "include_us": False},
                           transport=httpx.MockTransport(kiwoom_fake), clock=clock, nav_confirmed=True)
    for adapter in (toss, kiwoom):
        for spacing in adapter.state.spacing.values():
            spacing.min_interval = 0
    for account in (TOSS, KIWOOM):
        repo.register_account(conn, account, M)
    settings = Settings(data_dir=tmp_path, secrets_file=tmp_path / "s.toml", accounts=(TOSS, KIWOOM))
    book = QuoteBook()
    book.record(conn, Batch("fx", "toss", M, {"USD": Entry(D(1400), "KRW", M)}), M)
    collector = Collector(settings, conn, {TOSS.id: toss, KIWOOM.id: kiwoom}, toss, None, book, clock=clock)
    return db, conn, collector, clock, fake


def collect(collector, minute=M):
    for account in (TOSS, KIWOOM):
        assert asyncio.run(collector.collect_account(account, minute)).status == "ok"


def listing_row(conn, key, now):
    return repo.classifications_at(conn, now, now).get((key.kind, key.venue, key.symbol))


def test_inverse_bond_futures_etf_from_broker_responses_to_api_and_labels(env):
    db, conn, collector, clock, _ = env
    collect(collector)
    asyncio.run(collector.refresh_sectors())
    evidence = json.loads(listing_row(conn, INVERSE, clock())["evidence"])
    assert evidence == {"listing": "ETF", "name": "SYN 국채선물5년인버스", "multiple": "-1", "basis": "provider",
                        "country": "KR", "maturity": "intermediate", "issuer": "government",
                        "tracked_index": "SYN KTB", "index": "SYN KTB"}
    clock.now = M + timedelta(seconds=50)
    assert collector.snapshot(M, "timely", clock.now)
    stored = repo.unpack(conn.execute("SELECT inputs FROM portfolio_snapshots").fetchone()[0])
    assert [kind for kind, _ in stored].count("classification") == 1
    conn.close()

    client = TestClient(create_app(db, hash_password("integration pass"), "i" * 48), base_url="https://testserver",
                        client=("127.0.0.1", 50000))
    assert client.post("/v1/login", json={"password": "integration pass"}).status_code == 200
    latest = client.get("/v1/portfolio/latest").json()
    totals = latest["totals"]
    assert (D(totals["nav_krw"]), D(totals["cash"])) == (D(2_500_000), D(1_000_000))
    assert (D(totals["long"]), D(totals["short"]), D(totals["net"]), D(totals["gross"])) == \
        (0, D(1_500_000), D(-1_500_000), D(1_500_000))
    assert D(str(latest["coverage"]["ratio"])) == 1
    coverage = latest["coverage"]
    assert [D(coverage[k]) for k in ("product_level_abs", "look_through_abs", "direct_abs")] == [1_500_000, 0, 0]
    assert client.get("/v1/exposures", params={"level": "category"}).json()["buckets"][0]["label"] == "intermediate"
    for level in ("asset_class",):
        buckets = client.get("/v1/exposures", params={"level": level}).json()["buckets"]
        assert [(b["label"], D(b["short"]), D(b["long"]), b["quality"]) for b in buckets] == \
            [("Fixed Income", D(1_500_000), 0, "approximated")]
    if shutil.which("node"):
        script = (WEB / "labels.js").read_text() + 'console.log(ko("Fixed Income"), ko("Unknown data"), ko("Other"));'
        shown = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True, timeout=5).stdout
        assert shown.split() == ["채권", "데이터", "부족", "기타"]


def open_alerts(conn):
    return {r[0] for r in conn.execute("SELECT alert_key FROM alerts WHERE resolved_at IS NULL")}


class IndexFake:
    def __init__(self):
        self.names, self.error, self.calls = {"900001": ("SYN 국채선물5년인버스", "SYN Official 5년 지수(TR)")}, None, 0

    async def index_names(self, now):
        self.calls += 1
        if self.error:
            raise self.error
        return self.names


def test_official_index_names_reach_the_index_view_and_failures_are_retried(env):
    db, conn, collector, clock, _ = env
    fake = collector.etf_index = IndexFake()
    collect(collector)
    fake.error = AuthError("data_go_kr_30")
    asyncio.run(collector.refresh_sectors())
    assert json.loads(listing_row(conn, INVERSE, clock())["evidence"])["index"] == "SYN KTB"
    assert "classification:etf_index" in open_alerts(conn)
    assert collector.index_names_failed_at == clock()
    fake.error = None
    clock.now += timedelta(seconds=20)
    asyncio.run(collector.refresh_sectors(reuse=True))
    evidence = json.loads(listing_row(conn, INVERSE, clock())["evidence"])
    assert (evidence["index"], evidence["official_index"]) == ("SYN Official 5년", "SYN Official 5년 지수(TR)")
    assert collector.index_names_failed_at is None
    assert "classification:etf_index" not in open_alerts(conn)
    asyncio.run(collector.refresh_sectors(reuse=True))
    assert fake.calls == 2
    clock.now = M + timedelta(seconds=50)
    assert collector.snapshot(M, "timely", clock.now)
    conn.close()
    client = TestClient(create_app(db, hash_password("integration pass"), "i" * 48), base_url="https://testserver",
                        client=("127.0.0.1", 50000))
    assert client.post("/v1/login", json={"password": "integration pass"}).status_code == 200
    buckets = client.get("/v1/exposures", params={"level": "index"}).json()["buckets"]
    assert [(b["label"], D(b["short"]), D(b["long"])) for b in buckets] == [("SYN Official 5년", D(1_500_000), 0)]


def test_unrecognised_etf_stays_unknown_data_and_stock_keeps_its_sector(env):
    _, conn, collector, clock, fake = env
    fake.held = [("900002", "10"), ("900003", "10")]
    collect(collector)
    asyncio.run(collector.refresh_sectors())
    classify = classifier_at(conn, clock(), clock())
    leaf = expand("a", MIXED, D(100), "exact", classify, lambda k: None).leaves[0]
    assert (leaf.classification.asset_class, leaf.reason, leaf.exposure) == ("Unknown data", "holdings_missing", 100)
    assert classify(STOCK).sector == "Information Technology" and classify(STOCK).multiple is None


def fund(name, multiple, key=INVERSE, conn=None, now=M):
    sync_listing_funds(conn, TAX, {key}, {key: True}, now, {key: (name, D(multiple))})
    return classifier_at(conn, now, now)


@pytest.fixture
def conn(tmp_path):
    conn = connect(tmp_path / "c.db")
    migrate(conn)
    yield conn
    conn.close()


def test_unidentified_inverse_fund_keeps_its_sign_in_unknown_data(conn):
    classify = fund("SYN 낯선테마인버스", "-1", conn=conn)
    leaf = expand("a", INVERSE, D(100), "exact", classify, lambda k: None).leaves[0]
    assert (leaf.classification.asset_class, leaf.reason, leaf.exposure) == ("Unknown data", "holdings_missing", -100)


def test_multiple_is_applied_once_and_never_on_top_of_holdings_or_a_product(conn):
    classify = fund("SYN 200선물인버스2X", "-2", conn=conn)
    leaf = expand("a", INVERSE, D(100), "exact", classify, lambda k: None).leaves[0]
    assert (leaf.exposure, leaf.classification.asset_class, leaf.classification.index, leaf.entity) == \
        (-200, "Index", "KOSPI 200", "stock:XKRX:900001")
    future = K("index", "TEST", "F")
    held = Composition("issuer_full", (Component(future, "derivative", D(-2), D(1), mtm_weight=D(0)),
                                       Component(K("cash", "TEST", "KRW"), "cash", D(1), D(1))), fund_return=D(1))
    out = expand("a", INVERSE, D(100), "exact", lambda k: classify(k) if k == INVERSE else classify(INVERSE).__class__(
        "Index", entity="KOSPI 200"), lambda k: held if k == INVERSE else None)
    assert sorted(leaf.exposure for leaf in out.leaves) == [-200, 100]
    products = load_products_text(TAX, '[[product]]\nkind = "etf"\nvenue = "XKRX"\nsymbol = "900001"\ntype = "bond"\n'
                                       'multiple = "-1"\nmaturity_years = "10"\ndocument = "https://example.com/d"\n'
                                       'statement = "s"\ndocument_date = "2026-01-01"\n')
    leaf = expand("a", INVERSE, D(100), "exact", classify, lambda k: None,
                  products=lambda k: products[K("etf", k.venue, k.symbol)]).leaves[0]
    assert (leaf.exposure, leaf.classification.maturity) == (-100, "intermediate")


def test_us_listed_funds_use_the_factor_but_not_korean_name_rules(conn):
    key = K("stock", "US", "ZZZ")
    classify = fund("SYN 국채선물5년인버스", "-1", key, conn)
    leaf = expand("a", key, D(100), "exact", classify, lambda k: None).leaves[0]
    assert (leaf.classification.asset_class, leaf.exposure) == ("Unknown data", -100)


def test_metadata_outage_keeps_evidence_and_snapshots_replay_as_known(conn):
    fund("SYN 국채선물5년인버스", "-1", conn=conn)
    later = M + timedelta(days=1)
    sync_listing_funds(conn, TAX, {INVERSE, MIXED}, {INVERSE: True, MIXED: True}, later, {})
    assert classifier_at(conn, later, later)(INVERSE).multiple == -1
    assert classifier_at(conn, later, later)(MIXED).multiple is None
    rows = conn.execute("SELECT COUNT(*) FROM classifications").fetchone()[0]
    fund("SYN 국채선물5년인버스", "-1.0", conn=conn, now=later)
    assert conn.execute("SELECT COUNT(*) FROM classifications").fetchone()[0] == rows
    fund("SYN 낯선테마인버스", "-1", conn=conn, now=later)
    current, before = classifier_at(conn, later, later)(INVERSE), classifier_at(conn, M, M)(INVERSE)
    assert (current.asset_class, current.multiple) == ("Unknown data", -1)
    assert (before.asset_class, before.multiple) == ("Fixed Income", -1)


def test_new_holding_triggers_a_refresh_without_waiting_for_the_daily_one(env):
    _, conn, collector, clock, fake = env

    async def market():
        await collector.refresh_market()
        if collector.sectors_task is not None:
            await collector.sectors_task

    def listings():
        return fake.calls.count("/api/v1/stocks/all")

    collect(collector)
    asyncio.run(market())
    first = listings()
    assert first > 0 and listing_row(conn, LATE, clock()) is None
    fake.held.append(("900004", "10"))
    clock.now = M + timedelta(minutes=1)
    collect(collector, M + timedelta(minutes=1))
    asyncio.run(market())
    assert listings() == first
    assert listing_row(conn, LATE, clock())["asset_class"] == "Fixed Income"
    lookups = fake.calls.count("/api/v1/stocks")
    clock.now = M + timedelta(minutes=30)
    asyncio.run(market())
    assert (listings(), fake.calls.count("/api/v1/stocks")) == (first, lookups)


@pytest.mark.parametrize("path", ["/api/v1/stocks/all", "/api/v1/stocks", "/api/v1/sectors"])
def test_failed_refresh_is_retried_within_the_hour_window(env, path):
    _, conn, collector, clock, fake = env
    collect(collector)
    fake.fail = {path}
    asyncio.run(collector.refresh_sectors())
    assert collector.unclassified_since_refresh(clock())
    fake.fail = set()
    asyncio.run(collector.refresh_sectors())
    assert not collector.unclassified_since_refresh(clock())
    assert listing_row(conn, INVERSE, clock())["asset_class"] == "Fixed Income"
    assert conn.execute("SELECT COUNT(*) FROM alerts WHERE resolved_at IS NULL").fetchone()[0] == 0


def test_fund_without_usable_metadata_keeps_evidence_and_is_retried(env, monkeypatch):
    _, conn, collector, clock, fake = env
    collect(collector)
    asyncio.run(collector.refresh_sectors())
    monkeypatch.setitem(FUNDS, "900001", ("SYN 국채선물5년인버스", None))
    asyncio.run(collector.refresh_sectors())
    assert classifier_at(conn, clock(), clock())(INVERSE).multiple == -1
    monkeypatch.setitem(FUNDS, "900004", ("SYN 국고채30년인버스", None))
    fake.held.append(("900004", "10"))
    clock.now += timedelta(seconds=1)
    collect(collector)
    asyncio.run(collector.refresh_new_funds())
    out = expand("a", LATE, D(100), "exact", classifier_at(conn, clock(), clock()), lambda k: None)
    assert out.leaves == [] and out.unvalued == ["stock:XKRX:900004"]
    monkeypatch.setitem(FUNDS, "900004", ("SYN 국고채30년인버스", "-1"))
    asyncio.run(collector.refresh_new_funds())
    assert classifier_at(conn, clock(), clock())(LATE).multiple is None
    clock.now += timedelta(minutes=5)
    asyncio.run(collector.refresh_new_funds())
    found = classifier_at(conn, clock(), clock())(LATE)
    assert (found.multiple, found.asset_class, found.maturity) == (-1, "Fixed Income", "long")


def test_provider_profile_is_kept_through_an_outage(env, monkeypatch):
    _, conn, collector, clock, fake = env
    monkeypatch.setitem(FUNDS, "900001", ("SYN 인버스", "-1"))
    monkeypatch.setitem(PROFILES, "900001", ("F-KOSPI200", "보유기간과세"))
    collect(collector)
    asyncio.run(collector.refresh_new_funds())
    assert classifier_at(conn, clock(), clock())(INVERSE).index == "KOSPI 200"
    monkeypatch.setitem(PROFILES, "900001", ("", ""))
    asyncio.run(collector.refresh_sectors())
    assert classifier_at(conn, clock(), clock())(INVERSE).index == "KOSPI 200"
    monkeypatch.setitem(PROFILES, "900001", None)
    clock.now += timedelta(days=1)
    asyncio.run(collector.refresh_sectors())
    assert classifier_at(conn, clock(), clock())(INVERSE).index == "KOSPI 200"
    assert [r[0] for r in conn.execute("SELECT alert_key FROM alerts WHERE resolved_at IS NULL")] == ["funds:kiwoom"]


def test_failed_profile_is_retried_per_symbol_and_does_not_block_others(env, monkeypatch):
    _, conn, collector, clock, fake = env
    fake.held = [("900001", "1"), ("900002", "1")]
    monkeypatch.setitem(FUNDS, "900001", ("SYN 인버스", "-1"))
    monkeypatch.setitem(PROFILES, "900001", None)
    monkeypatch.setitem(PROFILES, "900002", ("", "비과세"))
    collect(collector)
    asyncio.run(collector.refresh_new_funds())
    classify = classifier_at(conn, clock(), clock())
    assert (classify(INVERSE).asset_class, classify(INVERSE).multiple) == ("Unknown data", -1)
    assert (classify(MIXED).asset_class, classify(MIXED).country) == ("Equity", "KR")
    monkeypatch.setitem(PROFILES, "900001", ("F-KOSPI200", "보유기간과세"))
    clock.now += timedelta(minutes=5)
    asyncio.run(collector.refresh_new_funds())
    assert classifier_at(conn, clock(), clock())(INVERSE).index == "KOSPI 200"
    assert conn.execute("SELECT COUNT(*) FROM alerts WHERE resolved_at IS NULL").fetchone()[0] == 0


def test_profile_warning_closes_when_the_fund_is_sold(env, monkeypatch):
    _, conn, collector, clock, fake = env
    fake.held = [("900001", "1"), ("900002", "1")]
    monkeypatch.setitem(FUNDS, "900001", ("SYN 인버스", "-1"))
    monkeypatch.setitem(PROFILES, "900002", None)
    collect(collector)
    asyncio.run(collector.refresh_new_funds())
    opened = "SELECT alert_key FROM alerts WHERE resolved_at IS NULL"
    assert [r[0] for r in conn.execute(opened)] == ["funds:kiwoom"]
    fake.held = [("900001", "1")]
    clock.now += timedelta(minutes=1)
    collect(collector, M + timedelta(minutes=1))
    asyncio.run(collector.refresh_new_funds())
    assert conn.execute(opened).fetchall() == []
    asyncio.run(collector.refresh_sectors())
    assert conn.execute(opened).fetchall() == []


def test_renamed_fund_without_a_factor_does_not_keep_the_old_direction(conn):
    fund("SYN 200", "1", conn=conn)
    later = M + timedelta(days=1)
    for name, multiple in (("SYN 200", 1), ("SYN 200인버스", None)):
        sync_listing_funds(conn, TAX, {INVERSE}, {INVERSE: True}, later, {INVERSE: (name, None)})
        assert classifier_at(conn, later, later)(INVERSE).multiple == multiple


def test_money_market_etf_is_cash_equivalent_outside_risk(conn):
    classify = fund("SYN 머니마켓액티브", "1", conn=conn)
    totals = aggregate(expand("a", INVERSE, D(100), "exact", classify, lambda k: None).leaves, D(100), True)["totals"]
    assert (totals["gross"], totals["cash_equivalents"]) == (0, 100)


def info_adapter(rows, status=200):
    def handler(request):
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 86400})
        return httpx.Response(status, json={"result": rows})
    return TossAdapter("a", {"client_id": "i", "client_secret": "s"}, transport=httpx.MockTransport(handler))


def test_fund_info_accepts_only_matching_etf_rows():
    row = {"symbol": "900001", "name": " SYN 200 ", "market": "KOSPI", "securityType": "ETF", "leverageFactor": "-1.0"}
    rows = [row, {**row, "symbol": "900002", "market": "NYSE"}, {**row, "symbol": "900003", "securityType": "STOCK"},
            {**row, "symbol": "900004", "leverageFactor": "50"}, {**row, "symbol": "900005"},
            {**row, "symbol": "900004", "leverageFactor": "N/A"}, {**row, "symbol": "900004", "leverageFactor": None}]
    info = asyncio.run(toss_fund_info(info_adapter(rows), [INVERSE, MIXED, STOCK, LATE]))
    assert info == {INVERSE: ("SYN 200", D("-1.0")), LATE: ("SYN 200", None)}
    with pytest.raises(ParseError):
        asyncio.run(toss_fund_info(info_adapter({"stocks": []}), [INVERSE]))
    with pytest.raises(ProviderError):
        asyncio.run(toss_fund_info(info_adapter([], 503), [INVERSE]))


def test_product_profile_recorded_for_the_etf_takes_precedence_in_the_snapshot(env):
    _, conn, collector, clock, _ = env
    collect(collector)
    asyncio.run(collector.refresh_sectors())
    record_products(conn, load_products_text(TAX, '[[product]]\nkind = "stock"\nvenue = "XKRX"\nsymbol = "900001"\n'
                                                  'type = "bond"\nmultiple = "-1"\nmaturity_years = "10"\n'
                                                  'document = "https://example.com/d"\nstatement = "s"\n'
                                                  'document_date = "2026-01-01"\n'), clock())
    clock.now = M + timedelta(seconds=50)
    assert collector.snapshot(M, "timely", clock.now)
    row = conn.execute("SELECT short, long, gross FROM portfolio_snapshots WHERE minute = ?", (iso(M),)).fetchone()
    assert (D(row["short"]), D(row["long"]), D(row["gross"])) == (D(1_500_000), 0, D(1_500_000))


def test_rebought_fund_with_a_failed_profile_is_retried_at_once(env, monkeypatch):
    _, conn, collector, clock, fake = env
    fake.held = [("900001", "1"), ("900002", "1")]
    monkeypatch.setitem(FUNDS, "900001", ("SYN 인버스", "-1"))
    monkeypatch.setitem(PROFILES, "900002", None)
    collect(collector)
    asyncio.run(collector.refresh_new_funds())
    for minute, held in ((1, [("900001", "1")]), (2, [("900001", "1"), ("900002", "1")])):
        fake.held = held
        clock.now += timedelta(minutes=1)
        collect(collector, M + timedelta(minutes=minute))
        if minute == 2:
            monkeypatch.setitem(PROFILES, "900002", ("", "비과세"))
        asyncio.run(collector.refresh_new_funds())
    assert classifier_at(conn, clock(), clock())(MIXED).country == "KR"
    assert conn.execute("SELECT COUNT(*) FROM alerts WHERE resolved_at IS NULL").fetchone()[0] == 0
