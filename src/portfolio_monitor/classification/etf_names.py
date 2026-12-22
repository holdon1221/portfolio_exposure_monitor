from __future__ import annotations

import re
from decimal import Decimal

from portfolio_monitor.exposure.lookthrough import CASH_EQUIVALENT, COMMODITIES, FIXED_INCOME, INDEX

COMMON = r"레버리지|인버스|2X|선물|합성|엔화노출|TR|H"
RATING = r"(?:A{1,3}|BBB)[+-]?(?:이상|~A{1,3}[+-]?)?"
BOND = (r"채권|국채|국고채|국공채|미국채(?!권)|통안채|국고통안|회사채|금융채|은행채|특수은행채|특수채|전단채|물가채|"
        r"변동금리부채권|하이일드|머니마켓|(?:KOFR|SOFR|CD\d*년?)금리")
BOND_DETAIL = (r"미국|일본|아시아|대한민국|한국|달러|엔화|초단기|중단기|중장기|단기|중기|장기|종합|우량|선진|투자등급|"
               r"인플레이션|만기|자동연장|액티브|스트립|울트라|플러스|PLUS|알파|Enhanced|ESG|KIS|iShares|투자|"
               r"위클리|타겟|커버드콜|\d+개월이하|\d+~\d+년|\d+년|\d{2}-\d{2}|\d{1,2}월|[&()\s]|" + RATING)
COMMODITY = r"KRX금현물|금현물|금은|골드|금|은|WTI원유|원유|천연가스|구리실물|구리|팔라듐|3대농산물|농산물|콩|옥수수"
COMMODITY_DETAIL = r"액티브|Enhanced|[()\s]"
ULTRA_SHORT = r"머니마켓|초단기|(?<!\d)[1-3]개월이하|(?:KOFR|SOFR|CD)금리"
CASH_DETAIL = r"채권|국채|국공채|미국|일본|달러|엔화|합성|액티브|플러스|투자|KIS|H|[&()\s]"
INDEXES = {
    "KOSPI 200": r"(?:코스피)?200", "KOSPI 100": r"코스피100", "KOSPI": r"코스피", "KOSDAQ 150": r"코스닥150",
    "KRX 300": r"KRX300", "S&P 500": r"미국S&P500", "NASDAQ 100": r"미국나스닥100", "CSI 300": r"(?:차이나|중국본토)CSI300",
    "KRX 100": r"KRX100", "Dow Jones Industrial Average": r"미국다우존스30", "Russell 2000": r"미국러셀2000",
    "Nikkei 225": r"일본(?:니케이|Nikkei)225", "EURO STOXX 50": r"유로스탁스50",
}


def _matches(core: str, asset: str, detail: str) -> bool:
    return re.fullmatch(f"(?:{COMMON}|{asset}|{detail})++", core) is not None and re.search(asset, core) is not None


def classify_name(name: str, multiple: Decimal) -> tuple[str, str | None] | None:
    core = name.partition(" ")[2].strip()
    if not core or ("인버스" in core) != (multiple < 0) \
            or ("레버리지" in core or "2X" in core) != (abs(multiple) > 1):
        return None
    matches = [(INDEX, label) for label, pattern in INDEXES.items()
               if re.fullmatch(rf"{pattern}(?:{COMMON}|[()\s])*", core)]
    if _matches(core, BOND, BOND_DETAIL):
        cash = multiple == 1 and _matches(core, ULTRA_SHORT, CASH_DETAIL)
        matches.append((CASH_EQUIVALENT, "mmf" if "머니마켓" in core else "ultra_short_bond") if cash
                       else (FIXED_INCOME, None))
    if _matches(core, COMMODITY, COMMODITY_DETAIL):
        matches.append((COMMODITIES, None))
    return matches[0] if len(matches) == 1 else None
