import json
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from portfolio_monitor.classification import resolver
from portfolio_monitor.classification.etf_indexes import FundEvidence, index_family, load_evidence, reviewed_funds
from portfolio_monitor.classification.etf_names import INDEXES, classify_name, named_facts, registered_type
from portfolio_monitor.classification.resolver import classifier_at, sync_listing_funds
from portfolio_monitor.classification.taxonomy import TaxonomyError, load_taxonomy
from portfolio_monitor.exposure.aggregate import DIMENSIONS, aggregate, index_groups
from portfolio_monitor.exposure.lookthrough import expand
from portfolio_monitor.models import InstrumentKey as K
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate

M = datetime(2026, 12, 1, tzinfo=timezone.utc)
SEMI, HEALTH, BOND, ACTIVE, BANK = (K("stock", "XKRX", s) for s in ("390390", "453640", "900012", "900013", "900014"))
HEAD = '[[fund]]\nsymbol = "900011"\nname = "SYN A"\nindex = "X Index"\n'
TYPED = ('[[fund]]\nsymbol = "900011"\nname = "SYN A"\nasset_class = "Equity"\ncountry = "KR"\n'
         'filing = "20260101000001"\ndate = "2026-12-01"\n')
TAIL = 'document = "https://example.com/a.pdf"\ndate = "2026-12-01"\n'


@pytest.mark.parametrize("name, core, family", [
    ("KOSPI200", "200", "KOSPI 200"), ("F-KOSPI200", "인버스", "KOSPI 200"), ("종합(KOSPI)", "코스피", "KOSPI"),
    ("CNX NIFTY INDEX(PR)", "인도Nifty50", "Nifty 50"), ("S&P 500 Futures Total Return Index", "미국S&P500선물(H)", "S&P 500"),
    ("S&P Health Care Select Sector Index (KRW)", "x", "Health Care Select Sector"),
    ("S&P Select Sector Energy Index", "x", "Energy Select Sector"),
    ("Health Care Select Sector Index", "x", "Health Care Select Sector"),
    ("MVIS US Listed Semiconductor 25 Index (KRW)", "x", "MVIS US Listed Semiconductor 25"),
    ("MVIS US Listed Semiconductor 25 Index", "x", "MVIS US Listed Semiconductor 25"),
    ("NYSE Semiconductor Index(Price Return)", "x", "NYSE Semiconductor"),
    ("10년국채선물지수(F-LKTB)", "국채선물10년", "10-Year KTB Futures"),
    ("국채선물지수(F-KTB)", "국채선물3년", "3-Year KTB Futures"),
    ("국채 10년 선물지수(F-LKTB Index)", "국채선물10년", "10-Year KTB Futures"),
    ("KIS 국고채 10년(총수익)", "국고채10년", "KIS 국고채 10년"), ("금융", "200 금융", "KOSPI 200 금융"),
    ("금융", "금융테마", "금융"), ("K200 중소형주", "200 중소형", "KOSPI 200 중소형주"), ("KRX반도체", "반도체", "KRX 반도체"),
    ("코스피 200 정보기술", "200 IT", "KOSPI 200 정보기술"), ("코스피200 금융", "200금융", "KOSPI 200 금융"),
    ("코스피배당성장50", "배당성장", "KOSPI 배당성장50"), ("코스피 고배당 50 지수", "코스피고배당", "KOSPI 고배당 50"),
    ("S&P 500 TR", "x", "S&P 500"), ("KRX300 TR", "x", "KRX 300"), ("NASDAQ-100 Index", "x", "NASDAQ 100"),
    ("건설", "코스피200 건설", "KOSPI 200 건설"),
    ("S&P GSCI Gold Index(TR)", "골드선물(H)", "S&P GSCI Gold"), ("S&P 500 Dividend Aristocrats Index", "x",
                                                                  "S&P 500 Dividend Aristocrats"),
])
def test_index_names_map_to_one_family(name, core, family):
    assert index_family(name, core, tuple(INDEXES)) == family


