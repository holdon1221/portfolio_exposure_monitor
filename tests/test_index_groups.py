import json
import random
import re
import tomllib
from decimal import Decimal as D
from pathlib import Path

import pytest

from portfolio_monitor.classification.index_groups import DEFAULT_RULES, index_group
from portfolio_monitor.exposure.aggregate import aggregate, buckets_at, index_evidence, index_groups
from portfolio_monitor.exposure.lookthrough import EQUITY, FIXED_INCOME, Classification, Component, Composition, expand
from portfolio_monitor.models import InstrumentKey as K

WEB = Path(__file__).resolve().parents[1] / "src/portfolio_monitor/web"


def path(name, **evidence):
    group = index_group(name, evidence)
    return " > ".join(group.path) if group.path else group.reason


@pytest.mark.parametrize("names, expected", [
    (("MVIS US Listed Semiconductor 25", "Dow Jones U.S. Semiconductors", "PHLX Semiconductor", "Philadelphia Semiconductor",
      "KRX 미국 반도체 커버드콜"), "Equity > US > Semiconductors"),
    (("Health Care Select Sector", "Dynamic Pharmaceutical Intellidex", "S&P Biotechnology Select Industry",
      "MSCI USA Health Care Hedged"), "Equity > US > Health Care"),
    (("KRX 반도체", "FnGuide K-반도체", "MSCI Korea Semiconductors"), "Equity > KR > Semiconductors"),
    (("S&P 500", "S&P 500 Equal Weight", "Cboe S&P 500 BuyWrite", "S&P 500 Yen Hedged", "CRSP US Total Market"),
     "Equity > US > Broad Market"),
    (("KOSPI 200", "KOSPI 200 레버리지", "KRX 300"), "Equity > KR > Broad Market"),
    (("KOSDAQ 150",), "Equity > KR > Growth"),
    (("MSCI World", "FTSE All-World"), "Equity > GLOBAL > Broad Market"),
    (("MSCI EAFE", "FTSE Developed ex US", "MSCI World ex USA"), "Equity > GLOBAL_EX_US > Broad Market"),
    (("FnGuide 삼성그룹 밸류", "iSelect 삼성그룹주"), "Equity > KR > Business Group > 삼성"),
    (("KRX 삼성전자 선물",), "Equity > KR > Single Stock > 삼성전자"),
    (("ICE U.S. Treasury 20+ Year Bond", "KAP 미국 국채30년"), "Fixed Income > US > Government Bonds > long"),
    (("KIS 국고채 3년", "KAP 국고채 단기"), "Fixed Income > KR > Government Bonds > short"),
    (("KIS 회사채 AA- 1-3년",), "Fixed Income > KR > Corporate Bonds > short"),
    (("ICE US High Yield",), "Fixed Income > US > High Yield Bonds"),
    (("S&P GSCI Gold", "KRX 금현물", "Bloomberg Gold Subindex"), "Commodities > Gold"),
    (("S&P GSCI Crude Oil", "KRX 원유선물"), "Commodities > Crude Oil"),
    (("NYSE Arca Gold Miners", "MarketVector Global Gold Miners"), "Equity > GLOBAL > Precious Metal Miners"),
    (("미국달러선물", "KRX 미국달러선물"), "FX > USD/KRW"),
    (("CME CF Bitcoin Reference Rate - New York Variant",), "Cryptocurrency > Bitcoin"),
    (("FnGuide 테슬라채권혼합", "KRX 반도체 국고채 혼합 50"), "Multi-Asset > Equity & Bond Mix"),
    (("KRX 금&은 선물", "KRX 금 은 선물", "Solactive Gold and Silver Spot", "S&P GSCI Precious Metals"),
     "Commodities > Precious Metals"),
    (("S&P GSCI Gold and Copper",), "Commodities > Gold + Industrial Metals"),
    (("Bloomberg Commodity", "S&P GSCI", "S&P GSCI Enhanced"), "Commodities > Broad Commodities"),
    (("S&P GSCI Energy", "S&P GSCI Energy Enhanced"), "Commodities > Energy"),
    (("KOSPI 200 경기방어소비재", "WISE 경기방어주"), "Equity > KR > Defensive Sectors"),
    (("KRX 소버린AI", "KRX 소버린 AI", "Solactive K-TechTOP10", "Solactive K-Tech TOP 10", "Akros 한국 생성형 AI", "Korea Generative AI"),
     "Equity > KR > Technology"),
    (("Bloomberg US BigTechTOP10", "Bloomberg US Big Tech Top 10", "Solactive US Sovereign AI"), "Equity > US > Technology"),
    (("KEDI 미국 피지컬 AI", "KEDI 미국 피지컬AI", "Solactive US Physical AI"), "Equity > US > Robotics & Automation"),
    (("ICE U.S. Treasury 20+ Year (TLT) 5% OTM Covered Call", "ICE U.S. Treasury 20+ Year(TLT) BuyWrite"),
     "Fixed Income > US > Government Bonds > long"),
    (("ICE U.S. Treasury 7-10 Year (IEF) Covered Call",), "Fixed Income > US > Government Bonds > intermediate"),
    (("ICE U.S. 7-10 Year (TIPS) Covered Call",), "Fixed Income > US > Inflation-Linked Bonds > intermediate"),
    (("Hang Seng China Enterprises", "HSCEI ATM Covered Call", "Hang Seng China H Covered Call",
      "KRX HSCEI", "KRX CSI A100"), "Equity > CN > Broad Market"),
    (("KEDI PHLX Semiconductor TOP10", "PHLX Semiconductor Dividend"), "Equity > US > Semiconductors"),
    (("KRX SZSE ChiNext",), "Equity > CN > Growth"),
    (("S&P 500 & US Treasury Mixed", "MSCI USA Equity and Bond Balanced", "FnGuide 나스닥100 채권혼합", "FnGuide 코스피200채권혼합50"),
     "Multi-Asset > Equity & Bond Mix"),
    (("KOSPI 200 비트코인 혼합", "KOSPI 200 달러선물 혼합", "S&P Gold and Bond Balanced", "S&P 500 금 국고채 혼합"),
     "Multi-Asset > Other Mix"),
    (("US Listed China Internet ADR", "MSCI China Internet"), "Equity > CN > Software & Internet"),
    (("S&P Target Date 2045", "KIS 자산배분", "Bloomberg Global Asset Allocation", "FnGuide TRF 3070"), "Multi-Asset > Target Date & Allocation"),
    (("US TIPS 7-10 Year", "ICE U.S. Treasury Inflation Linked 7-10 Year"),
     "Fixed Income > US > Inflation-Linked Bonds > intermediate"),
    (("S&P 500 Carbon Efficient", "MSCI USA"), "Equity > US > Broad Market"),
    (("KRX CSI 한·중 반도체",), "Equity > CN + KR > Semiconductors"),
    (("Akros 은 채권혼합", "FnGuide 금채권혼합"), "Multi-Asset > Other Mix"),
])
def test_indices_with_the_same_exposure_share_a_group(names, expected):
    assert {path(name) for name in names} == {expected}


