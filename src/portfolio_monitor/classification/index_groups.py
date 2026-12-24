from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from portfolio_monitor.classification.etf_indexes import FAMILIES
from portfolio_monitor.classification.etf_names import BOND_MIX, COUNTRIES, MIX, SECTORS
from portfolio_monitor.exposure.lookthrough import COMMODITIES, CRYPTO, EQUITY, FIXED_INCOME, FX, INDEX, MULTI_ASSET

DEFAULT_RULES = Path(__file__).with_name("index_groups.toml")
UNGROUPED = "index_ungrouped"
BROAD = "Broad Market"
TECHNOLOGY = "Technology"
EQUITY_BOND = "Equity & Bond Mix"
OTHER_MIX = "Other Mix"
ALLOCATION = "Target Date & Allocation"
INFLATION = "Inflation-Linked Bonds"
AGGREGATE = "Aggregate Bonds"
GOVERNMENT = "Government Bonds"
MONEY = "Money Market"
YEARS = re.compile(r"(\d{1,2})(?:\s?[-~]\s?(\d{1,2}))?\s?(\+)?\s?-?(?:년|years?\b|yrs?\b|y\b)\s?(\+)?", re.I)
MONTHS = re.compile(r"(\d{1,2})(?:\s?[-~]\s?(\d{1,2}))?\s?-?(?:개월|months?\b|m\b)", re.I)
TERMS = {"short": re.compile(r"단기|short.term|ultra.short", re.I), "intermediate": re.compile(r"중기|intermediate", re.I),
         "long": re.compile(r"장기|long.term", re.I)}
MATURITIES = ("short", "intermediate", "long")
NOISE = re.compile(r"[\s\W_]+|\d+(?:\.\d+)?%?")
CJK = re.compile(r"[가-힣]")
SPLIT = re.compile(r"(?<!\d)(\d0)\s?[:/]?\s?(\d0)(?!\d)")
STOCKS = re.compile(r"주식|\b(?:equit(?:y|ies)|stocks?)\b", re.I)
TOP_PICKS = re.compile(r"(?<![A-Za-z])TOP\s?\d", re.I)
JOINED_TOP = re.compile(r"(?:(?<=[a-z])|(?<=[A-Z]{2}))(?=T(?:OP|op)\s?\d)")
OVERLAY = re.compile(r"커버드콜|covered call|buy-?write", re.I)
REFERENCE = re.compile(r"\((?!(?:PUT|CALL|IPO|SPAC|BDC|CTA|FRN|INV|LEV|BEAR|BULL|HDG)\))[A-Z]{3,4}\)")
MIX_TAIL = re.compile(r"채권?혼합\d*$|혼합\d*$")
BUSINESS_GROUP = re.compile(r"([가-힣A-Za-z]{2,8}?)그룹")
FUTURES_THEMES = ("Energy", "Materials", "Nuclear & Power Infrastructure", "Batteries", "Agribusiness", "Clean Energy")
PRECIOUS = {"Gold", "Silver", "Platinum & Palladium", "Precious Metals"}
SOVEREIGN = {AGGREGATE, GOVERNMENT, INFLATION, MONEY, "Central Bank Bonds"}
GENERIC_REGIONS = ("GLOBAL", "EM", "ASIA", "LATAM")
GENERIC_THEMES = ("Infrastructure", "Materials", TECHNOLOGY)
REGION_CODES = {"DE": "EU", "FR": "EU", "EUROPE": "EU", "HK": "CN"}
BOND_ORDER = ("Preferred Securities", MONEY, "High Yield Bonds", "Leveraged Loans", "Mortgage & Securitized",
              "Municipal Bonds", "Corporate Bonds", "Central Bank Bonds", INFLATION, GOVERNMENT, AGGREGATE)


@dataclass(frozen=True)
class IndexGroup:
    path: tuple[str, ...] | None
    reason: str | None = None


@dataclass(frozen=True)
class Reading:
    found: dict[str, tuple[str, ...]]
    unknown: tuple[str, ...]

    def get(self, kind: str) -> tuple[str, ...]:
        return self.found.get(kind, ())


