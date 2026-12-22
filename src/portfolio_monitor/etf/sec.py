from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import xml.etree.ElementTree as ET
from xml.parsers import expat
from dataclasses import dataclass
from collections.abc import Callable
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from time import monotonic
from zoneinfo import ZoneInfo

import httpx

from portfolio_monitor.adapters.common import ProviderError, ReadOnlyClient, Spacing
from portfolio_monitor.etf.versions import BALANCING_KEYS, BALANCING_SUFFIX, IMMATERIAL, INDEX_SWAP, UNMAPPED, \
    Holding, Parsed, RegistryEntry, store_version
from portfolio_monitor.market.feeds import Session
from portfolio_monitor.models import InstrumentKey, iso, parse_iso

USER_AGENT_ENV = "PEM_SEC_USER_AGENT"
WWW = "https://www.sec.gov"
TICKERS_PATH = "/files/company_tickers_mf.json"
COMPANIES_PATH = "/files/company_tickers.json"
SIC_RE = re.compile(r"[0-9]{4}")
CIK_RE = re.compile(r"\d{10}")
BROWSE_PATH = "/cgi-bin/browse-edgar"
ARCHIVE_RE = re.compile(r"/Archives/edgar/data/\d{1,10}/\d{18}/primary_doc\.xml")
USER_AGENT_RE = re.compile(r"[ -~]{3,150}@[A-Za-z0-9.-]+\.[A-Za-z]{2,}[ -~]{0,50}")
SERIES_RE = re.compile(r"S\d{9}")
TICKER_RE = re.compile(r"[A-Z][A-Z0-9.\-]{0,9}")
ACCESSION_RE = re.compile(r"\d{10}-\d{2}-\d{6}")
MAX_DOCUMENT = 64 * 1024 * 1024
MAX_HOLDINGS = 50000
MIN_INTERVAL = 0.25
TICKER_MAP_AGE = 86400
FAILURE_BACKOFF = 600
ATOM = "{http://www.w3.org/2005/Atom}"
CASH_CATEGORIES = ("STIV", "RA")
DERIVATIVE_CATEGORIES = ("DCO", "DCR", "DE", "DFE", "DIR", "DO")
NEW_YORK = ZoneInfo("America/New_York")
MAX_OTHER_ASSETS = Decimal("0.05")
PARSER_REVISION = "nport-4"
WITHOUT_NOTIONAL = "derivatives without mapped notional"
MATERIAL_SHARE = Decimal("0.001")
FINANCING_RATES = frozenset({"FEDL01", "SOFR", "SOFRRATE", "OBFR01"})
PLAIN = (False, None, None)
TOTALS_TOLERANCE = Decimal("0.02")


class SecError(ValueError):
    pass


def user_agent(env: dict | None = None) -> str | None:
    value = (env if env is not None else os.environ).get(USER_AGENT_ENV, "").strip()
    if not value:
        return None
    if not USER_AGENT_RE.fullmatch(value):
        raise SecError(f"{USER_AGENT_ENV} must be printable ASCII and contain a contact e-mail address")
    return value


@dataclass(frozen=True)
class Filing:
    accession: str
    cik: str
    filed: date