@pytest.mark.parametrize("name, reason", [
    ("KEDI 한미 반도체 롱숏", "strategy"), ("S&P 500 VIX Short-Term Futures", "strategy"),
    ("KOSPI 200 정보기술 제외", "strategy"), ("FnGuide 한미반도체 밸류체인", "segment"), ("Akros 넥스트 웨이브", "segment"),
    ("S&P 500 High Beta", "unread"), ("MSCI World Water", "unread"), ("Indxx Cybersecurity", "region"),
    ("Solactive US Cybersecurity and Cannabis", "unread"), ("Nasdaq Gold Coast 50", "unread"),
    ("S&P 500 Bond", "composite"), ("KRX 미국채 코리아밸류업", "composite"), ("FnGuide 유리기판 반도체", "unread"),
    ("Bloomberg US Convertible Liquid Bond", "unread"), ("US Catastrophe Bond", "unread"),
    ("US Treasury 2-10 Year Flattener", "unread"), ("Bloomberg Gold Zeta", "unread"), ("S&P 500 Zeta", "unread"),
    ("S&P 500 (PUT)", "unread"), ("S&P GSCI Gold, Copper and Corn", "composite"), ("US Treasury & Gold", "composite"), ("Bitcoin and US Treasury", "composite"), ("S&P 500 and Bitcoin", "composite"),
    ("S&P 500 Gold Hedged", "composite"), ("Bloomberg Gold and Bitcoin Futures", "composite"),
    ("S&P GSCI Non-Energy", "strategy"), ("S&P GSCI ex Energy", "strategy"), ("S&P GSCI Light Energy", "unread"),
    ("S&P GSCI Energy & Metals", "unread"), ("S&P GSCI Energy Zeta", "unread"), ("S&P GSCI Energy Companies", "composite"),
    ("S&P GSCI Zeta", "unread"), ("KOSPI 200 리츠 혼합", "composite"), ("S&P 500 Mixed", "composite"),
    ("KRX 국고채 회사채 혼합", "composite"), ("KRX 듣도보도못한 채권혼합", "unread"), ("KRX 듣도보도못한 TOP5 채권혼합", "unread"),
    ("S&P 500 (PUT) Covered Call", "unread"), ("ICE US Treasury 2 Year (FRN) Covered Call", "unread"),
    ("ICE US Treasury 20+ Year (ZETA)", "unread"), ("S&P 500 (INV) Covered Call", "unread"), ("S&P 500 (LEV) Covered Call", "unread"), ("US Treasury 20+ Year (ex TIPS) Covered Call", "strategy"),
    ("KOSPI 200 경기방어소비재 제외", "strategy"), ("S&P 500 Defensive", "unread"), ("US TechnoTOP10", "segment"),
    ("KOSPI 200 삼성전자", "segment"), ("US Electricity Futures", "asset_class"), ("US Banks, Software and Defense", "composite"),
])
def test_insufficient_names_stay_ungrouped_with_a_reason(name, reason):
    assert path(name) == reason


