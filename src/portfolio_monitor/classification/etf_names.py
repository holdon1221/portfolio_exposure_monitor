from __future__ import annotations

import re
from dataclasses import dataclass, replace
from decimal import Decimal

from portfolio_monitor.classification.etf_indexes import DOMESTIC, FAMILIES, index_family, index_sizes, index_terms, subject
from portfolio_monitor.exposure.lookthrough import CASH_EQUIVALENT, COMMODITIES, EQUITY, FIXED_INCOME, FX, INDEX, \
    MULTI_ASSET

SEMI = ("Information Technology", "Semiconductors & Equipment")
SOFTWARE = ("Information Technology", "Software")
PHARMA = ("Health Care", "Pharmaceuticals & Biotechnology")
CAPITAL = ("Industrials", "Capital Goods")
MEDIA = ("Communication Services", "Media & Entertainment")
AUTOS = ("Consumer Discretionary", "Automobiles")
SECTORS = {
    ("Information Technology",): "IT|정보통신|테크놀로지",
    SEMI: "반도체|비메모리반도체|메모리반도체|HBM반도체|DRAM반도체|낸드메모리반도체|CPU반도체|반도체칩메이커|반도체팹리스|"
          "반도체소부장|반도체전공정|반도체후공정|반도체장비",
    SOFTWARE: "소프트웨어|사이버보안",
    ("Health Care",): "헬스케어|바이오헬스케어",
    PHARMA: "바이오|바이오테크|바이오시밀러|신약|빅파마|비만치료제|제약",
    ("Health Care", "Health Care Equipment & Services", "Medical Devices"): "의료기기|의료기기소부장",
    ("Financials",): "금융|금융지주",
    ("Financials", "Banks"): "은행",
    ("Financials", "Insurance"): "보험",
    ("Financials", "Diversified Financials", "Capital Markets"): "증권",
    ("Communication Services",): "커뮤니케이션서비스|커뮤니케이션",
    MEDIA: "미디어|미디어컨텐츠|KPOP|K-POP|K콘텐츠|웹툰|드라마",
    MEDIA + ("Entertainment",): "게임|게임산업|게임테크",
    ("Consumer Discretionary",): "경기소비재",
    AUTOS: "자동차|자동차소부장",
    ("Consumer Discretionary", "Consumer Services"): "여행레저",
    ("Consumer Staples",): "필수소비재|생활소비재",
    ("Consumer Staples", "Food & Beverage"): "푸드",
    ("Consumer Staples", "Household & Personal Products"): "화장품|뷰티",
    ("Industrials",): "산업재|중공업|조선해운",
    CAPITAL: "기계장비",
    CAPITAL + ("Construction & Engineering",): "건설",
    CAPITAL + ("Shipbuilding",): "조선|조선기자재",
    CAPITAL + ("Aerospace & Defense",): "방산|방산소부장|우주항공방산",
    ("Industrials", "Transportation"): "운송",
    ("Energy",): "에너지|원유생산기업|원유에너지기업",
    ("Materials", "Materials", "Metals & Mining"): "철강|철강소재|금채굴기업",
    ("Utilities",): "유틸리티",
    ("Real Estate",): "리츠|부동산리츠|오피스리츠",
}
THEMES = (
    "2차전지|2차전지산업|2차전지소부장|2차전지소재|2차전지양극재|2차전지핵심소재|전고체배터리|실리콘음극재|배터리|리사이클링|리튬|"
    "AI데이터센터|AI인프라|AI전력인프라|AI전력핵심설비|AI전력핵심인프라|AI전력기기|AI전력|AI광통신|AI광통신네트워크|AI클라우드인프라|"
    "AI플랫폼|AI인공지능|AI에이전트|생성형AI|온디바이스AI|의료AI|메디컬AI|피지컬AI|소버린AI|에이전틱AI|AI테크|AI빅테크|AI기판|"
    "AI소프트웨어|데이터센터|클라우드컴퓨팅|광통신|네트워크인프라|전력인프라|전력설비투자|전력GRID인프라|ESS|MLCC|기판|"
    "로봇|로보틱스|휴머노이드|휴머노이드로봇|로보택시|자율주행|전기차|수소차|전기|친환경차|스마트카|스마트모빌리티|퓨처모빌리티|"
    "우주|우주테크|우주항공|우주항공테크|우주위성통신|위성네트워크|드론UAM|양자컴퓨팅|메타버스|"
    "원자력|원자력SMR|SMR원자력|SMR|신재생에너지|친환경에너지|친환경|클린에너지|태양광|수소|수소경제|차세대연료전지|"
    "에너지화학|기후변화솔루션|탄소효율그린뉴딜|농업융복합산업|농업경제|희토류|전략자원생산기업|자원생산기업|글로벌인프라|"
    "천연가스인프라|인터넷|빅테크|테크|금융테크|플랫폼|e커머스|콘텐츠|컬처|저작권핵심기업|소비트렌드|"
    "명품|럭셔리|혁신기술|미래전략기술|BBIG|5G산업|디지털성장|뉴딜디지털플러스|컨슈머|컨슈머파워|"
    "내수주|수출주|K수출핵심기업|지주회사|지주|밸류체인"
)
EQUITY_WORDS = (
    "고배당주|고배당|배당성장주|배당성장|배당증가성장주|배당가치|배당귀족|배당킹|배당퀄리티|배당저변동|배당주|배당|"
    "성장주|성장기업|가치주|우량가치|우량주|우량업종대표주|우선주|대형가치주|대형성장주|대형주|중형주저변동|중형주|중소형주|중소형|"
    "초대형주|대표기업|블루칩|주주환원|주주환원가치주|주주환원고배당주|주주가치|자사주매입고배당주|모멘텀주|로우볼|저변동성|저변동|"
    "주식분산|주식베스트셀러|선진국MSCI|신흥국MSCI|이머징마켓MSCI|토탈월드스탁|시장대표|일등기업|강소기업"
)
INDEXES = {
    "KOSPI 200": "코스피200|K200", "KOSPI 100": "코스피100", "KOSPI 50": "코스피50", "KOSPI": "코스피",
    "KOSDAQ 150": "코스닥150", "KOSDAQ": "코스닥", "KOSDAQ Global": "코스닥글로벌", "KRX 300": "KRX300",
    "KRX 100": "KRX100", "KTOP 30": "KTOP30", "Korea Value-up": "코리아밸류업", "MSCI Korea": "MSCI Korea|MSCI KOREA",
    "S&P 500": "미국S&P500", "NASDAQ 100": "미국나스닥100", "Dow Jones Industrial Average": "미국다우존스30",
    "Russell 2000": "미국러셀2000", "CSI 300": "차이나CSI300|중국본토CSI300", "CSI 100": "중국본토대형주CSI100",
    "CSI 500": "차이나강소기업CSI500", "FTSE China A50": "차이나A50", "Hang Seng China Enterprises": "차이나HSCEI|차이나H",
    "Hang Seng Tech": "차이나항셍테크", "ChiNext": "차이나심천ChiNext", "STAR 50": "차이나과창판STAR50|중국과창판STAR50",
    "Nikkei 225": "일본니케이225|일본Nikkei225", "TOPIX": "일본TOPIX", "TOPIX 100": "일본TOPIX100",
    "EURO STOXX 50": "유로스탁스50", "DAX": "독일DAX", "Nifty 50": "인도Nifty50|인도니프티50", "VN30": "베트남VN30",
    "MSCI World": "MSCI선진국", "Philadelphia Semiconductor": "미국필라델피아반도체",
}
COUNTRIES = {
    "US": "미국|나스닥", "JP": "일본", "CN": "차이나|중국|중국본토|차이나글로벌", "IN": "인도", "EU": "유럽|유로스탁스",
    "KR": "코리아|한국|K|K-|KRX", "GLOBAL": "글로벌|선진국", "ASIA": "아시아", "SG": "싱가포르",
}
INDEX_COUNTRIES = {
    "KR": "KOSPI 200|KOSPI 100|KOSPI 50|KOSPI|KOSDAQ 150|KOSDAQ|KOSDAQ Global|KRX 300|KRX 100|KTOP 30|Korea Value-up|"
          "MSCI Korea",
    "US": "S&P 500|NASDAQ 100|Dow Jones Industrial Average|Russell 2000|Philadelphia Semiconductor",
    "CN": "CSI 300|CSI 100|CSI 500|FTSE China A50|Hang Seng China Enterprises|Hang Seng Tech|STAR 50|ChiNext",
    "JP": "Nikkei 225|TOPIX|TOPIX 100", "EU": "EURO STOXX 50", "DE": "DAX", "IN": "Nifty 50", "VN": "VN30",
    "GLOBAL": "MSCI World",
}
INDEX_SECTORS = {"Philadelphia Semiconductor": SEMI}
COMMODITY_KINDS = {
    "Gold": "KRX금현물|금현물|국제금|골드|금", "Silver": "은", "Precious Metals": "금은", "Crude Oil": "WTI원유|원유",
    "Natural Gas": "천연가스", "Copper": "구리실물|구리", "Palladium": "팔라듐", "Agriculture": "3대농산물|농산물",
    "Soybeans": "콩", "Corn": "옥수수", "Carbon Allowances": "유럽탄소배출권|글로벌탄소배출권",
}
PAIRS = {"USD/KRW": "미국달러선물", "JPY/KRW": "일본엔선물"}
ISSUERS = {"통안채": "central_bank", "특수은행채": "agency", "특수채": "agency"}
GOVERNMENT = "국채|국고채|미국채|물가채"
CORPORATE = "회사채|금융채|은행채|하이일드|전단채"
OVERNIGHT = "KOFR금리|SOFR금리|CD금리"
WORDS = {
    "track": "레버리지|인버스|2X|선물|합성|엔화노출|TR|H|(|)| ",
    "strategy": "커버드콜|커버드콜OTM|커버드콜ATM|타겟|위클리|데일리|위클리고정|데일리고정|타겟커버드콜|변동성확대시커버드콜",
    "shape": "액티브|플러스|PLUS|Plus|plus|+|&|동일가중|산업|테마|기업|포커스|핵심|그룹주|주|Fn|FnGuide|iSelect|INDXX|Indxx|"
             "SOLACTIVE|FACTSET|FactSet|STOXX|NYSE|ESG|유니버설|리더스|AI|퀄리티|Enhanced|1호|2호|탑픽|주도주|인덱스|S&P|MSCI|다우존스|"
             "코어|맞춤형|파운드리|핵심공정|핵심장비|필라델피아",
    "government": GOVERNMENT, "corporate": CORPORATE,
    "bond": "채권|국공채|통안채|국고통안|특수은행채|특수채|변동금리부채권|머니마켓|CD1년금리|" + OVERNIGHT,
    "bond_detail": "달러|엔화|대한민국|초단기|중단기|중장기|단기|중기|장기|종합|우량|선진|투자등급|인플레이션|만기|자동연장|스트립|울트라|"
                   "알파|KIS|iShares|투자",
    "exchange": "ICE",
    "theme": THEMES, "equity": EQUITY_WORDS,
}
ACTIVE = re.compile(r"액티브|\bActive\b", re.I)
FOREIGN = re.compile("|".join(["한·중", r"\bU\.?S\b", *(re.escape(w) for code, words in COUNTRIES.items() if code != "KR"
                                          for w in words.split("|"))]))
