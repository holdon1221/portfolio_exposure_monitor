from __future__ import annotations

import json
import os
import re
import sqlite3
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation

import httpx

from portfolio_monitor.adapters.common import ProviderError, ReadOnlyClient, Spacing
from portfolio_monitor.etf.rebalance import sessions_at
from portfolio_monitor.etf.versions import Holding, Parsed, store_version
from portfolio_monitor.models import InstrumentKey

USER_AGENT_ENV = "PEM_SEC_USER_AGENT"
WWW = "https://www.sec.gov"
TICKERS_PATH = "/files/company_tickers_mf.json"
BROWSE_PATH = "/cgi-bin/browse-edgar"
ARCHIVE_RE = re.compile(r"/Archives/edgar/data/\d{1,10}/\d{18}/primary_doc\.xml")
USER_AGENT_RE = re.compile(r"[ -~]{3,150}@[A-Za-z0-9.-]+\.[A-Za-z]{2,}[ -~]{0,50}")
SERIES_RE = re.compile(r"S\d{9}")
TICKER_RE = re.compile(r"[A-Z][A-Z0-9.\-]{0,9}")
ACCESSION_RE = re.compile(r"\d{10}-\d{2}-\d{6}")
MAX_DOCUMENT = 64 * 1024 * 1024
MAX_HOLDINGS = 50000
MIN_INTERVAL = 0.25
ATOM = "{http://www.w3.org/2005/Atom}"
CASH_CATEGORIES = ("STIV",)
DERIVATIVE_CATEGORIES = ("DCO", "DCR", "DE", "DFE", "DIR", "DO")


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
                                         ("GET", ARCHIVE_RE, None)}, (WWW,), timeout=60, transport=transport)
        self.spacing = Spacing(MIN_INTERVAL)
        self._series: dict[str, str] | None = None

    async def _get(self, path: str, params: dict | None = None) -> bytes:
        await self.spacing.wait()
        response = await self.http.request("GET", path, params=params,
                                           headers={"User-Agent": self.agent})
        if len(response.content) > MAX_DOCUMENT:
            raise ProviderError("too_large", f"{path} exceeds the size limit")
        return response.content

    async def series_for(self, ticker: str) -> str | None:
        if self._series is None:
            data = json.loads(await self._get(TICKERS_PATH))
            fields = data["fields"]
            symbol, series = fields.index("symbol"), fields.index("seriesId")
            self._series = {str(row[symbol]).upper(): str(row[series]) for row in data["data"]
                            if row[series] and SERIES_RE.fullmatch(str(row[series]))}
        return self._series.get(ticker.upper())

    async def latest_filing(self, series: str) -> Filing | None:
        if not SERIES_RE.fullmatch(series):
            raise SecError("invalid series id")
        body = await self._get(BROWSE_PATH, {"action": "getcompany", "CIK": series, "type": "NPORT-P",
                                             "dateb": "", "owner": "include", "count": "10", "output": "atom"})
        return parse_filing_feed(body)

    async def document(self, filing: Filing) -> bytes:
        return await self._get(document_url(filing).removeprefix(WWW))

    async def aclose(self) -> None:
        await self.http.aclose()


def _safe_xml(body: bytes) -> ET.Element:
    if len(body) > MAX_DOCUMENT:
        raise SecError("document too large")
    if b"<!DOCTYPE" in body[:4096] or b"<!ENTITY" in body:
        raise SecError("document type declarations are not accepted")
    try:
        return ET.fromstring(body)
    except ET.ParseError as exc:
        raise SecError(f"malformed XML: {exc}") from None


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
    if info is None:
        return None
    total = None
    for node in info.iter():
        if _local(node.tag) == "notionalAmt" and node.text:
            amount = _number(node.text.strip())
            total = amount if total is None else total + amount
    if total is None:
        return None
    return -abs(total) if (_find_text(info, "payOffProf") or "").lower() == "short" else total


def _find_text(node: ET.Element, name: str) -> str | None:
    found = _find(node, name)
    return found.text.strip() if found is not None and found.text else None