def _literal(word: str) -> str:
    pattern = "".join(r"[\s-]*" if c in " -" else re.escape(c) + (
        r"\s?" if CJK.match(c + n) and n.isalpha() or c.isascii() and c.isalpha() and CJK.match(n) else "")
        for c, n in zip(word, word[1:] + " "))
    if len(word) == 1 and CJK.match(word):
        return rf"(?<![가-힣]){pattern}(?![가-힣])"
    left = r"(?<![A-Za-z])" if word[0].isascii() and word[0].isalpha() else ""
    right = r"(?![A-Za-z])" if word[-1].isascii() and word[-1].isalpha() else ""
    return left + pattern + right


class Rules:
    def __init__(self, path: Path = DEFAULT_RULES):
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        self.cuts = data["cuts"]
        self.meanings: dict[str, list[tuple[str, str]]] = {}
        self.families = tuple((region, re.compile(p)) for region, patterns in data["families"].items()
                              for p in patterns)
        self.aliases = data["aliases"]
        for region, words in (*COUNTRIES.items(), *data["regions"].items()):
            self._add("|".join(w for w in words.split("|") if w != "KRX"), "region", region)
        for region, words in data["implied"].items():
            self._add(words, "implied", region)
        for region, words in data["companies"].items():
            self._add(words, "region", region)
            for word in words.split("|"):
                self._add(word, "company", word)
        for kind, words in data["providers"].items():
            self._add(words, "provider", kind)
        for kind in ("neutral", "vague", "broad", "mixed", "balanced", "target", "allocation"):
            self._add(data[kind]["words"], kind, kind)
        for word in data["strategy"]["words"].split("|"):
            self._add(word, "strategy", word)
        for levels, words in SECTORS.items():
            self._add(words, "theme", self.segment(levels))
        for kind, table in (("theme", "themes"), ("style", "styles"), ("bond", "bonds"), ("currency", "currencies"),
                            ("crypto", "crypto")):
            for segment, words in data[table].items():
                self._add(words, kind, segment)
        for kind, words in data["commodities"].items():
            self._add(words, *(("context", "context") if kind == "context" else ("commodity", kind)))
        for group, words in data["benchmarks"].items():
            self._add(words, "benchmark", group)
            for word in words.split("|"):
                self._add(FAMILIES.get(word, word), "benchmark", group)
        self.styles = tuple(data["styles"])
        literals = sorted(self.meanings, key=len, reverse=True)
        self.token = re.compile("|".join(f"(?P<w{n}>{_literal(w)})" for n, w in enumerate(literals)), re.I)
        self.words = literals

    def _add(self, words: str, kind: str, value: str) -> None:
        for word in words.split("|"):
            meaning = (kind, value)
            known = self.meanings.setdefault(word.lower(), [])
            if meaning not in known:
                known.append(meaning)

    def segment(self, levels: tuple[str, ...]) -> str:
        for depth in range(len(levels), 0, -1):
            if (segment := self.cuts.get(" > ".join(levels[:depth]))) is not None:
                return segment
        return levels[0]

    def read(self, name: str) -> Reading:
        for alias, written in self.aliases.items():
            name = re.sub(rf"\b{re.escape(alias)}\b", written, name)
        name = JOINED_TOP.sub(" ", name)
        if OVERLAY.search(name):
            name = REFERENCE.sub(lambda m: m[0] if m[0][1:-1].lower() in self.meanings else " ", name)
        text = MIX.sub(lambda m: f" {MIX_TAIL.sub('', m[0])} 혼합 ", YEARS.sub(" ", MONTHS.sub(" ", name)))
        text = SPLIT.sub(lambda m: " Blend " if int(m[1]) + int(m[2]) == 100 else m[0], text)
        matches = list(self.token.finditer(text))
        starts, ends = [m.start() for m in matches] + [len(text)], [0] + [m.end() for m in matches]
        gaps = [text[a:b] for a, b in zip(ends, starts)]
        unknown = [gap.strip() for gap in gaps if NOISE.sub("", gap)]
        found: dict[str, list[str]] = {}
        for n, match in enumerate(matches):
            word = match.group()
            if CJK.match(word) and CJK.search(gaps[n][-1:]) or CJK.match(word[-1]) and CJK.match(gaps[n + 1]):
                unknown.append(word)
                continue
            for kind, value in self.meanings[self.words[int(match.lastgroup[1:])]]:
                values = found.setdefault(kind, [])
                if value not in values:
                    values.append(value)
        for region, pattern in self.families:
            if pattern.search(name) and "region" not in found:
                found["region"] = [region]
        business = BUSINESS_GROUP.search(name)
        meanings = dict(self.meanings.get(business[1].lower(), ())) if business else {}
        if business and set(meanings) <= {"company", "region"} and set(meanings) != {"region"}:
            found["business"] = [business[1]]
            unknown = [word for word in unknown if word not in business[0]]
        return Reading({k: tuple(v) for k, v in found.items()}, tuple(unknown))