LITERALS: dict[str, tuple[str, object]] = {w: (kind, None) for kind, words in WORDS.items() for w in words.split("|")}
for _path, _words in SECTORS.items():
    LITERALS |= {w: ("sector", _path) for w in _words.split("|")}
for _kind, _named in (("commodity", COMMODITY_KINDS), ("fx", PAIRS)):
    for _label, _words in _named.items():
        LITERALS |= {w: (_kind, _label) for w in _words.split("|")}
for _label, _words in INDEXES.items():
    LITERALS |= {w: ("index", _label) for w in _words.split("|")}
for _code, _words in COUNTRIES.items():
    LITERALS |= {w: ("country", _code) for w in _words.split("|")}
PATTERNS = (
    ("mix", r"(?:[가-힣]*채권?)?혼합\d*|TDF\d{4}|TRF\d{4}|자산배분|멀티에셋|밸런스"),
    ("term", r"(?<!\d)(?:\d+~\d+년|\d+년|\d{2}-\d{2}|\d{1,2}월|\d+개월이하)"),
    ("rating", r"(?:A{1,3}|BBB)(?![A-Za-z])[+-]?(?:이상|~A{1,3}[+-]?)?"),
    ("company", r"[가-힣A-Za-z]{2,12}?(?:선물)?단일종목"),
    ("shape", r"(?:TOP|Top)\d*"),
    ("country", r"미국(?=채권)"),
)
LATE_PATTERNS = (
    ("company", r"[가-힣A-Za-z]{2,8}?그룹(?:주)?|[가-힣A-Za-z]{2,10}?밸류체인"),
    ("shape", r"\d{2,3}(?!\d)"),
)
_LITERAL = "|".join(re.escape(w) for w in sorted(LITERALS, key=len, reverse=True))
TOKEN = re.compile("|".join([f"(?P<{kind}_{n}>{p})" for n, (kind, p) in enumerate(PATTERNS)]
                            + [f"(?P<literal>{_LITERAL})"]
                            + [f"(?P<{kind}_late{n}>{p})" for n, (kind, p) in enumerate(LATE_PATTERNS)]))