def parse_nport(body: bytes) -> tuple[str, Parsed]:
    root = _safe_xml(body)
    gen, fund = _find(root, "genInfo"), _find(root, "fundInfo")
    if gen is None or fund is None:
        raise SecError("not an N-PORT document")
    series = _text(gen, "seriesId")
    period = _text(gen, "repPdDate")
    net_assets = _number(_text(fund, "netAssets"))
    if not series or not SERIES_RE.fullmatch(series) or not period or not net_assets or net_assets <= 0:
        raise SecError("N-PORT header lacks series, period or net assets")
    try:
        as_of = date.fromisoformat(period)
    except ValueError:
        raise SecError("invalid reporting period date") from None
    merged: dict[str, dict] = {}
    items = [n for n in root.iter() if _local(n.tag) == "invstOrSec"]
    if len(items) > MAX_HOLDINGS:
        raise SecError("too many holdings")
    for item in items:
        category = _text(item, "assetCat") or ""
        derivative = _child(item, "derivativeInfo") is not None or category in DERIVATIVE_CATEGORIES
        value = _number(_text(item, "valUSD")) or Decimal(0)
        short = (_text(item, "payoffProfile") or "").lower() == "short"
        if short and value > 0:
            value = -value
        balance = _number(_text(item, "balance"))
        key = _identifier(item, "isin") or _text(item, "cusip") or (_text(item, "name") or "unnamed")[:60]
        ticker = (_identifier(item, "ticker") or "").upper()
        instrument = None
        if not derivative and category in ("EC", "EP") and _text(item, "invCountry") == "US" \
                and TICKER_RE.fullmatch(ticker):
            instrument = InstrumentKey("stock", "US", ticker)
        kind = "derivative" if derivative else "cash" if category in CASH_CATEGORIES else \
            "security" if instrument is not None or category in ("EC", "EP", "DBT", "ABS-O", "ABS-MBS") else "other"
        row = merged.setdefault(key, {"kind": kind, "instrument": instrument, "value": Decimal(0), "notional": None,
                                      "quantity": Decimal(0) if (instrument and _text(item, "units") == "NS") else None,
                                      "name": (_text(item, "name") or "")[:200] or None})
        row["value"] += value
        notional = _notional(item) if derivative else None
        if notional is not None:
            row["notional"] = (row["notional"] or Decimal(0)) + notional
        if row["quantity"] is not None and balance is not None:
            row["quantity"] += -abs(balance) if short else balance
    holdings = []
    for key, row in sorted(merged.items()):
        quantity = row["quantity"] if row["quantity"] else None
        price = abs(row["value"] / quantity) if quantity else None
        holdings.append(Holding(key, row["kind"], row["instrument"], quantity, None, row["value"], row["notional"],
                                price, "USD" if price is not None else None, None, row["name"]))
    return series, Parsed(as_of, "issuer_full", holdings, net_assets, None, None, "USD")


def published(filing: Filing) -> datetime:
    return datetime.combine(filing.filed, time(0), timezone.utc)


def document_url(filing: Filing) -> str:
    return f"{WWW}/Archives/edgar/data/{int(filing.cik)}/{filing.accession.replace('-', '')}/primary_doc.xml"


async def collect(conn: sqlite3.Connection, client: SecClient, registry: dict, now: datetime) -> dict[str, str]:
    results = {}
    for key, entry in registry.items():
        if entry.source != "sec_nport":
            continue
        name = f"{key.kind}:{key.venue}:{key.symbol}"
        ticker = entry.source_ref or key.symbol
        series = await client.series_for(ticker)
        filing = await client.latest_filing(series) if series else None
        if filing is None:
            results[name] = "not_found"
            continue
        url = document_url(filing)
        if conn.execute("SELECT 1 FROM etf_versions WHERE source_url = ?", (url,)).fetchone():
            results[name] = "unchanged"
            continue
        found, parsed = parse_nport(await client.document(filing))
        if found != series:
            raise SecError("filing belongs to a different series")
        parsed.published_at = published(filing)
        results[name] = store_version(conn, key, parsed, url, now, sessions_at(conn, "US", now), now)[1]
    return results