class SecClient:
    def __init__(self, agent: str, transport: httpx.AsyncBaseTransport | None = None):
        self.agent = agent
        self.http = ReadOnlyClient(WWW, {("GET", TICKERS_PATH, None), ("GET", BROWSE_PATH, None),
                                         ("GET", ARCHIVE_RE, None), ("GET", COMPANIES_PATH, None)}, (WWW,),
                                   timeout=60, transport=transport)
        self._companies: dict[str, str] | None = None
        self._malformed: set[str] = set()
        self._companies_at = 0.0
        self._companies_failed_at = -FAILURE_BACKOFF
        self.spacing = Spacing(MIN_INTERVAL)
        self._series: dict[str, str] | None = None
        self._series_at = 0.0
        self._failed_at = -FAILURE_BACKOFF

    async def _get(self, path: str, params: dict | None = None) -> bytes:
        await self.spacing.wait()
        return await self.http.get_limited(path, MAX_DOCUMENT, params=params, headers={"User-Agent": self.agent})

    async def series_for(self, ticker: str) -> str | None:
        if self._series is None or monotonic() - self._series_at > TICKER_MAP_AGE:
            if monotonic() - self._failed_at < FAILURE_BACKOFF:
                raise SecError("ticker map recently unavailable")
            self._failed_at = monotonic()
            try:
                data = json.loads(await self._get(TICKERS_PATH))
                fields = data["fields"]
                if not isinstance(fields, list) or not isinstance(data["data"], list):
                    raise TypeError
                symbol, series = fields.index("symbol"), fields.index("seriesId")
                rows = [r for r in data["data"] if isinstance(r, list) and len(r) == len(fields)]
            except (ValueError, KeyError, TypeError, AttributeError):
                raise SecError("unexpected ticker map format") from None
            mapping = {str(r[symbol]).upper(): str(r[series]) for r in rows
                       if isinstance(r[series], str) and SERIES_RE.fullmatch(r[series])}
            if not mapping:
                raise SecError("ticker map has no valid series")
            self._series = mapping
            self._series_at = monotonic()
            self._failed_at = -FAILURE_BACKOFF
        return self._series.get(ticker.upper())

    async def cik_for(self, ticker: str) -> str | None:
        if self._companies is None or monotonic() - self._companies_at > TICKER_MAP_AGE:
            if monotonic() - self._companies_failed_at < FAILURE_BACKOFF:
                raise SecError("company map recently unavailable")
            self._companies_failed_at = monotonic()
            try:
                data = json.loads(await self._get(COMPANIES_PATH))
            except ValueError:
                raise SecError("unexpected company map format") from None
            if not isinstance(data, dict):
                raise SecError("unexpected company map format")
            mapping, malformed = {}, set()
            for row in data.values():
                raw = row.get("ticker") if isinstance(row, dict) else None
                if not isinstance(raw, str) or not TICKER_RE.fullmatch(raw.upper()):
                    continue
                symbol = raw.upper().replace(".", "-")
                cik = row.get("cik_str")
                if type(cik) is not int or not 0 < cik < 10 ** 10:
                    malformed.add(symbol)
                    continue
                normalized = f"{cik:010d}"
                if mapping.setdefault(symbol, normalized) != normalized:
                    malformed.add(symbol)
            if not mapping:
                raise SecError("company map has no valid entries")
            self._companies = mapping
            self._malformed = malformed
            self._companies_at = monotonic()
            self._companies_failed_at = -FAILURE_BACKOFF
        symbol = ticker.upper().replace(".", "-")
        if symbol in self._malformed:
            raise SecError("malformed or ambiguous company map entry")
        return self._companies.get(symbol)

    async def sic_for(self, cik: str) -> str | None:
        if not CIK_RE.fullmatch(cik):
            raise SecError("invalid CIK")
        body = await self._get(BROWSE_PATH, {"action": "getcompany", "CIK": cik, "type": "10-K", "dateb": "",
                                             "owner": "include", "count": "10", "output": "atom"})
        return parse_company_sic(body, cik)

    async def fund_id(self, ticker: str) -> str | None:
        return await self.series_for(ticker) or await self.cik_for(ticker)

    async def latest_filing(self, series: str) -> Filing | None:
        if not SERIES_RE.fullmatch(series) and not CIK_RE.fullmatch(series):
            raise SecError("invalid series id")
        body = await self._get(BROWSE_PATH, {"action": "getcompany", "CIK": series, "type": "NPORT-P",
                                             "dateb": "", "owner": "include", "count": "10", "output": "atom"})
        return parse_filing_feed(body)

    async def document(self, filing: Filing) -> bytes:
        return await self._get(document_url(filing).removeprefix(WWW))

    async def aclose(self) -> None:
        await self.http.aclose()


def _reject_dtd(*_args) -> None:
    raise SecError("document type declarations are not accepted")