@pytest.mark.parametrize("known", ["US Semiconductors", "KRX 반도체", "ICE U.S. Treasury 7-10 Year", "S&P GSCI Gold",
                                   "Bitcoin Reference Rate", "KRX 미국달러선물", "KIS 회사채 AA- 1-3년", "KOSPI 200",
                                   "S&P 500 Dividend Aristocrats"])
def test_a_word_the_rules_do_not_know_is_never_dropped(known):
    assert index_group(known).path
    for word in ("Zorblax", "듣도보도못한"):
        assert index_group(f"{known} {word}").path is None and index_group(f"{word} {known}").path is None


def test_similar_names_with_other_exposure_stay_apart():
    names = ("S&P GSCI Gold", "NYSE Arca Gold Miners", "KRX 은행", "S&P GSCI Silver", "S&P GSCI Precious Metals", "S&P 500",
             "S&P 500 Low Volatility", "MSCI Emerging Markets", "MSCI Emerging Markets ex China", "MSCI World", "MSCI EAFE",
             "KIS 국고채 10년", "KIS 국고채 30년", "KRX 반도체", "MSCI USA Semiconductors")
    assert len({index_group(name).path for name in names} - {None}) == len(names)


def test_fund_facts_fill_gaps_and_contradictions_stay_open():
    assert path("Indxx Cybersecurity", country=["US"]) == "Equity > US > Software & Internet"
    assert path("KTB", maturity=["short"]) == "Fixed Income > KR > Government Bonds > short"
    assert path("KIS 국고채 30년", maturity=["short"]) == "Fixed Income > KR > Government Bonds > long"
    assert path("US Treasury Bond Futures", named=["long_government"]) == "Fixed Income > US > Government Bonds > long"
    assert path("US Treasury 2 Year", named=["long_government"]) == "Fixed Income > US > Government Bonds > short"
    assert path("KTB", maturity=["short"], named=["long_government"]) == "Fixed Income > KR > Government Bonds > short"
    mixed = {"asset_class": ["Multi-Asset"], "named": ["bond_mix"]}
    assert path("Solactive US TOP5 Balanced50", **mixed) == "Multi-Asset > Equity & Bond Mix"
    assert path("Solactive US Balanced50", **mixed) == "Multi-Asset > Target Date & Allocation"
    assert path("Solactive Gold Balanced50", **mixed) == "Multi-Asset > Other Mix"
    assert path("KRX 듣도보도못한 혼합", **mixed) == "unread"
    assert path("Synthetic Unknown", country=["US"], levels=[["Financials", "Insurance"]]) == "Equity > US > Financials"
    assert path("Zorblax Semiconductor", country=["US"], levels=[["Financials"]]) == "unread"
    assert path("MSCI USA Semiconductors", country=["KR"]) == "conflict"
    assert path("KRX 반도체", asset_class=["Fixed Income"]) == "conflict"
    assert path("Indxx Cybersecurity", country=["US", "JP"]) == "conflict"


SYNTHETIC = {k: Classification(EQUITY if n % 3 else FIXED_INCOME, fund=True, index=i, multiple=D(1), country=c)
             for n, (k, i, c) in enumerate((K("stock", "US", f"F{n}"), i, c) for n, (i, c) in enumerate((
                 ("ICE U.S. Treasury 1-3 Year", "US"), ("PHLX Semiconductor", None), ("MVIS US Listed Semiconductor 25", "US"),
                 ("KIS 국고채 10년", "KR"), ("Indxx Cybersecurity", "US"), ("Synthetic Unknown", None),
                 ("Synthetic Bond Bond", None), (None, None))))}