@pytest.mark.parametrize("name, core, family", [
    ("코스닥 150", "코스닥150", "KOSDAQ 150"), ("F-코스닥150 지수", "코스닥150선물인버스", "KOSDAQ 150"),
    ("코스닥 150 헬스케어", "코스닥150바이오테크", "KOSDAQ 150 헬스케어"), ("코스피 TR", "코스피TR", "KOSPI"),
    ("코스피 200 선물지수", "200선물인버스2X", "KOSPI 200"), ("국채선물지수", "국채선물3년", "3-Year KTB Futures"),
    ("S&P GSCI GOLD Index Excess Return", "x", "S&P GSCI Gold"), ("S&P GSCI Crude Oil Index ER", "x", "S&P GSCI Crude Oil"),
    ("S&P500 Yen Hedged Index(PR)", "x", "S&P 500 Yen Hedged"), ("Hang Seng China H", "x", "Hang Seng China Enterprises"),
    ("DowJones U.S. Dividend 100 7% Premium Covered Call Index", "x",
     "Dow Jones U.S. Dividend 100 7% Premium Covered Call"),
    ("Dow Jones U.S Select Dividend Index(시장가격지수)", "x", "Dow Jones U.S. Select Dividend"),
    ("KRX-Akros 고배당주 20 지수", "x", "KRX-Akros 고배당주 20"), ("PHLX Semiconductor Sector Index", "x",
                                                           "Philadelphia Semiconductor"),
    ("X 지수 (Price Return, CNH)", "x", "X"),
])
def test_official_spellings_map_to_the_same_family(name, core, family):
    assert index_family(name, core, tuple(INDEXES)) == family


@pytest.mark.parametrize("name, tracked, country", [
    ("SYN 한중반도체(합성)", "KRX CSI 한·중 반도체지수", None), ("SYN 삼성전자SK하이닉스미국채혼합50", "KRX 삼성전자 SK하이닉스 미국채 혼합지수", None),
    ("SYN 수수께끼TOP10", "KRX 수수께끼 TOP10", "KR"), ("SYN 수수께끼", "KRX US Tech", None),
])
def test_a_domestic_index_name_with_foreign_assets_states_no_country(name, tracked, country):
    facts = registered_type(name, D(1), tracked, "Equity", None)
    assert facts.index is not None and facts.country == country


def test_a_term_with_a_plus_is_open_ended():
    assert classify_name("SYN 미국30년국채(합성)", D(1), "X 미국 국채 20년+ 지수").index == "X 미국 국채 20년+"
    assert classify_name("SYN 미국30년국채(합성)", D(1), "X 미국 국채 20년 지수").index is None
    assert classify_name("SYN 국고채10년", D(1), "X 국고채 30년+").index is None


def test_official_index_precedes_reviewed_and_broker_names_and_survives_an_outage(conn):
    info = {SEMI: ("KODEX 미국반도체", D(1)), BANK: ("SYN 은행", D(1)), ACTIVE: ("SYN 바이오액티브", D(1))}
    listed = dict.fromkeys(info, True)
    official = {"390390": ("KODEX 미국반도체", "MVIS Example 25 Index"), "900014": ("SYN 은행", "KRX 은행"),
                "900013": ("SYN 바이오액티브", "KRX 헬스케어")}

    def at(day, names, info=info):
        now = M.replace(day=day)
        sync_listing_funds(conn, load_taxonomy(), set(info), listed, now, info, {BANK: ("KRX금융", None)}, names)
        return classifier_at(conn, now, now)
    first = at(1, official)
    assert [first(k).index for k in (SEMI, BANK, ACTIVE)] == ["MVIS Example 25", "KRX 은행", None]
    evidence = repo.latest_by_source(conn, "toss_listing")[("stock", "XKRX", "390390")]["evidence"]
    assert json.loads(evidence)["official_index"] == "MVIS Example 25 Index" and "reviewed_index" not in evidence
    assert at(2, {})(SEMI).index == "MVIS Example 25" and at(2, {})(BANK).index == "KRX 은행"
    assert at(3, {}, {BANK: ("SYN 은행TOP10", D(1))})(BANK).index is None
    assert at(4, official | {"900014": ("SYN 은행", "KRX 새은행")})(BANK).index == "KRX 새은행"
    assert at(5, official, {BANK: ("SYN 은행TOP10", D(1))})(BANK).index is None
    assert at(6, {"900014": ("SYN 은행 TOP10", "KRX 은행")}, {BANK: ("SYN 은행TOP10", D(1))})(BANK).index == "KRX 은행"


