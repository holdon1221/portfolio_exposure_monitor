from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

import httpx

from portfolio_monitor.adapters.common import ParseError, ProviderError, ReadOnlyClient, Spacing, num, provider_code
from portfolio_monitor.adapters.toss import CALENDARS, EXCHANGE_RATE, PRICES, SECTORS, STOCKS, STOCKS_ALL, TossAdapter
from portfolio_monitor.models import InstrumentKey, utc_now

MAX_SYMBOLS = 200
KR_SYMBOL_RE = re.compile(r"[0-9][0-9A-Z]{5}")
US_SYMBOL_RE = re.compile(r"[A-Z][A-Z0-9.\-]{0,11}")
OKX_ORIGINS = ("https://www.okx.com", "https://my.okx.com", "https://app.okx.com")
OKX_TICKERS = "/api/v5/market/tickers"
UPBIT_ORIGIN = "https://api.upbit.com"
UPBIT_TICKER = "/v1/ticker"
CRYPTO_QUOTES = frozenset({"USDT"})


@dataclass(frozen=True)
class Entry:
    price: Decimal
    currency: str
    quote_time: datetime | None


@dataclass
class Batch:
    kind: str
    source: str
    received_at: datetime
    entries: dict[str, Entry] = field(default_factory=dict)


@dataclass(frozen=True)
class Session:
    start: datetime
    end: datetime


def key_string(key: InstrumentKey) -> str:
    return f"{key.kind}:{key.venue}:{key.symbol}"


def _time(value) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise ParseError("bad_time") from None
    if parsed.tzinfo is None:
        raise ParseError("bad_time")
    return parsed.astimezone(timezone.utc)


def _millis(value) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool) or not str(value).isdigit():
        raise ParseError("bad_time")
    try:
        return datetime.fromtimestamp(int(str(value)) / 1000, timezone.utc)
    except (ValueError, OverflowError, OSError):
        raise ParseError("bad_time") from None


VENUE_CURRENCY = {"XKRX": "KRW", "US": "USD"}


async def toss_prices(adapter: TossAdapter, keys: list[InstrumentKey]) -> Batch:
    batch = Batch("price", "toss", adapter.clock())
    groups = {"XKRX": [k.symbol for k in keys if k.venue == "XKRX" and KR_SYMBOL_RE.fullmatch(k.symbol)],
              "US": [k.symbol for k in keys if k.venue == "US" and US_SYMBOL_RE.fullmatch(k.symbol)]}
    for venue, symbols in groups.items():
        unique = sorted(set(symbols))
        for start in range(0, len(unique), MAX_SYMBOLS):
            chunk = unique[start:start + MAX_SYMBOLS]
            body = await adapter.get(PRICES, {"symbols": ",".join(chunk)})
            rows = body["result"]
            if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
                raise ParseError("unexpected_shape")
            for row in rows:
                symbol = row.get("symbol")
                if symbol not in chunk or row.get("currency") != VENUE_CURRENCY[venue]:
                    raise ParseError("unexpected_item")
                price = num(row.get("lastPrice"), "lastPrice")
                if price <= 0:
                    raise ParseError("bad_number")
                batch.entries[key_string(InstrumentKey("stock", venue, symbol))] = Entry(
                    price, row["currency"], _time(row.get("timestamp")))
    batch.received_at = adapter.clock()
    return batch


async def toss_usd_krw(adapter: TossAdapter) -> Batch:
    body = await adapter.get(EXCHANGE_RATE, {"baseCurrency": "USD", "quoteCurrency": "KRW"})
    row = body["result"]
    if not isinstance(row, dict) or row.get("baseCurrency") != "USD" or row.get("quoteCurrency") != "KRW":
        raise ParseError("unexpected_shape")
    rate = num(row.get("midRate"), "midRate")
    if rate <= 0:
        raise ParseError("bad_number")
    batch = Batch("fx", "toss", adapter.clock())
    batch.entries["USD"] = Entry(rate, "KRW", _time(row.get("validFrom")))
    return batch


async def toss_sessions(adapter: TossAdapter, market: str) -> list[Session]:
    body = await adapter.get(CALENDARS[market])
    result = body["result"]
    if not isinstance(result, dict):
        raise ParseError("unexpected_shape")
    sessions = []
    for day in ("previousBusinessDay", "today", "nextBusinessDay"):
        info = result.get(day)
        if not isinstance(info, dict):
            raise ParseError("unexpected_shape")
        holder = info.get("integrated") if market == "KR" else info
        if holder is not None and not isinstance(holder, dict):
            raise ParseError("bad_session")
        regular = holder.get("regularMarket") if holder is not None else None
        if regular is None:
            continue
        if not isinstance(regular, dict):
            raise ParseError("bad_session")
        start, end = _time(regular.get("startTime")), _time(regular.get("endTime"))
        if start is None or end is None or end <= start:
            raise ParseError("bad_session")
        sessions.append(Session(start, end))
    return sessions