STOCK = K("stock", "US", "AAA")


def _leaves(account, key, value):
    classes = SYNTHETIC | {STOCK: Classification(EQUITY, "Health Care")}
    return expand(account, key, D(value), "exact", classes.get, lambda _: None).leaves


@pytest.mark.parametrize("seed", range(20))
def test_groups_only_rearrange_the_exact_index_rows(seed):
    rng = random.Random(seed)
    leaves = [leaf for key in rng.choices([*SYNTHETIC, STOCK], k=25)
              for leaf in _leaves("a", key, rng.randint(-10**6, 10**6))]
    result = aggregate(leaves, D(10**6), True)
    index, groups = result["dimensions"]["index"], index_groups(result["dimensions"])
    listed = [d["key"] for g in groups.values() for d in g["indices"]]
    assert sorted(listed) == sorted(set(index) - {"no_index", "index_missing"})
    for g in groups.values():
        for f in ("long", "short", "net", "gross"):
            assert not g["indices"] or g[f] == sum(d[f] for d in g["indices"])
    for f in ("long", "short", "net", "gross"):
        assert sum(g[f] for g in groups.values()) == result["totals"][f] == sum(b[f] for b in index.values())
    for key in {"no_index", "index_missing"} & set(index):
        assert all(groups[key][f] == index[key][f] for f in ("long", "short", "net", "gross", "net_pct"))
    stored = json.loads(json.dumps(result["dimensions"], default=str))
    assert {k: g["gross"] for k, g in index_groups(stored).items()} == {k: g["gross"] for k, g in groups.items()}


def test_every_account_reads_the_pooled_fund_evidence():
    keyed = K("stock", "US", "F4")
    bare = {keyed: Classification(EQUITY, fund=True, index="Indxx Cybersecurity", multiple=D(1))}
    first, second = _leaves("a", keyed, 100), expand("b", keyed, D(50), "exact", bare.get, lambda _: None).leaves
    pooled = index_evidence(first + second)
    view = aggregate(second, D(1000), True, evidence=pooled)
    alone = aggregate(second, D(1000), True)
    assert set(index_groups(view["dimensions"])) == {"Equity > US > Software & Internet"}
    assert set(index_groups(alone["dimensions"])) == {"index_ungrouped"}
    row = view["dimensions"]["index"]["Indxx Cybersecurity"]
    assert row.pop("evidence") == {"asset_class": [EQUITY], "country": ["US"]}
    assert row == {k: v for k, v in alone["dimensions"]["index"]["Indxx Cybersecurity"].items() if k != "evidence"}


def test_constituents_give_no_index_evidence():
    fund = K("stock", "US", "F1")
    held = Composition("issuer_full", (Component(STOCK, "equity", D(1)),))
    classes = SYNTHETIC | {STOCK: Classification(EQUITY, "Health Care", country="JP")}
    leaves = expand("a", fund, D(100), "exact", classes.get, {fund: held}.get).leaves
    assert index_evidence(leaves) == {}
    assert set(index_groups(aggregate(leaves, D(100), True)["dimensions"])) == {"Equity > US > Semiconductors"}


def test_snapshots_without_evidence_or_index_rows_are_readable():
    row = {"label": "KOSPI 200", "long": "10", "short": "0", "net": "10", "gross": "10", "long_pct": None, "quality": "exact"}
    groups = buckets_at({"index": {"KOSPI 200": row}}, "index_group")
    assert groups["Equity > KR > Broad Market"]["gross"] == D(10) and groups["Equity > KR > Broad Market"]["net_pct"] is None
    assert buckets_at({}, "index_group") == {} and buckets_at({"index": {"KOSPI 200": row}}, "index") == {"KOSPI 200": row}


def test_every_group_name_has_a_korean_label():
    data = tomllib.loads(DEFAULT_RULES.read_text(encoding="utf-8"))
    names = {"Broad Market", "Business Group", "Single Stock", "Target Date & Allocation", "Equity & Bond Mix", "Other Mix",
             "index_ungrouped", "Crypto Basket", *data["cuts"].values(), *data["regions"]}
    for table in ("themes", "styles", "bonds", "commodities", "currencies", "crypto"):
        names |= set(data[table])
    names |= {part for key in data["benchmarks"] for part in key.split(" > ")}
    labels = set(re.findall(r'^  "([^"]+)":', (WEB / "labels.js").read_text(encoding="utf-8"), re.M))
    assert names - {"context"} <= labels
