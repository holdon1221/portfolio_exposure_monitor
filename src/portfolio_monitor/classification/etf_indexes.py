from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path

from portfolio_monitor.classification.taxonomy import TaxonomyError
from portfolio_monitor.exposure.lookthrough import EQUITY, FIXED_INCOME, MULTI_ASSET

DEFAULT_EVIDENCE = Path(__file__).with_name("etf_evidence.toml")
DOCUMENT_RE = re.compile(r"https://[A-Za-z0-9.-]+\.[A-Za-z]{2,}/\S{1,300}")
COUNTRY_RE = re.compile(r"[A-Z]{2,6}")
SYMBOL_RE = re.compile(r"[0-9][0-9A-Z]{5}")
FILING_RE = re.compile(r"20\d{12}")
FIELDS = {"symbol", "name", "date"}
INDEX_FIELDS = {"index", "document"}
TYPE_FIELDS = {"asset_class", "filing"}
CLASSES = frozenset({EQUITY, FIXED_INCOME, MULTI_ASSET})
_VARIANTS = (r"총수익(?:\s?지수)?|시장가격(?:\s?지수)?|원화환산|TR|PR|ER|NTR|KRW|USD|EUR|HKD|CNH|INR|TWD|H|(?:Net )?Total Ret(?:ur|ru)n|"
             r"Price Return|Excess Return")
VARIANT = re.compile(rf"\((?:{_VARIANTS})(?:,\s*(?:{_VARIANTS}))*\)", re.I)
ENDING = re.compile(r"\s*(?:지수|인덱스|\bIndex)$", re.I)
SPELLINGS = ((r"^S&P\s?500(?=\S| )", "S&P 500"), (r"^Dow ?Jones U\.?S\.?(?= )", "Dow Jones U.S."),
             (r"^NASDAQ[- ]100(?= )", "NASDAQ 100"), (r"\bGOLD\b", "Gold"), (r"^KRX(?=[가-힣A-Z])", "KRX "),
             (r"^(?:K|KOSPI\s?|코스피\s?)200\s*(?=\D)", "KOSPI 200 "), (r"^코스피\s*(?=\S)", "KOSPI "),
             (r"^코스닥\s?150\s*(?=\D)", "KOSDAQ 150 "), (r"^코스닥\s*(?=\S)", "KOSDAQ "))
RETURNS = re.compile(r"\s*(?:(?:(?:Net )?Total|Price|Excess) Return|\bN?TR|\bPR|\bER)$", re.I)
SELECT_SECTOR = re.compile(r"(?:S&P )?(?:(?P<a>.+) Select Sector|Select Sector (?P<b>.+))", re.I)
FAMILIES = {
    "KOSPI": "종합(KOSPI)|코스피", "KOSDAQ": "종합(KOSDAQ)|코스닥", "KOSDAQ Global": "코스닥글로벌", "Korea Value-up": "코리아밸류업",
    "KOSPI 200": "코스피200|코스피200선물", "KOSDAQ 150": "코스닥150|코스닥150선물",
    "Hang Seng China Enterprises": "HSCEI(Hang Seng China Enterprise Index)|HSCEI|Hang Seng China H", "Nifty 50": "CNX NIFTY",
    "Hang Seng Tech": "HSTECH",
    "NASDAQ 100": "NASDAQ-100", "Russell 2000": "FTSE Russell 2000", "ChiNext": "SZSE ChiNext Price|SZSE ChiNext",
    "CSI 100": "CSI A100", "Philadelphia Semiconductor": "PHLX Semiconductor Sector|PHLX Semiconductor",
    "NYSE Semiconductor": "NYSE Semicondoctor", "S&P 500 Scored & Screened": "S&P500 Scored&Screened",
    "FnGuide 고배당주": "FnGuide 배당주", "FnGuide K고배당": "FnGuide 고배당 알파", "KIS 국고채 10년": "KIS 10년 국고채",
    "3-Year KTB Futures": "국채선물지수(F-KTB)|국채선물(F-KTB)|국채선물",
    "10-Year KTB Futures": "10년국채선물|10년국채선물지수(F-LKTB)|국채10년선물지수(F-LKTB Index)",
}
MARKETS = {"200": "KOSPI 200", "코스피200": "KOSPI 200", "코스피 200": "KOSPI 200", "코스피": "KOSPI"}
DOMESTIC = ("KRX", "KOSPI", "KOSDAQ", "KTB", "3-Year KTB", "10-Year KTB")