def _safe_xml(body: bytes) -> ET.Element:
    if len(body) > MAX_DOCUMENT:
        raise SecError("document too large")
    scanner = expat.ParserCreate()
    scanner.StartDoctypeDeclHandler = _reject_dtd
    scanner.EntityDeclHandler = _reject_dtd
    try:
        scanner.Parse(body, True)
        return ET.fromstring(body)
    except (expat.ExpatError, ET.ParseError) as exc:
        raise SecError(f"malformed XML: {exc}") from None


def parse_company_sic(body: bytes, cik: str) -> str | None:
    root = _safe_xml(body)
    companies = root.findall(f"{ATOM}company-info") if root.tag == f"{ATOM}feed" else []
    if len(companies) != 1:
        raise SecError("unexpected company feed format")
    info = companies[0]
    identifiers = info.findall(f"{ATOM}cik")
    if len(identifiers) != 1 or (identifiers[0].text or "").strip() != cik:
        raise SecError("company feed belongs to a different CIK")
    codes = info.findall(f"{ATOM}assigned-sic")
    if not codes:
        return None
    code = (codes[0].text or "").strip()
    if len(codes) != 1 or not SIC_RE.fullmatch(code):
        raise SecError("malformed SIC code")
    return code


def parse_filing_feed(body: bytes) -> Filing | None:
    root = _safe_xml(body)
    best = None
    for entry in root.iter(f"{ATOM}entry"):
        content = entry.find(f"{ATOM}content")
        if content is None:
            continue
        fields = {child.tag.split("}")[-1]: (child.text or "").strip() for child in content.iter()}
        accession, href = fields.get("accession-number", ""), ""
        link = entry.find(f"{ATOM}link")
        if link is not None:
            href = link.get("href", "")
        cik = re.search(r"/Archives/edgar/data/(\d{1,10})/", href)
        if fields.get("filing-type") not in ("NPORT-P", "NPORT-P/A") or not ACCESSION_RE.fullmatch(accession) \
                or cik is None:
            continue
        try:
            filed = date.fromisoformat(fields.get("filing-date", ""))
        except ValueError:
            continue
        candidate = Filing(accession, cik.group(1), filed)
        if best is None or (candidate.filed, candidate.accession) > (best.filed, best.accession):
            best = candidate
    return best


def _local(tag: str) -> str:
    return tag.split("}")[-1]


def _child(node: ET.Element, name: str) -> ET.Element | None:
    return next((c for c in node if _local(c.tag) == name), None)


def _text(node: ET.Element | None, name: str) -> str | None:
    found = _child(node, name) if node is not None else None
    return found.text.strip() if found is not None and found.text and found.text.strip() not in ("N/A", "") \
        else None


def _number(value: str | None) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise SecError(f"invalid number {value[:20]!r}") from None
    if not number.is_finite() or abs(number) >= Decimal("1e18"):
        raise SecError("number out of range")
    return number


def _find(node: ET.Element, name: str) -> ET.Element | None:
    return next((n for n in node.iter() if _local(n.tag) == name), None)


def _identifier(item: ET.Element, name: str) -> str | None:
    ids = _child(item, "identifiers")
    found = _child(ids, name) if ids is not None else None
    value = found.get("value", "").strip() if found is not None else ""
    return value or None


def _notional(item: ET.Element) -> Decimal | None:
    info = _child(item, "derivativeInfo")
    future = _child(info, "futrDeriv") if info is not None else None
    if future is None:
        return None
    amount, currency = _number(_text(future, "notionalAmt")), _text(future, "curCd") or _text(item, "curCd")
    profile = (_text(future, "payOffProf") or "").lower()
    if amount is None or (currency not in (None, "USD")) or profile not in ("long", "short"):
        return None
    return -abs(amount) if profile == "short" else abs(amount)


def _unmapped_size(item: ET.Element, value: Decimal) -> Decimal | None:
    info = _child(item, "derivativeInfo")
    terms = next((n for n in info if _local(n.tag) in ("futrDeriv", "swapDeriv", "othDeriv")), None) \
        if info is not None else None
    if terms is None:
        return None
    listed = _child(terms, "notionalAmts")
    amounts = [(n.get("amt"), n.get("curCd")) for n in listed] if listed is not None else \
        [(_text(terms, "notionalAmt"), _text(terms, "curCd"))]
    try:
        sizes = [_number(amount) if currency == "USD" else None for amount, currency in amounts]
    except SecError:
        return None
    if not sizes or not all(sizes):
        return None
    return max(abs(value), sum(abs(size) for size in sizes))