MIX = re.compile(PATTERNS[0][1])
BOND_MIX = re.compile(r"채권?\s?혼합")
LONG_GOVERNMENT = re.compile(r"(?<!중)장기.*국채|국채.*(?<!중)장기")
OVERLAYS = ((re.compile("커버드콜"), re.compile(r"커버드콜|Covered Call|Buy-?Write", re.I)),
            (re.compile("엔화노출"), re.compile(r"엔화노출|Yen Hedged", re.I)))
OVERLAY_WORDS = re.compile(r"커버드콜|엔화노출|타겟|프리미엄|데일리|위클리|고정|분배|옵션|지수|(?<![A-Za-z])(?:Covered Call|Buy-?Write|Yen Hedged|Cboe|Target|"
                           r"Premium|Daily|Weekly|Monthly|Fixed|Distribution|Volatility Contingent|ATM|OTM|Index|V\d)(?![A-Za-z])", re.I)
NOT_PLAIN_EQUITY = re.compile("채(?!굴)|금리|통안|달러|엔화|원유|금현물|롱|숏|헤지|버퍼|인컴|우선증권|단기자금|GOLD|BOND|Bond|코인|이더리움|가상자산")
TRACKING = {"track", "country", "index"}
FIXED = {"bond", "government", "corporate", "bond_detail", "term", "rating", "track", "country", "strategy", "shape"}
CASH_WORDS = {"채권", "국채", "국공채", "미국", "일본", "달러", "엔화", "합성", "액티브", "플러스", "투자", "KIS", "H", "&", "(", ")",
              " ", "머니마켓"} | set(OVERNIGHT.split("|"))