class PublicFeeds:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], datetime] = utc_now):
        self.okx = ReadOnlyClient(OKX_ORIGINS[0], {("GET", OKX_TICKERS, None)}, OKX_ORIGINS, transport=transport)
        self.upbit = ReadOnlyClient(UPBIT_ORIGIN, {("GET", UPBIT_TICKER, None)}, (UPBIT_ORIGIN,),
                                    transport=transport)
        self.okx_spacing, self.upbit_spacing = Spacing(0.15), Spacing(0.2)
        self.clock = clock

    @staticmethod
    def _json(response: httpx.Response):
        try:
            return json.loads(response.text, parse_float=Decimal)
        except ValueError:
            raise ParseError("invalid_json") from None

    async def okx_spot(self) -> Batch:
        await self.okx_spacing.wait()
        body = self._json(await self.okx.request("GET", OKX_TICKERS, params={"instType": "SPOT"}))
        if not isinstance(body, dict):
            raise ParseError("unexpected_shape")
        if str(body.get("code")) != "0":
            raise ProviderError(provider_code("okx", body.get("code")))
        rows = body.get("data")
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ParseError("unexpected_shape")
        batch = Batch("price", "okx", self.clock())
        for row in rows:
            parts = str(row.get("instId", "")).split("-")
            if len(parts) != 2 or parts[1] not in CRYPTO_QUOTES or row.get("last") in (None, ""):
                continue
            price = num(row["last"], "last")
            if price > 0:
                batch.entries[key_string(InstrumentKey("asset", "CRYPTO", parts[0]))] = Entry(
                    price, parts[1], _millis(row.get("ts")))
        return batch

    async def upbit_usdt_krw(self) -> Batch:
        await self.upbit_spacing.wait()
        body = self._json(await self.upbit.request("GET", UPBIT_TICKER, params={"markets": "KRW-USDT"}))
        if not isinstance(body, list) or len(body) != 1 or not isinstance(body[0], dict) \
                or body[0].get("market") != "KRW-USDT":
            raise ParseError("unexpected_shape")
        price = num(body[0].get("trade_price"), "trade_price")
        if price <= 0:
            raise ParseError("bad_number")
        batch = Batch("fx", "upbit", self.clock())
        batch.entries["USDT"] = Entry(price, "KRW", _millis(body[0].get("trade_timestamp")))
        return batch

    async def aclose(self) -> None:
        await self.okx.aclose()
        await self.upbit.aclose()


async def toss_sectors(adapter: TossAdapter, markets=("KR", "US")) -> tuple[dict, dict]:
    body = await adapter.get(SECTORS)
    rows = body["result"].get("sectors") if isinstance(body["result"], dict) else None
    if not isinstance(rows, list):
        raise ParseError("sectors_shape")
    sectors = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ParseError("sector_row")
        sid, name, parent = row.get("sectorId"), row.get("name"), row.get("parentSectorId")
        if "parentSectorId" not in row or not isinstance(sid, str) or not sid.isdigit() or not isinstance(name, str) \
                or not name.strip() \
                or not (parent is None or isinstance(parent, str)):
            raise ParseError("sector_row")
        if sid in sectors:
            raise ParseError("sector_duplicate")
        sectors[sid] = (name, parent)
    for sid in sectors:
        seen, current = set(), sid
        while current is not None:
            if current in seen or current not in sectors:
                raise ParseError("sector_hierarchy")
            seen.add(current)
            current = sectors[current][1]
    members: dict[tuple[str, str], set[str]] = {}
    seen_markets: set[str] = set()
    for sid in sorted(sectors):
        for market in markets:
            result = (await adapter.get(f"{SECTORS}/{sid}/stocks", {"marketCountry": market}))["result"]
            stocks = result.get("stocks") if isinstance(result, dict) else None
            if not isinstance(stocks, list):
                raise ParseError("sector_stocks_shape")
            for stock in stocks:
                symbol = stock.get("symbol") if isinstance(stock, dict) else None
                pattern = KR_SYMBOL_RE if market == "KR" else US_SYMBOL_RE
                if not isinstance(symbol, str) or not pattern.fullmatch(symbol):
                    raise ParseError("sector_stock_row")
                members.setdefault((market, symbol), set()).add(sid)
                seen_markets.add(market)
    if not sectors or not members or seen_markets != set(markets):
        raise ParseError("sectors_empty")
    return sectors, members