def _index_swap(item: ET.Element) -> tuple[Decimal | None, str | None]:
    amount, name, identifier = _index_swap_terms(item)
    if amount is None:
        return None, None
    ref = hashlib.sha256(f"{identifier or ''}\x00{name}".encode()).hexdigest()[:16]
    return amount, f"{ref} {name.replace('|', '/')[:100]}"


def _index_swap_terms(item: ET.Element) -> tuple[Decimal | None, str | None, str | None]:
    info = _child(item, "derivativeInfo")
    swap = _child(info, "swapDeriv") if info is not None else None
    ref = _child(swap, "descRefInstrmnt") if swap is not None else None
    basket = _child(ref, "indexBasketInfo") if ref is not None else None
    if basket is None:
        return None, None, None
    name, identifier = _text(basket, "indexName"), _text(basket, "indexIdentifier")
    receive, pay = _child(swap, "floatingRecDesc"), _child(swap, "floatingPmntDesc")
    amount, currency = _number(_text(swap, "notionalAmt")), _text(swap, "curCd")
    if not name or receive is None or pay is None or amount is None or amount <= 0 or currency != "USD":
        return None, None, None
    if any(leg.get("fixedOrFloating") != "Floating" for leg in (receive, pay)):
        return None, None, None
    rates = [leg.get("floatingRtIndex") or "" for leg in (receive, pay)]
    valid = all(r == "N/A" or r in FINANCING_RATES for r in rates)
    if sorted(r == "N/A" for r in rates) != [False, True] or not valid:
        return None, None, None
    identifier = None if _placeholder(identifier) else identifier
    return (amount if rates[1] != "N/A" else -amount), name, identifier


def _placeholder(value: str | None) -> bool:
    return value is None or set(value) <= {"0"} or value.upper() in ("N/A", "NONE")