DOMESTIC_BONDS = {"국고채", "통안채", "국고통안", "특수채", "특수은행채", "KOFR금리", "CD금리", "CD1년금리"}
MAX_NAME = 120
ETN = re.compile(r"\s*ETN\s*(\(H\))?\s*[A-Z]?$")
ETN_FACTOR = re.compile(r"(인버스)?\s*(-?\d(?:\.\d)?)X\s*(?:레버리지)?")
ETN_SPELLINGS = ((r"(?<!미국)S&P\s?500", "미국S&P500"), (r"(?<!미국)나스닥\s?100", "미국나스닥100"),
                 (r"KOSPI\s?200|코스피\s200", "코스피200"), (r"KOSDAQ\s?150|코스닥\s150", "코스닥150"),
                 (r"Russell\s?2000", "미국러셀2000"), (r"미국달러\s선물", "미국달러선물"), (r"블룸버그|솔랙티브", ""))


@dataclass(frozen=True)
class NameFacts:
    asset_class: str
    entity: str | None = None
    levels: tuple[str, ...] = ()
    country: str | None = None
    index: str | None = None
    years: tuple[Decimal, Decimal] | None = None
    issuer: str | None = None
    matures: tuple[int, int] | None = None


def _tokens(core: str) -> list[tuple[str, str, object]] | None:
    out, at = [], 0
    if core.startswith("200"):
        out, at = [("index", "200", "KOSPI 200")], 3
    while at < len(core):
        found = TOKEN.match(core, at)
        if found is None:
            return None
        text = found.group()
        kind, value = LITERALS.get(text) or (found.lastgroup.rpartition("_")[0], None)
        out.append((kind, text, value))
        at = found.end()
    return out


def _years(tokens: list) -> tuple[Decimal, Decimal] | None:
    terms = [text for kind, text, _ in tokens if kind == "term"]
    if len(terms) != 1 or not terms[0].endswith("년"):
        return None
    bounds = [Decimal(x) for x in terms[0][:-1].split("~")]
    return min(bounds), max(bounds)


def _matures(tokens: list) -> tuple[int, int] | None:
    dated = [text for kind, text, _ in tokens if kind == "term" and re.fullmatch(r"\d{2}-(?:0[1-9]|1[0-2])", text)]
    return (2000 + int(dated[0][:2]), int(dated[0][3:])) if len(dated) == 1 else None


def _common(paths: set[tuple[str, ...]]) -> tuple[str, ...]:
    out = ()
    for level in zip(*paths):
        if len(set(level)) != 1:
            break
        out += (level[0],)
    return out