def test_a_contradicting_official_name_falls_back_to_the_next_source(conn):
    info = {BOND: ("SYN 국채선물10년인버스", D(-1)), SEMI: ("KODEX 미국반도체", D(1))}
    official = {"900012": ("SYN 국채선물10년인버스", "KRX 은행"), "390390": ("KODEX 미국반도체", "KRX 은행")}
    sync_listing_funds(conn, load_taxonomy(), set(info), dict.fromkeys(info, True), M, info,
                       {BOND: ("10년국채선물지수", None)}, official)
    found = classifier_at(conn, M, M)
    assert (found(BOND).index, found(SEMI).index) == ("10-Year KTB Futures", "MVIS US Listed Semiconductor 25")
    evidence = json.loads(repo.latest_by_source(conn, "toss_listing")[("stock", "XKRX", "390390")]["evidence"])
    assert evidence["official_index"] == "KRX 은행" and evidence["reviewed_index"].startswith("MVIS")


def test_similar_indexes_stay_apart():
    names = ("MVIS US Listed Semiconductor 25 Index", "NYSE Semiconductor Index", "PHLX US AI Semiconductor Index",
             "KRX반도체", "S&P 500", "S&P 500 Dividend Aristocrats Index", "KRX 삼성전자 지수", "KRX 삼성전자 선물 지수",
             "S&P GSCI Gold Index", "S&P GSCI Cash Copper Index", "S&P GSCI North American Copper Index(TR)")
    assert len({index_family(n, "x", tuple(INDEXES)) for n in names}) == len(names)


@pytest.mark.parametrize("name, multiple, tracked, asset, sector, index", [
    ("SYN 반도체", 1, "KRX반도체", "Equity", "Information Technology", "KRX 반도체"),
    ("SYN 반도체레버리지", 2, "KRX반도체", "Equity", "Information Technology", "KRX 반도체"),
    ("SYN 2차전지TOP10", 1, "KRX 2차전지 TOP 10", "Equity", None, "KRX 2차전지 TOP 10"),
    ("SYN 국고채10년", 1, "KIS 국고채 10년(총수익)", "Fixed Income", None, "KIS 국고채 10년"),
    ("SYN 국채선물10년인버스", -1, "10년국채선물지수", "Fixed Income", None, "10-Year KTB Futures"),
    ("SYN 골드선물(H)", 1, "S&P GSCI Gold Index(TR)", "Commodities", None, "S&P GSCI Gold"),
    ("SYN 유로스탁스레버리지(합성 H)", 2, "EURO STOXX50", "Index", None, "EURO STOXX 50"),
    ("SYN 바이오액티브", 1, "KRX바이오", "Equity", "Health Care", None),
    ("SYN 은행", 1, "KRX금융", "Equity", "Financials", None),
    ("SYN 헬스케어", 1, "KRX바이오", "Equity", "Health Care", None),
    ("SYN 중국본토대형주CSI100", 1, "CSI 300", "Index", None, "CSI 100"),
    ("SYN 차이나우량주30", 1, "Hang Seng Mainland 25", "Equity", None, None),
    ("SYN 반도체", 1, None, "Equity", "Information Technology", None),
    ("SYN 국고채10년", 1, "KIS 국고채 3년(총수익)", "Fixed Income", None, None),
    ("SYN 국채선물3년", 1, "10년국채선물지수", "Fixed Income", None, None),
    ("SYN 골드선물(H)", 1, "S&P GSCI Silver Index(TR)", "Commodities", None, None),
    ("SYN 금은선물(H)", 1, "S&P GSCI Precious Metals Index(TR)", "Commodities", None, "S&P GSCI Precious Metals"),
    ("SYN 미국반도체", 1, "KRX반도체", "Equity", "Information Technology", None),
    ("SYN 삼성전자단일종목레버리지", 2, "KRX 삼성전자 지수", "Equity", None, "KRX 삼성전자"),
    ("SYN 삼성전자단일종목레버리지", 2, "KRX SK하이닉스 지수", "Equity", None, None),
    ("SYN 2차전지TOP10", 1, "KRX은행", "Equity", None, None),
    ("SYN 미국달러선물", 1, "KRX300", "FX", None, None),
])
def test_index_is_independent_of_class_and_sector(name, multiple, tracked, asset, sector, index):
    facts = classify_name(name, D(multiple), tracked)
    assert (facts.asset_class, facts.levels[0] if facts.levels else None, facts.index) == (asset, sector, index)