def parse_nport(body: bytes) -> tuple[str, Parsed]:
    root = _safe_xml(body)
    gen, fund = _find(root, "genInfo"), _find(root, "fundInfo")
    if gen is None or fund is None:
        raise SecError("not an N-PORT document")
    series = _text(gen, "seriesId")
    if series is None and CIK_RE.fullmatch(cik := (_text(gen, "regCik") or "").zfill(10)):
        series = cik
    period = _text(gen, "repPdDate")
    net_assets = _number(_text(fund, "netAssets"))
    if not series or not (SERIES_RE.fullmatch(series) or CIK_RE.fullmatch(series)) or not period or not net_assets or net_assets <= 0:
        raise SecError("N-PORT header lacks series, period or net assets")
    try:
        as_of = date.fromisoformat(period)
    except ValueError:
        raise SecError("invalid reporting period date") from None
    merged: dict[tuple, dict] = {}
    unmapped: list[Decimal | None] = []
    gross_assets = gross_liabilities = Decimal(0)
    items = [n for n in root.iter() if _local(n.tag) == "invstOrSec"]
    if len(items) > MAX_HOLDINGS:
        raise SecError("too many holdings")
    for index, item in enumerate(items):
        name_prefix = ""
        category = _text(item, "assetCat") or ""
        derivative = _child(item, "derivativeInfo") is not None or category in DERIVATIVE_CATEGORIES
        value = _number(_text(item, "valUSD"))
        if value is None:
            raise SecError(f"holding {index} has no valUSD")
        short = (_text(item, "payoffProfile") or "").lower() == "short"
        if short and value > 0 and not derivative:
            value = -value
        balance = _number(_text(item, "balance"))
        identity = next((v for v in (_identifier(item, "isin"), _text(item, "cusip")) if not _placeholder(v)), None)
        ticker = (_identifier(item, "ticker") or "").upper()
        instrument = None
        if not derivative and category in ("EC", "EP") and _text(item, "invCountry") == "US" \
                and TICKER_RE.fullmatch(ticker):
            instrument = InstrumentKey("stock", "US", ticker)
        notional = _notional(item) if derivative else None
        if derivative:
            kind = "derivative"
            if notional is None:
                notional, index_name = _index_swap(item)
                if notional is not None:
                    name_prefix = INDEX_SWAP + index_name + " | "
            if notional is None:
                name_prefix = UNMAPPED
                unmapped.append(_unmapped_size(item, value))
        else:
            kind = "cash" if category in CASH_CATEGORIES else \
                "security" if instrument is not None or category in ("EC", "EP", "DBT", "ABS-O", "ABS-MBS") else "other"
        name = ((name_prefix if derivative and name_prefix else "")
                + (_text(item, "name") or "unnamed"))[:200]
        known = (notional is not None, name_prefix if name_prefix.startswith(INDEX_SWAP) else None,
                 notional < 0 if notional is not None and name_prefix.startswith(INDEX_SWAP) else None)
        key = (identity, kind, instrument, known) if identity else (f"{name[:40]}#{index}", kind, instrument, known)
        shares = instrument is not None and _text(item, "units") == "NS"
        row = merged.setdefault(key, {"value": Decimal(0), "notional": None, "name": name,
                                      "quantity": Decimal(0) if shares else None})
        row["value"] += value
        if value > 0:
            gross_assets += value
        else:
            gross_liabilities -= value
        if notional is not None:
            row["notional"] = (row["notional"] or Decimal(0)) + notional
        if row["quantity"] is not None and balance is not None:
            row["quantity"] += -abs(balance) if short else balance
    cash = _number(_text(fund, "cshNotRptdInCorD"))
    if cash:
        merged[("cash-not-reported", "cash", None, PLAIN)] = {"value": cash, "notional": None, "quantity": None,
                                                         "name": "Cash not reported in parts C or D"}
    total_assets, total_liabilities = _number(_text(fund, "totAssets")), _number(_text(fund, "totLiabs"))
    if total_assets is not None and total_liabilities is not None:
        other_assets = total_assets - gross_assets - (cash if cash and cash > 0 else Decimal(0))
        other_liabilities = total_liabilities - gross_liabilities
        if min(other_assets, other_liabilities) < -net_assets * TOTALS_TOLERANCE:
            raise SecError("fund totals are inconsistent with itemized holdings")
        if other_assets > net_assets * MAX_OTHER_ASSETS:
            raise SecError("fund totals show unitemized assets above the receivables limit")
        if Decimal(0) <= other_assets and other_liabilities >= 0:
            for key, amount, name in ((BALANCING_KEYS[0], other_assets, "Receivables and other assets"),
                                      (BALANCING_KEYS[1], -other_liabilities, "Payables and other liabilities")):
                if amount:
                    merged[(key, "cash", None, PLAIN)] = {"value": amount, "notional": None, "quantity": None,
                                                          "name": name + BALANCING_SUFFIX}
    if None not in unmapped and sum(unmapped) <= net_assets * MATERIAL_SHARE:
        for row in merged.values():
            if row["name"].startswith(UNMAPPED):
                row["name"] = (IMMATERIAL + row["name"].removeprefix(UNMAPPED))[:200]
    holdings = []
    used: set[str] = set()
    for (identity, kind, instrument, _), row in sorted(merged.items(), key=lambda kv: str(kv[0])):
        base = component = str(identity)[:56]
        number = 1
        while component in used:
            number += 1
            component = f"{base}~{number}"
        used.add(component)
        quantity = row["quantity"] if row["quantity"] else None
        price = abs(row["value"] / quantity) if quantity else None
        holdings.append(Holding(component[:64], kind, instrument, quantity, None, row["value"], row["notional"],
                                price, "USD" if price is not None else None, None, row["name"]))
    return series, Parsed(as_of, "issuer_full", holdings, net_assets, None, None, "USD")


def document_url(filing: Filing) -> str:
    return f"{WWW}/Archives/edgar/data/{int(filing.cik)}/{filing.accession.replace('-', '')}/primary_doc.xml"