def _country(tokens: list, index: str | None) -> str | None:
    codes = {value for kind, _, value in tokens if kind == "country"}
    codes |= {"US" for _, text, _ in tokens if text == "미국채"}
    codes |= {code for code, labels in INDEX_COUNTRIES.items() if index in labels.split("|")}
    return codes.pop() if len(codes) == 1 else None


def _only(tokens: list, kind: str) -> str | None:
    values = {value for k, _, value in tokens if k == kind}
    return values.pop() if len(values) == 1 else None


def _agrees(core: str, multiple: Decimal) -> bool:
    return bool(core) and ("인버스" in core) == (multiple < 0) \
        and ("레버리지" in core or "2X" in core) == (abs(multiple) > 1)


def _from_name(name: str, multiple: Decimal, tracked: str | None) -> NameFacts | None:
    core = name.partition(" ")[2].strip()
    if not _agrees(core, multiple):
        return None
    if MIX.search(core):
        return NameFacts(MULTI_ASSET)
    tokens = _tokens(core)
    if tokens is None:
        return None
    kinds = {kind for kind, _, _ in tokens}
    texts = {text for _, text, _ in tokens}
    if kinds & {"bond", "government", "corporate"}:
        if not kinds <= FIXED:
            return None
        bounded = any(re.fullmatch(r"[1-3]개월이하", t) for t in texts)
        plain = texts - {"초단기"} if bounded else texts
        if multiple == 1 and (texts & set(OVERNIGHT.split("|")) or "머니마켓" in texts or bounded) \
                and all(t in CASH_WORDS or bounded and re.fullmatch(r"[1-3]개월이하", t) for t in plain):
            return NameFacts(CASH_EQUIVALENT, "mmf" if "머니마켓" in texts else "ultra_short_bond")
        government, corporate = "government" in kinds, "corporate" in kinds
        issuers = {ISSUERS.get(t) for k, t, _ in tokens if k == "bond" and t != "채권"}
        issuers |= {"government"} if government else set()
        issuers |= {"corporate"} if corporate else set()
        issuer = issuers.pop() if len(issuers) == 1 else "aggregate" if not issuers and "종합" in texts else None
        domestic = bool(texts & DOMESTIC_BONDS) or "국채선물" in core and "country" not in kinds
        country = "KR" if domestic and not kinds & {"country"} else None if domestic else _country(tokens, None)
        return NameFacts(FIXED_INCOME, country=country, years=_years(tokens), issuer=issuer,
                         matures=_matures(tokens))
    if "commodity" in kinds:
        allowed = {"commodity", "track", "strategy", "exchange"}
        extra = {t for k, t, _ in tokens if k not in allowed}
        return NameFacts(COMMODITIES, _only(tokens, "commodity")) if extra <= {"액티브", "Enhanced", "S&P"} else None
    if "fx" in kinds:
        return NameFacts(FX, _only(tokens, "fx")) if kinds <= {"fx", "track"} else None
    if kinds & {"exchange", "bond_detail", "term", "rating"}:
        return None
    labels = {value for kind, _, value in tokens if kind == "index"}
    if not labels and kinds <= {"track", "country"} and tracked:
        labels = {index_family(tracked, core, tuple(INDEXES))} & set(INDEXES)
    index = labels.pop() if len(labels) == 1 else None
    pure = index is not None and kinds <= TRACKING | {"strategy"}
    paths = {value for kind, _, value in tokens if kind == "sector"} | ({INDEX_SECTORS[index]} if index in INDEX_SECTORS
                                                                       else set())
    country = _country(tokens, index)
    if pure and not paths:
        return NameFacts(INDEX, index, country=country, index=index)
    if not (paths or index or kinds & {"theme", "equity", "company", "index"}):
        return None
    if NOT_PLAIN_EQUITY.search(core.replace("원유생산기업", "").replace("원유에너지기업", "")):
        return None
    levels = () if kinds & {"theme", "company"} else _common(paths)
    return NameFacts(EQUITY, levels=levels, country=country, index=index if pure else None)


def _etn(name: str, multiple: Decimal) -> str | None:
    name = ETN.sub(r"\1", name)
    for spelling, word in ETN_SPELLINGS:
        name = re.sub(spelling, word, name)
    found = ETN_FACTOR.search(name)
    if found is None:
        return name
    if Decimal(found[2]) * (-1 if found[1] else 1) != multiple:
        return None
    word = ("인버스" if multiple < 0 else "") + ("레버리지" if abs(multiple) > 1 else "")
    return f"{name[:found.start()]} {word}{name[found.end():]}"