@pytest.mark.parametrize("name, multiple, tracked, index", [
    ("SYN 수수께끼30", 1, "KRX 수수께끼 30", "KRX 수수께끼 30"), ("SYN 수수께끼30", 1, "KRX 수수께끼 25", None),
    ("SYN 수수께끼인버스2X", -2, "KRX 수수께끼", "KRX 수수께끼"), ("SYN 수수께끼액티브", 1, "S&P 500", None), ("SYN 수수께끼", -1, "S&P 500", None), ("SYN 수수께끼", 1, None, None),
])
def test_index_does_not_wait_for_an_asset_class(conn, name, multiple, tracked, index):
    classify = collect(conn, {BANK: (name, D(multiple))}, {BANK: (tracked, None)})
    out = aggregate(expand("a", BANK, D(100), "exact", classify, lambda _: None).leaves, D(1000), True)
    assert {k: b["net"] for k, b in out["dimensions"]["asset_class"].items()} == {"Unknown data": D(100 * multiple)}
    assert {k: b["net"] for k, b in out["dimensions"]["index"].items()} == {
        index or ("no_index" if "액티브" in name else "index_missing"): D(100 * multiple)}


@pytest.mark.parametrize("name, tracked, index", [
    ("SYN 200위클리커버드콜", "코스피 200 위클리 커버드콜 ATM 지수", "KOSPI 200 위클리 커버드콜 ATM"),
    ("SYN 200타겟위클리커버드콜", "코스피 200 타겟 7% 위클리 커버드콜 지수", "KOSPI 200 타겟 7% 위클리 커버드콜"),
    ("SYN 미국나스닥100데일리커버드콜OTM", "NASDAQ-100 Daily Covered Call 101 Index(TR)", "NASDAQ 100 Daily Covered Call 101"),
    ("SYN 미국S&P500엔화노출(합성 H)", "S&P500 Yen Hedged Index(PR)", "S&P 500 Yen Hedged"),
    ("SYN 차이나항셍테크위클리타겟커버드콜", "HSTECH 15% Target Premium Weekly Covered Call Index", "HSTECH 15% Target Premium Weekly Covered Call"),
    ("SYN 차이나HSCEI커버드콜", "HSCEI ATM Covered Call Index", "HSCEI ATM Covered Call"),
    ("SYN 200커버드콜", "코스피 200 정보기술 커버드콜 지수", "KOSPI 200"),
    ("SYN 200커버드콜", "코스피 200 커버드콜 레버리지 지수", "KOSPI 200"),
    ("SYN 미국S&P500커버드콜", "S&P 500 Dividend Aristocrats Covered Call Index", "S&P 500"),
    ("SYN 미국나스닥100커버드콜", "Nasdaq-100 ex Tech Covered Call Index", "NASDAQ 100"),
    ("SYN 코스닥150커버드콜", "코스닥 150 인버스 커버드콜 지수", "KOSDAQ 150"),
    ("SYN 미국나스닥100커버드콜(H)", "S&P 500 & Nasdaq 100 Covered Call Index", "NASDAQ 100"),
    ("SYN 미국S&P500커버드콜", "S&P 500 & Nasdaq 100 Covered Call Index", "S&P 500"),
    ("SYN 200커버드콜", "코스피 200", "KOSPI 200"), ("SYN 200", "코스피 200 커버드콜 ATM 지수", "KOSPI 200"),
    ("SYN 미국S&P500커버드콜", "NASDAQ 100 Daily Covered Call Index", "S&P 500"),
    ("SYN 코스피커버드콜", "코스피 200 커버드콜 ATM 지수", "KOSPI"), ("SYN 미국S&P500", "S&P 500 Futures Index(ER)", "S&P 500"),
])
def test_an_option_or_hedged_index_keeps_its_own_row_and_the_class_of_its_benchmark(conn, name, tracked, index):
    classify = collect(conn, {BANK: (name, D(1))}, {BANK: (tracked, None)})
    found = expand("a", BANK, D(100), "exact", classify, lambda _: None).leaves
    out = aggregate(found, D(1000), True)["dimensions"]
    plain = collect(conn, {BANK: (name, D(1))}, {BANK: (None, None)})
    base = aggregate(expand("a", BANK, D(100), "exact", plain, lambda _: None).leaves, D(1000), True)["dimensions"]
    assert set(out["index"]) == {index} and out["index"][index]["gross"] == D(100)
    assert {k: v for k, v in out.items() if k != "index"} == {k: v for k, v in base.items() if k != "index"}
    assert set(index_groups(out)) == set(index_groups({"index": {found[0].classification.entity: out["index"][index]}}))