LISTING_MARKETS = {"NYSE": "US", "NASDAQ": "US", "AMEX": "US", "KOSPI": "XKRX", "KOSDAQ": "XKRX"}
ISIN_RE = re.compile(r"[A-Z]{2}[A-Z0-9]{9}[0-9]")
MAX_LEVERAGE = Decimal(5)
ETF_TYPES = frozenset({"ETF", "FOREIGN_ETF", "ETN"})
LISTING_TYPES = ETF_TYPES | {"STOCK", "FOREIGN_STOCK", "DEPOSITARY_RECEIPT", "INFRASTRUCTURE_FUND", "REIT",
                             "STOCK_WARRANTS"}


async def toss_listings(adapter: TossAdapter) -> tuple[dict[str, tuple[str, str] | None],
                                                      dict[InstrumentKey, bool | None],
                                                      dict[InstrumentKey, InstrumentKey]]:
    issuers: dict[tuple[str, str], set[InstrumentKey]] = {}
    classes: dict[InstrumentKey, tuple[str, str]] = {}
    found: dict[str, tuple[str, str] | None] = {}
    funds: dict[InstrumentKey, bool | None] = {}
    for market, venue in LISTING_MARKETS.items():
        result = (await adapter.get(STOCKS_ALL, {"market": market, "status": "ACTIVE"}))["result"]
        rows = result if isinstance(result, list) else result.get("stocks") if isinstance(result, dict) else None
        if not isinstance(rows, list) or not rows:
            raise ParseError("listings_shape")
        pattern = KR_SYMBOL_RE if venue == "XKRX" else US_SYMBOL_RE
        for row in rows:
            if not isinstance(row, dict):
                raise ParseError("listing_row")
            symbol, isin = row.get("symbol"), row.get("isinCode")
            if not isinstance(symbol, str) or not pattern.fullmatch(symbol):
                raise ParseError("listing_symbol")
            security_type = row.get("securityType")
            if isinstance(security_type, str) and security_type in LISTING_TYPES:
                key = InstrumentKey("stock", venue, symbol)
                fund = security_type in ETF_TYPES
                if funds.setdefault(key, fund) != fund:
                    funds[key] = None
            if isinstance(isin, str) and ISIN_RE.fullmatch(isin):
                if security_type == "STOCK" and row.get("isCommonShare") is True:
                    issuers.setdefault((venue, isin[:8]), set()).add(InstrumentKey("stock", venue, symbol))
                elif security_type == "STOCK" and row.get("isCommonShare") is False:
                    classes[InstrumentKey("stock", venue, symbol)] = venue, isin[:8]
                if isin in found and found[isin] != (venue, symbol):
                    found[isin] = None
                elif isin not in found:
                    found[isin] = (venue, symbol)
    commons = {key: next(iter(issuers[issuer])) for key, issuer in classes.items()
               if len(issuers.get(issuer, ())) == 1}
    return found, funds, commons


async def toss_fund_info(adapter: TossAdapter,
                         keys: list[InstrumentKey]) -> dict[InstrumentKey, tuple[str, Decimal | None]]:
    out: dict[InstrumentKey, tuple[str, Decimal | None]] = {}
    by_symbol = {k.symbol: k for k in keys
                 if (KR_SYMBOL_RE if k.venue == "XKRX" else US_SYMBOL_RE).fullmatch(k.symbol)}
    symbols = sorted(by_symbol)
    for start in range(0, len(symbols), MAX_SYMBOLS):
        rows = (await adapter.get(STOCKS, {"symbols": ",".join(symbols[start:start + MAX_SYMBOLS])}))["result"]
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ParseError("stocks_shape")
        for row in rows:
            key, name = by_symbol.get(row.get("symbol")), row.get("name")
            if key is None or LISTING_MARKETS.get(row.get("market")) != key.venue \
                    or row.get("securityType") not in ETF_TYPES or not isinstance(name, str) or not name.strip():
                continue
            try:
                factor = num(row.get("leverageFactor"), "leverageFactor")
            except ParseError:
                factor = None
            out[key] = name.strip(), factor if factor and abs(factor) <= MAX_LEVERAGE else None
    return out


def sector_path(sectors: dict, sid: str) -> str | None:
    names, seen = [], set()
    while sid is not None:
        if sid in seen or sid not in sectors:
            return None
        seen.add(sid)
        names.append(sectors[sid][0])
        sid = sectors[sid][1]
    return "/".join(reversed(names))