def effective_for(as_of: date, calendars: list[list]) -> tuple[datetime, str]:
    after = datetime.combine(as_of + timedelta(days=1), time(0), timezone.utc)
    for sessions in calendars:
        starts = sorted(s.start for s in sessions)
        if starts and starts[0] < after <= starts[-1]:
            return next(s for s in starts if s >= after), "rule"
    day = as_of + timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return datetime.combine(day, time(9, 30), NEW_YORK).astimezone(timezone.utc), "rule"


def _with_unmapped(status: str, names: list[str | None]) -> str:
    count = sum(1 for n in names if n and n.startswith(UNMAPPED) and not n.startswith(IMMATERIAL))
    return f"{status}; {count} {WITHOUT_NOTIONAL}" if count else status


async def collect_one(conn: sqlite3.Connection, client: SecClient, key: InstrumentKey, ticker: str,
                      clock: Callable[[], datetime]) -> str:
    series = await client.fund_id(ticker)
    filing = await client.latest_filing(series) if series else None
    if filing is None:
        return "not_found"
    url = document_url(filing)
    known = conn.execute("""SELECT v.version_id, v.completeness, v.parser_revision FROM etf_versions v
                            JOIN instruments i ON i.instrument_id = v.etf_id
                            WHERE i.kind = ? AND i.venue = ? AND i.symbol = ? AND v.origin = 'sec'
                              AND (v.source_url = ? OR v.version_id IN (SELECT r.version_id FROM etf_retrievals r
                                                                         WHERE r.etf_id = v.etf_id
                                                                           AND r.source_url = ?))
                            ORDER BY v.recorded_at DESC, v.version_id DESC LIMIT 1""",
                         (key.kind, key.venue, key.symbol, url, url)).fetchone()
    if known is not None and known["parser_revision"] == PARSER_REVISION:
        if known["completeness"] == "failed":
            return "failed: unchanged"
        return _with_unmapped("unchanged", [r[0] for r in conn.execute(
            "SELECT raw_name FROM etf_holdings WHERE version_id = ?", (known["version_id"],))])
    found, parsed = parse_nport(await client.document(filing))
    if found != series:
        raise SecError("filing belongs to a different series")
    now = clock()
    calendars = [[Session(parse_iso(s), parse_iso(e)) for s, e in json.loads(r["sessions"])] for r in conn.execute(
        """SELECT sessions FROM calendar_versions WHERE market = 'US' AND recorded_at <= ?
           ORDER BY recorded_at DESC, version_id DESC""", (iso(now),))]
    parsed.effective_at, parsed.effective_basis = effective_for(parsed.as_of_date, calendars)
    parsed.origin = "sec"
    parsed.parser_revision = PARSER_REVISION
    status = store_version(conn, key, parsed, url, now, [], now)[1]
    return _with_unmapped(status, [h.raw_name for h in parsed.holdings])


async def discover(client: SecClient, registry: dict, held, funds=frozenset()) -> tuple[dict, str | None]:
    found, failure = {}, None
    for key in held:
        if key in registry or key.kind != "stock" or key.venue != "US" or not TICKER_RE.fullmatch(key.symbol):
            continue
        try:
            series = await client.series_for(key.symbol)
            if not series and key in funds and (cik := await client.cik_for(key.symbol)):
                series = await client.latest_filing(cik)
        except (SecError, ProviderError, httpx.HTTPError, PermissionError) as exc:
            failure = f"failed: {getattr(exc, 'code', None) or type(exc).__name__}"
            continue
        if series:
            found[key] = RegistryEntry(key, "SEC N-PORT", "sec_nport", key.symbol)
    return found, failure


async def collect(conn: sqlite3.Connection, client: SecClient, registry: dict,
                  clock: Callable[[], datetime]) -> dict[str, str]:
    results = {}
    for key, entry in registry.items():
        if entry.source != "sec_nport":
            continue
        name = f"{key.kind}:{key.venue}:{key.symbol}"
        try:
            results[name] = await collect_one(conn, client, key, entry.source_ref or key.symbol, clock)
        except (SecError, ProviderError, httpx.HTTPError, PermissionError) as exc:
            results[name] = f"failed: {getattr(exc, 'code', None) or type(exc).__name__}"
    return results