@pytest.mark.parametrize("name, named", [
    ("SYN 미국장기국채선물(H)", ("long_government",)), ("SYN 중장기국채", ()), ("SYN 미국장기우량회사채", ()), ("SYN 단기국채", ()),
    ("SYN 미국TOP5채권혼합50", ("bond_mix",)), ("SYN 미국S&P500&GOLD", ()), (None, ()),
])
def test_a_fund_name_states_a_long_government_term_or_a_bond_mix(name, named):
    assert named_facts(name) == named


def test_every_reviewed_index_is_shown(conn):
    funds = {K("stock", "XKRX", f.symbol): f for f in reviewed_funds().values() if f.index}
    sign = {k: D(-1 if "인버스" in f.name else 1) * (2 if "레버리지" in f.name or "2X" in f.name else 1)
            for k, f in funds.items()}
    classify = collect(conn, {k: (f.name, sign[k]) for k, f in funds.items()})
    leaves = {k: expand("a", k, D(100), "exact", classify, lambda _: None).leaves for k in funds}
    assert [funds[k].name for k, found in leaves.items() if len(found) != 1 or not found[0].classification.index] == []
    index = aggregate([leaf for found in leaves.values() for leaf in found], D(100000), True)["dimensions"]["index"]
    assert not {"no_index", "index_missing"} & set(index) and sum(b["net"] for b in index.values()) == sum(sign.values()) * 100


def test_a_domestic_index_fills_the_country_only():
    facts = classify_name("SYN 삼성전자단일종목레버리지", D(2), "KRX 삼성전자 지수")
    assert (facts.asset_class, facts.country, facts.levels) == ("Equity", "KR", ())
    assert classify_name("SYN 2차전지TOP10", D(1), "KRX 2차전지 TOP 10").country == "KR"
    assert classify_name("SYN 2차전지TOP10", D(1), "Solactive Battery Index").country is None


def test_a_fund_without_a_readable_name_keeps_its_exempt_class_and_index():
    facts = classify_name("SYN 동학개미30", D(1), "KRX 동학개미 30", True)
    assert (facts.asset_class, facts.country, facts.index) == ("Equity", "KR", "KRX 동학개미 30")


def test_reviewed_evidence_file_is_valid_and_covers_the_reported_funds():
    funds = reviewed_funds()
    assert funds["390390"].index == "MVIS US Listed Semiconductor 25 Index (KRW)"
    assert funds["453640"].index == "S&P Health Care Select Sector Index (KRW)"
    assert all("액티브" not in f.name for f in funds.values() if f.index)