@lru_cache(maxsize=1)
def rules() -> Rules:
    return Rules()


@lru_cache(maxsize=4096)
def _reading(name: str) -> Reading:
    return rules().read(name)


def _maturity(name: str, evidence: Mapping) -> str | None:
    spans = [(int(a), 99 if p or q else int(b or a)) for a, b, p, q in YEARS.findall(name)]
    if len(spans) == 1:
        low, high = spans[0]
        return MATURITIES[0] if high <= 3 else MATURITIES[1] if high <= 10 else MATURITIES[2] if low >= 10 else None
    if not spans and MONTHS.search(name):
        return MATURITIES[0]
    named = [term for term, pattern in TERMS.items() if pattern.search(name)]
    if not spans and len(named) == 1:
        return named[0]
    stated = [m for m in evidence.get("maturity", ()) if m in MATURITIES or m == "ultra_short"]
    if not stated and not spans and "long_government" in evidence.get("named", ()):
        return MATURITIES[2]
    return None if len(stated) != 1 or spans else "short" if stated[0] == "ultra_short" else stated[0]


def _region(read: Reading, evidence: Mapping) -> tuple[str | None, str | None]:
    named = {REGION_CODES.get(r, r) for r in read.get("region")}
    stated = {REGION_CODES.get(c, c) for c in evidence.get("country", ())}
    known = stated.copy().pop() if len(stated) == 1 else None
    specific = named - set(GENERIC_REGIONS) or named
    if len(specific) > 1:
        return " + ".join(sorted(specific)), None
    if specific:
        region = specific.pop()
        conflict = known and known != region and region not in GENERIC_REGIONS and known not in GENERIC_REGIONS
        return (None, "conflict") if conflict else (region, None)
    if known:
        return known, None
    if len(implied := read.get("implied")) == 1:
        return implied[0], None
    if len(stated) > 1:
        return None, "conflict"
    return ("KR", None) if "native" in read.get("provider") and not read.unknown else (None, "region")


def _equity(read: Reading, evidence: Mapping, table: Rules) -> tuple[tuple[str, ...] | None, str | None]:
    themes = [t for t in read.get("theme") if t not in GENERIC_THEMES] or \
        [t for t in GENERIC_THEMES if t in read.get("theme")][:1]
    styles = [s for s in table.styles if s in read.get("style")]
    benchmarks = [b.partition(" > ")[::2] for b in read.get("benchmark")]
    region, problem = _region(read, evidence)
    if len(benchmarks) == 1 and region is None and problem == "region":
        region, problem = benchmarks[0][0], None
    business, companies = read.get("business"), read.get("company")
    plain = not read.unknown and not read.get("vague")
    levels = [table.segment(tuple(path)) for path in evidence.get("levels", ()) if path]
    if len(themes) > 2 or read.get("mixed"):
        return None, "composite"
    if business:
        segment = ("Business Group", business[0])
    elif themes and (themes[0] != TECHNOLOGY or not read.get("broad")):
        segment = (" + ".join(sorted(themes)),)
    elif styles:
        segment = (styles[0],)
    elif len(benchmarks) == 1 and not companies:
        segment = (benchmarks[0][1],)
    elif len(companies) == 1 and plain and not read.get("broad") and not benchmarks:
        segment = ("Single Stock", companies[0])
    elif len(levels) == 1:
        segment = (levels[0],)
    elif plain and not companies and not benchmarks and (read.get("broad") or read.get("provider")):
        segment = (BROAD,)
    else:
        return None, "segment"
    if read.unknown and segment != tuple(levels):
        return None, "unread"
    if read.get("context") and set(themes) & set(FUTURES_THEMES) and EQUITY not in evidence.get("asset_class", ()):
        return None, "asset_class"
    return (None, problem) if problem else ((EQUITY, region, *segment), None)