@dataclass(frozen=True)
class FundEvidence:
    symbol: str
    name: str
    date: str
    index: str | None = None
    document: str | None = None
    asset_class: str | None = None
    filing: str | None = None
    country: str | None = None


def _squash(text: str) -> str:
    return re.sub(r"\s", "", text).upper()


def index_family(name: str, core: str, broad: tuple[str, ...]) -> str:
    text, before = VARIANT.sub("", " ".join(name.split())).strip(), None
    while text != before:
        before, text = text, RETURNS.sub("", ENDING.sub("", text)).strip()
    known = {_squash(label): label for label in broad}
    known |= {_squash(alias): label for label, aliases in FAMILIES.items() for alias in aliases.split("|")}
    for spelling in (text, re.sub(r"^F-", "", text), re.sub(r"\s*Futures$", "", text)):
        if (label := known.get(_squash(spelling))) is not None:
            return label
    if (sector := SELECT_SECTOR.fullmatch(text)) is not None:
        return f"{sector['a'] or sector['b']} Select Sector"
    for pattern, spelling in SPELLINGS:
        text = re.sub(pattern, spelling, text)
    if re.fullmatch(r"[가-힣]+", text):
        text = next((f"{label} {text}" for word, label in MARKETS.items() if core.startswith(word)), text)
    return text


def index_sizes(text: str) -> set[str]:
    return set(re.findall(r"(?<![\d.~])(?<!\d-)\d{2,3}(?![\d~-])", re.sub(r"TOP\s?\d+|\d+\s?(?:년|개월)", " ", text, flags=re.I)))


def index_terms(text: str) -> set[int]:
    found = re.findall(r"(?<![\d~])(\d{1,2})년(\+?)", text)
    return {term for years, more in found for term in range(int(years), 100 if more else int(years) + 1)}


def subject(name: str) -> str:
    text = ENDING.sub("", VARIANT.sub("", name).strip())
    return re.sub(r"^(?:KRX|FnGuide|WISE)\s*|\s*TOP\s?\d+$", "", text)


def load_evidence(path: Path = DEFAULT_EVIDENCE) -> dict[str, FundEvidence]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    entries = data.get("fund", [])
    if set(data) - {"fund"} or not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise TaxonomyError("ETF evidence must contain only [[fund]] tables")
    out = {}
    for item in entries:
        found = [part for part in (INDEX_FIELDS, TYPE_FIELDS) if part <= set(item)]
        allowed = FIELDS.union(*found) | ({"country"} if TYPE_FIELDS in found else set())
        if not found or not FIELDS <= set(item) <= allowed \
                or not all(isinstance(v, str) and v.strip() == v and v for v in item.values()):
            raise TaxonomyError("ETF evidence needs symbol, name and date with an index and its document, "
                                "or an asset class and its filing")
        if not SYMBOL_RE.fullmatch(item["symbol"]) or not DOCUMENT_RE.fullmatch(item.get("document", "https://a.bc/d")) \
                or not FILING_RE.fullmatch(item.get("filing", "20000000000000")) \
                or item.get("asset_class", EQUITY) not in CLASSES \
                or not COUNTRY_RE.fullmatch(item.get("country", "KR")):
            raise TaxonomyError(f"ETF evidence for {item['symbol']!r} has a bad code, document, filing, class or country")
        try:
            date.fromisoformat(item["date"])
        except ValueError:
            raise TaxonomyError(f"ETF evidence for {item['symbol']} needs an ISO date") from None
        if item["symbol"] in out:
            raise TaxonomyError(f"duplicate ETF evidence for {item['symbol']}")
        out[item["symbol"]] = FundEvidence(**item)
    return out


@lru_cache(maxsize=1)
def reviewed_funds() -> dict[str, FundEvidence]:
    return load_evidence()