@pytest.mark.parametrize("text", [
    HEAD + TAIL + HEAD + TAIL, HEAD, HEAD + TAIL + 'multiple = "2"\n', HEAD + TAIL.replace("https", "http"),
    HEAD + TAIL.replace("2026-12-01", "someday"), HEAD.replace("900011", "9000111") + TAIL,
    HEAD.replace("X Index", " ") + TAIL, "[other]\n", HEAD + TAIL + 'country = "KR"\n', TYPED.replace("Equity", "Index"),
    TYPED.replace("20260101000001", "2026"), TYPED.replace('"KR"', '"Korea"'), TYPED.replace("asset_class", "asset"),
    HEAD + TAIL + 'filing = "20260101000001"\n'])
def test_bad_evidence_is_refused(tmp_path, text):
    path = tmp_path / "evidence.toml"
    path.write_text(text)
    with pytest.raises(TaxonomyError):
        load_evidence(path)


def test_type_evidence_is_read_with_and_without_an_index(tmp_path):
    path = tmp_path / "evidence.toml"
    path.write_text(TYPED)
    assert load_evidence(path)["900011"].asset_class == "Equity" and load_evidence(path)["900011"].index is None
    path.write_text(TYPED + 'index = "X Index"\ndocument = "https://example.com/a.pdf"\n')
    assert load_evidence(path)["900011"].index == "X Index"


@pytest.mark.parametrize("name, multiple, asset, tracked, expected", [
    ("SYN 수수께끼30", 1, "Equity", "X 30 Index", ("Equity", "US", "X 30")),
    ("SYN 수수께끼30", 1, "Equity", "X 25 Index", ("Equity", "US", None)),
    ("SYN 수수께끼액티브", 1, "Equity", "X Index", ("Equity", "US", None)),
    ("SYN 수수께끼채권", 1, "Fixed Income", None, ("Fixed Income", "US", None)),
    ("SYN 수수께끼", -1, "Equity", "X Index", None), ("SYN 수수께끼레버리지", 1, "Equity", None, None),
])
def test_registered_type_needs_a_name_that_agrees_with_the_factor(name, multiple, asset, tracked, expected):
    facts = registered_type(name, D(multiple), tracked, asset, "US")
    assert (facts and (facts.asset_class, facts.country, facts.index)) == expected


def test_registered_type_only_fills_names_that_cannot_be_read(conn, monkeypatch):
    unread, read, renamed = (K("stock", "XKRX", s) for s in ("900021", "900022", "900023"))
    monkeypatch.setattr(resolver, "reviewed_funds", lambda: {k.symbol: FundEvidence(
        k.symbol, name, "2026-12-01", asset_class="Equity", filing="20260101000001", country="US")
        for k, name in ((unread, "SYN 수수께끼"), (read, "SYN 국고채10년"), (renamed, "SYN 옛이름"))})
    classify = collect(conn, {unread: ("SYN 수수께끼", D(1)), read: ("SYN 국고채10년", D(1)), renamed: ("SYN 새이름", D(1))})
    assert [(c.asset_class, c.country) for c in map(classify, (unread, read, renamed))] == [
        ("Equity", "US"), ("Fixed Income", "KR"), ("Unknown data", None)]
    rows = {r["symbol"]: r["evidence"] for r in conn.execute(
        "SELECT symbol, evidence FROM classifications JOIN instruments USING (instrument_id)")}
    assert "20260101000001" in rows["900021"] and "filing" not in rows["900022"] + rows["900023"]