def _contradicts(core: str, facts: NameFacts | None, tracked: str, index: str) -> bool:
    for read in (index_sizes, index_terms):
        named, stated = read(core), read(tracked)
        if named and stated and not named & stated:
            return True
    held = [words for label, words in COMMODITY_KINDS.items() if label in tracked]
    if held and not any(word in core for words in held for word in words.split("|")):
        return True
    company = re.match(r"(.+?)(?:선물)?단일종목", core)
    if company and company[1] not in tracked:
        return True
    if facts is None:
        return False
    kind, path = LITERALS.get(subject(tracked), (None, None))
    if facts.asset_class in (FIXED_INCOME, COMMODITIES, FX) and (index in INDEXES or kind == "sector"):
        return True
    return kind == "sector" and path != facts.levels \
        or index.startswith(DOMESTIC) and facts.country not in (None, "KR")


def is_active(name: str | None) -> bool:
    return bool(name) and ACTIVE.search(name) is not None


def named_facts(name: str | None) -> tuple[str, ...]:
    return tuple(fact for fact, pattern in (("bond_mix", BOND_MIX), ("long_government", LONG_GOVERNMENT))
                 if name and pattern.search(name))


def benchmark(name: str | None) -> str | None:
    return index_family(name, "", tuple(INDEXES)) or name if name else None


def tracked_index(name: str, multiple: Decimal, tracked: str | None, facts: NameFacts | None = None) -> str | None:
    core = name.partition(" ")[2].strip()
    if not tracked or "액티브" in core or not _agrees(core, multiple):
        return None
    index = index_family(tracked, core, tuple(INDEXES))
    return None if _contradicts(core, facts, tracked, index) else index


def classify_name(name: str, multiple: Decimal, tracked: str | None = None,
                  tax_exempt: bool = False) -> NameFacts | None:
    return _indexed(_classify(name, multiple, tracked, tax_exempt), name, multiple, tracked)


def _overlaid(text: str) -> str | None:
    found = [(match.end() - match.start(), label, text[:match.start()] + " " + text[match.end():])
             for label, words in INDEXES.items()
             for word in (label, *words.split("|"), *FAMILIES.get(label, label).split("|"))
             if (match := re.search(r"[\s-]*".join(map(re.escape, re.sub(r"[\s-]", "", word))) + r"(?!\d)", text, re.I))]
    _, label, rest = max(found, default=(0, None, ""))
    return None if re.search(r"[^\W\d_]", OVERLAY_WORDS.sub(" ", rest)) else label


def _overlay(facts: NameFacts, name: str, multiple: Decimal, tracked: str | None) -> NameFacts:
    index = tracked_index(name, multiple, tracked, facts)
    if index and _overlaid(index) == facts.index and any(a.search(name) and b.search(index) for a, b in OVERLAYS):
        return replace(facts, index=index)
    return facts


def _indexed(facts: NameFacts | None, name: str, multiple: Decimal, tracked: str | None) -> NameFacts | None:
    if facts is not None and facts.index:
        return _overlay(facts, name, multiple, tracked)
    if facts is None or (index := tracked_index(name, multiple, tracked, facts)) is None:
        return facts
    return replace(facts, index=index, country=facts.country or ("KR" if index.startswith(DOMESTIC) and not FOREIGN.search(index)
                                                                   else None))


def registered_type(name: str, multiple: Decimal, tracked: str | None, asset_class: str,
                    country: str | None) -> NameFacts | None:
    if not _agrees(name.partition(" ")[2].strip(), multiple):
        return None
    return _indexed(NameFacts(asset_class, country=country), name, multiple, tracked)


def _classify(name: str, multiple: Decimal, tracked: str | None, tax_exempt: bool) -> NameFacts | None:
    note = ETN.search(name[:MAX_NAME])
    if len(name) > MAX_NAME or note and (name := _etn(name, multiple)) is None:
        return None
    facts = _from_name(name, multiple, tracked)
    if note and facts is not None and facts.asset_class == CASH_EQUIVALENT:
        facts = NameFacts(FIXED_INCOME)
    if not tax_exempt:
        return facts
    if facts is None:
        return NameFacts(EQUITY, country="KR") if multiple == 1 and not MIX.search(name) else None
    if facts.asset_class not in (EQUITY, INDEX) or facts.country not in (None, "KR"):
        return None
    return replace(facts, country="KR")