def _bond(name: str, read: Reading, evidence: Mapping) -> tuple[tuple[str, ...] | None, str | None]:
    kinds = read.get("bond")
    if any(read.get(kind) for kind in ("style", "benchmark", "broad")) or set(kinds) <= SOVEREIGN and (
            read.get("theme") or read.get("company")):
        return None, "composite"
    kind = next((k for k in BOND_ORDER if k in kinds), AGGREGATE)
    if kind == "Corporate Bonds" and {GOVERNMENT, "Central Bank Bonds"} & set(kinds):
        kind = AGGREGATE
    region, problem = _region(read, evidence)
    if problem:
        return None, problem
    maturity = None if kind == MONEY else _maturity(name, evidence)
    return (FIXED_INCOME, region, kind, *([maturity] if maturity else [])), None


def _mix(name: str, read: Reading, evidence: Mapping, kinds: set[str]) -> tuple[str, ...] | None:
    if STOCKS.search(name) or TOP_PICKS.search(name) and not read.unknown:
        kinds = kinds | {"equity"}
    if BOND_MIX.search(name) or "bond_mix" in evidence.get("named", ()):
        kinds = kinds | {"bond"}
    if len(kinds) > 1:
        return MULTI_ASSET, EQUITY_BOND if kinds == {"equity", "bond"} else OTHER_MIX
    return (MULTI_ASSET, ALLOCATION) if read.get("balanced") else None


def _commodity(read: Reading, energy: bool) -> tuple[str, ...] | None:
    kinds = set(read.get("commodity")) | ({"Energy"} if energy else set())
    kinds = kinds - {"Broad Commodities"} or kinds
    if len(kinds) > 1 and kinds <= PRECIOUS:
        kinds = {"Precious Metals"}
    return (COMMODITIES, " + ".join(sorted(kinds))) if len(kinds) < 3 else None


def index_group(name: str, evidence: Mapping | None = None) -> IndexGroup:
    evidence, table = evidence or {}, rules()
    read = _reading(name)
    stated = {EQUITY if c == INDEX else c for c in evidence.get("asset_class", ())}
    bonds, commodities = read.get("bond"), read.get("commodity")
    if any(word != "Short" or not bonds for word in read.get("strategy")):
        return IndexGroup(None, "strategy")
    others = any(read.get(kind) for kind in ("style", "benchmark", "company", "broad", "business"))
    energy = bool(read.get("context")) and read.get("theme") == ("Energy",) and not (
        others or read.get("region") or read.get("vague"))
    equities = others or bool(read.get("theme")) and not energy
    assets = [kind for kind in ("bond", "commodity", "crypto", "currency")
              if read.get(kind) or kind == "commodity" and energy]
    if read.get("allocation") or read.get("target"):
        path, problem = (MULTI_ASSET, ALLOCATION), None
    elif read.get("mixed") or read.get("balanced"):
        path = _mix(name, read, evidence, {*assets, *(["equity"] if equities else [])})
        problem = None if path else "unread" if read.unknown else "composite"
    elif len(assets) > 1 or equities and (
            read.get("crypto") or read.get("currency") or commodities and not read.get("theme")):
        path, problem = None, "composite"
    elif read.unknown and assets:
        path, problem = None, "unread"
    elif bonds:
        path, problem = _bond(name, read, evidence)
    elif read.get("crypto"):
        path, problem = (CRYPTO, read.get("crypto")[0] if len(read.get("crypto")) == 1 else "Crypto Basket"), None
    elif read.get("currency"):
        path, problem = (FX, read.get("currency")[0]), None
    elif energy or commodities and (read.get("context") or stated == {COMMODITIES} or not (
            equities or stated or read.get("vague") or read.get("region"))):
        path = None if equities and commodities else _commodity(read, energy)
        problem = None if path else "composite"
    elif commodities and not equities:
        path, problem = None, "asset_class"
    else:
        path, problem = _equity(read, evidence, table)
    if path and stated and path[0] not in stated:
        return IndexGroup(None, "conflict")
    return IndexGroup(path, problem)