def test_commodity_and_currency_funds_are_grouped_once_by_what_they_hold(conn):
    keys = [K("stock", "XKRX", str(900031 + i)) for i in range(4)]
    names = (("SYN 골드선물(H)", 1), ("SYN KRX금현물", 1), ("SYN 원유선물인버스(H)", -1), ("SYN 미국달러선물레버리지", 2))
    classify = collect(conn, {k: (n, D(m)) for k, (n, m) in zip(keys, names)})
    leaves = [leaf for k in keys for leaf in expand("a", k, D(100), "exact", classify, lambda _: None).leaves]
    out = aggregate(leaves, D(1000), True)
    sector = {k: b["net"] for k, b in out["dimensions"]["sector"].items()}
    assert sector == {"Commodities > Gold": D(200), "Commodities > Crude Oil": D(-100), "FX > USD/KRW": D(200)}
    assert {k: b["net"] for k, b in out["dimensions"]["asset_class"].items()} == {"Commodities": D(100), "FX": D(200)}
    assert out["totals"]["gross"] == D(500)


def collect(conn, info, profiles=None, now=M):
    sync_listing_funds(conn, load_taxonomy(), set(info), dict.fromkeys(info, True), now, info, profiles)
    return classifier_at(conn, now, now)


@pytest.fixture
def conn(tmp_path):
    conn = connect(tmp_path / "pem.sqlite3")
    migrate(conn)
    return conn


def test_index_view_holds_sector_and_inverse_bond_funds_once(conn):
    info = {SEMI: ("KODEX 미국반도체", D(1)), HEALTH: ("KODEX 미국S&P500헬스케어", D(1)),
            BOND: ("SYN 국채선물10년인버스", D(-1)), ACTIVE: ("SYN 바이오액티브", D(1)), BANK: ("SYN 은행", D(1))}
    classify = collect(conn, info, {BOND: ("10년국채선물지수", None), ACTIVE: ("KRX바이오", None),
                                    BANK: ("KRX금융", None)})
    leaves = []
    for account, key, value in (("a", SEMI, 100), ("b", SEMI, 50), ("a", HEALTH, 30), ("b", BOND, 20),
                                ("a", ACTIVE, 7), ("a", BANK, 3)):
        leaves += expand(account, key, D(value), "exact", classify, lambda _: None).leaves
    out = aggregate(leaves, D(1000), True)
    index = out["dimensions"]["index"]
    assert {k: b["net"] for k, b in index.items()} == {
        "MVIS US Listed Semiconductor 25": D(150), "Health Care Select Sector": D(30), "10-Year KTB Futures": D(-20),
        "no_index": D(7), "index_missing": D(3)}
    assert out["dimensions"]["industry_group"][
        "Information Technology > Semiconductors & Equipment"]["net"] == D(150)
    assert out["totals"]["gross"] == D(210)
    assert all(sum(b["gross"] for b in out["dimensions"][d].values()) == D(210) for d in DIMENSIONS)
    rows = {r["symbol"]: r for r in map(dict, conn.execute(
        "SELECT symbol, evidence FROM classifications JOIN instruments USING (instrument_id)"))}
    assert '"reviewed_index"' in rows["390390"]["evidence"] and "samsungfund.com" in rows["390390"]["evidence"]
    assert '"tracked_index"' in rows["900013"]["evidence"]


def test_evidence_for_another_name_is_not_used(conn, monkeypatch):
    monkeypatch.setattr(resolver, "reviewed_funds", lambda: {
        "900014": FundEvidence("900014", "SYN 은행", "2026-12-01", "KRX 은행", "https://example.com/a")})
    assert collect(conn, {BANK: ("SYN 은행", D(1))}, {BANK: ("KRX금융", None)})(BANK).index == "KRX 은행"
    assert collect(conn, {BANK: ("SYN 은행TOP10", D(1))}, {BANK: (None, None)}, M.replace(day=2))(BANK).index is None


def test_reviewed_index_survives_a_provider_outage(conn):
    collect(conn, {SEMI: ("KODEX 미국반도체", D(1))})
    sync_listing_funds(conn, load_taxonomy(), {SEMI}, {SEMI: True}, M.replace(day=2), {SEMI: ("KODEX 미국반도체", None)})
    assert classifier_at(conn, M.replace(day=3), M.replace(day=3))(SEMI).index == "MVIS US Listed Semiconductor 25"
    assert len(repo.latest_by_source(conn, "toss_listing")) == 1
