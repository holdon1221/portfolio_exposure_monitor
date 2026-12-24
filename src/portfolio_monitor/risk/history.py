from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import httpx

from portfolio_monitor.adapters.common import AuthError, ParseError, ProviderError, RateLimitError, ReadOnlyClient, Spacing, \
    num, provider_code
from portfolio_monitor.adapters.kiwoom import KiwoomAdapter
from portfolio_monitor.adapters.okx import ORIGINS as OKX_ORIGINS, RATE_LIMIT_CODES
from portfolio_monitor.adapters.toss import CANDLES, TossAdapter
from portfolio_monitor.models import InstrumentKey, iso
from portfolio_monitor.risk.estimate import Series
from portfolio_monitor.storage.db import write_tx

FED = "https://www.federalreserve.gov"
H10 = "/releases/h10/hist/dat00_ko.htm"
H10_ROW = re.compile(r"<th[^>]*>\s*(\d{1,2})-([A-Z]{3})-(\d{2})\s*</th>\s*<td[^>]*>\s*([0-9.]+|ND)\s*</td>", re.I)
MONTHS = {m: i for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}
MAX_BODY = 8 * 1024 * 1024
SEOUL, NEW_YORK = ZoneInfo("Asia/Seoul"), ZoneInfo("America/New_York")
ZONES = {"US": NEW_YORK, "XKRX": SEOUL, "OKX": timezone.utc}
CURRENCY = {"US": "USD", "XKRX": "KRW"}
SETTLED = time(20, 30)
DAY_CLOSED = time(0, 10)
RELEASED = time(17, 0)
PUBLISH_GRACE = timedelta(hours=12)
PAGE = 200
MAX_PAGES = 12
FALLBACK_AFTER = 3
SAME_START = timedelta(days=7)
SHRUNK_FOR = timedelta(days=7)
FX_KEY = InstrumentKey("fx", "H10", "USDKRW")
BTC_USD, BTC_USDT = InstrumentKey("fx", "OKX", "BTC-USD"), InstrumentKey("fx", "OKX", "BTC-USDT")
OKX_INDEX = "/api/v5/market/history-index-candles"
OKX_MARK = "/api/v5/market/history-mark-price-candles"
OKX_SPOT = "/api/v5/market/history-candles"
OKX_UNKNOWN = "okx_51001"
OKX_PAGE = 100
OKX_MAX_PAGES = 30
CONVENTIONS = {("toss", "US"): "us_close_split_adjusted", ("kiwoom", "US"): "us_close_split_adjusted",
               ("toss", "XKRX"): "kr_krx_nxt_close_vendor_adjusted",
               ("kiwoom", "XKRX"): "kr_krx_nxt_close_vendor_adjusted", ("fed_h10", "H10"): "fed_h10_noon_rate",
               ("okx", "OKX"): "okx_utc_day_close"}


def closing(venue: str) -> time:
    return DAY_CLOSED if venue == "OKX" else SETTLED


def settled_day(venue: str, now: datetime) -> date:
    local = now.astimezone(ZONES[venue])
    day = local.date() if local.time() >= closing(venue) else local.date() - timedelta(days=1)
    return day if venue == "OKX" else day - timedelta(days=max(0, day.weekday() - 4))


def covered_day(venue: str, last: date, bars: dict[date, str], now: datetime) -> date:
    settled = datetime.combine(last, closing(venue), ZONES[venue])
    return last if last in bars or not bars or now - settled >= PUBLISH_GRACE else max(bars)


def released_day(now: datetime) -> date:
    local = now.astimezone(NEW_YORK)
    monday = local.date() - timedelta(days=local.weekday())
    if local.date() == monday and local.time() < RELEASED:
        monday -= timedelta(days=7)
    return monday - timedelta(days=3)


def history_floor(now: datetime) -> date:
    return (now.date().replace(day=1) - timedelta(days=62 * 31)).replace(day=1)


def _close(value) -> str:
    price = num(value, "close")
    if price <= 0:
        raise ParseError("bad_number")
    return format(price.normalize(), "f")


async def toss_bars(adapter: TossAdapter, key: InstrumentKey, floor: date | None) -> tuple[dict[date, str], date, bool]:
    bars, oldest, cursor = {}, None, None
    for _ in range(MAX_PAGES):
        params = {"symbol": key.symbol, "interval": "1d", "count": PAGE, "adjusted": "true"}
        body = (await adapter.get(CANDLES, params | ({"before": cursor} if cursor else {})))["result"]
        rows = body.get("candles") if isinstance(body, dict) else None
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ParseError("candles_shape")
        for row in rows:
            try:
                stamp = datetime.fromisoformat(row["timestamp"])
            except (KeyError, TypeError, ValueError):
                raise ParseError("bad_time") from None
            if stamp.tzinfo is None or row.get("currency") != CURRENCY[key.venue]:
                raise ParseError("unexpected_item")
            day = stamp.astimezone(SEOUL).date()
            oldest = min(oldest or day, day)
            if num(row.get("volume"), "volume") > 0:
                bars[day] = _close(row.get("closePrice"))
        following = body.get("nextBefore")
        if following is not None and (not isinstance(following, str) or following == cursor):
            raise ParseError("bad_cursor")
        if not following or floor is None or oldest is not None and oldest <= floor:
            break
        cursor = following
    else:
        raise ParseError("too_many_pages")
    if oldest is None:
        raise ProviderError("no_history")
    return bars, oldest, not following


async def kiwoom_bars(adapter: KiwoomAdapter, key: InstrumentKey, floor: date | None,
                      last: date) -> tuple[dict[date, str], date, bool]:
    rows, reached = await adapter.daily_bars(key.symbol, key.venue, last, floor)
    bars = {day: _close(close) for day, close, volume in rows if volume > 0}
    if not rows:
        raise ProviderError("no_history")
    return bars, min(day for day, _, _ in rows), reached


class OkxCandles:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        self.http = ReadOnlyClient(OKX_ORIGINS[0], {("GET", p, None) for p in (OKX_INDEX, OKX_MARK, OKX_SPOT)},
                                   OKX_ORIGINS, transport=transport)
        self.spacing = Spacing(0.25)

    async def _page(self, path: str, params: dict) -> list:
        await self.spacing.wait()
        try:
            body = (await self.http.request("GET", path, params=params)).json()
        except ValueError:
            raise ParseError("invalid_json") from None
        if not isinstance(body, dict):
            raise ParseError("candles_shape")
        if str(body.get("code")) != "0":
            code = provider_code("okx", body.get("code"))
            raise (RateLimitError if str(body.get("code")) in RATE_LIMIT_CODES else ProviderError)(code)
        rows = body.get("data")
        if not isinstance(rows, list) or not all(isinstance(r, list) and len(r) >= 6 for r in rows):
            raise ParseError("candles_shape")
        return rows

    async def bars(self, key: InstrumentKey, floor: date | None) -> tuple[dict[date, str], date, bool]:
        path = OKX_INDEX if key == BTC_USD else OKX_MARK if key.symbol.endswith("-SWAP") else OKX_SPOT
        params = {"instId": key.symbol, "bar": "1Dutc", "limit": str(OKX_PAGE)}
        bars, oldest = {}, None
        for _ in range(OKX_MAX_PAGES):
            rows = await self._page(path, params)
            for row in rows:
                if not str(row[0]).isdigit() or int(row[0]) % 86_400_000:
                    raise ParseError("bad_time")
                day = datetime.fromtimestamp(int(row[0]) / 1000, timezone.utc).date() + timedelta(days=1)
                if oldest is not None and day >= oldest:
                    raise ParseError("bad_cursor")
                oldest = day
                if str(row[-1]) == "1" and (path != OKX_SPOT or num(row[5], "volume") > 0):
                    bars[day] = _close(row[4])
            if len(rows) < OKX_PAGE or floor is None or oldest <= floor:
                break
            params["after"] = str(rows[-1][0])
        else:
            raise ParseError("too_many_pages")
        if oldest is None:
            raise ProviderError("no_history")
        return bars, oldest, len(rows) < OKX_PAGE

    async def aclose(self) -> None:
        await self.http.aclose()


class FedRates:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        self.http = ReadOnlyClient(FED, {("GET", H10, None)}, (FED,), timeout=60, transport=transport)

    async def won(self, floor: date) -> tuple[dict[date, str], date]:
        try:
            text = (await self.http.get_limited(H10, MAX_BODY)).decode("utf-8", "replace")
        except httpx.HTTPError as exc:
            raise ProviderError(f"transport_{type(exc).__name__}") from None
        rates, last = {}, None
        for d, month, year, value in H10_ROW.findall(text):
            try:
                day = date(2000 + int(year), MONTHS[month.upper()], int(d))
                rate = None if value.upper() == "ND" else Decimal(value)
            except (KeyError, ValueError, InvalidOperation):
                raise ParseError("h10_row") from None
            last = max(last or day, day)
            if rate is not None and day >= floor:
                if not 500 <= rate <= 5000:
                    raise ParseError("h10_rate")
                rates[day] = format(rate.normalize(), "f")
        if last is None or len(rates) < 1000:
            raise ParseError("h10_short")
        return rates, last

    async def aclose(self) -> None:
        await self.http.aclose()


def series_rows(conn: sqlite3.Connection) -> dict[InstrumentKey, sqlite3.Row]:
    return {InstrumentKey(r["kind"], r["venue"], r["symbol"]): r for r in conn.execute("SELECT * FROM risk_series")}


def load_series(conn: sqlite3.Connection, row: sqlite3.Row) -> Series:
    closes = {date.fromisoformat(r["day"]): r["close"] for r in conn.execute(
        "SELECT day, close FROM risk_prices WHERE series_id = ? ORDER BY day", (row["series_id"],))}
    return Series(row["provider"], row["convention"], closes, bool(row["start_reached"]),
                  date.fromisoformat(row["covered_through"]))


def record_failure(conn: sqlite3.Connection, key: InstrumentKey, code: str, now: datetime) -> None:
    with write_tx(conn):
        conn.execute("""INSERT INTO risk_series (kind, venue, symbol, attempted_at, failures, error)
                        VALUES (?, ?, ?, ?, 1, ?) ON CONFLICT (kind, venue, symbol) DO UPDATE SET
                        attempted_at = excluded.attempted_at, failures = failures + 1, error = excluded.error""",
                     (key.kind, key.venue, key.symbol, iso(now), code))


def store(conn: sqlite3.Connection, key: InstrumentKey, provider: str, bars: dict[date, str], covered: date,
          start_reached: bool, replace: bool, now: datetime) -> bool:
    with write_tx(conn):
        conn.execute("""INSERT INTO risk_series (kind, venue, symbol, attempted_at) VALUES (?, ?, ?, ?)
                        ON CONFLICT (kind, venue, symbol) DO NOTHING""", (key.kind, key.venue, key.symbol, iso(now)))
        row = conn.execute("SELECT * FROM risk_series WHERE kind = ? AND venue = ? AND symbol = ?",
                           (key.kind, key.venue, key.symbol)).fetchone()
        stored = dict(conn.execute("SELECT day, close FROM risk_prices WHERE series_id = ?",
                                   (row["series_id"],)).fetchall())
        fresh = {day.isoformat(): close for day, close in bars.items()}
        gone = stored.keys() - fresh.keys() if replace else ()
        changed = {day: close for day, close in fresh.items() if stored.get(day) != close}
        conn.executemany("DELETE FROM risk_prices WHERE series_id = ? AND day = ?",
                         [(row["series_id"], day) for day in gone])
        conn.executemany("""INSERT INTO risk_prices (series_id, day, close) VALUES (?, ?, ?)
                            ON CONFLICT (series_id, day) DO UPDATE SET close = excluded.close""",
                         [(row["series_id"], day, close) for day, close in changed.items()])
        moved = bool(gone or changed or row["provider"] != provider)
        conn.execute("""UPDATE risk_series SET provider = ?, convention = ?, start_reached = ?, covered_through = ?,
                          changed_at = COALESCE(?, changed_at), attempted_at = ?, failures = 0, error = NULL
                        WHERE series_id = ?""",
                     (provider, CONVENTIONS[provider, key.venue],
                      int(start_reached or not replace and row["start_reached"]), covered.isoformat(),
                      iso(now) if moved else None, iso(now), row["series_id"]))
    return moved


class PriceHistory:
    def __init__(self, conn: sqlite3.Connection, toss: TossAdapter | None, kiwoom: KiwoomAdapter | None,
                 fed: FedRates, okx: OkxCandles):
        self.conn, self.toss, self.kiwoom, self.fed, self.okx = conn, toss, kiwoom, fed, okx
        self.down: dict[str, ProviderError] = {}
        self.limited_runs = 0
        self.shrunk: dict[InstrumentKey, dict[str, tuple[date, datetime]]] = {}

    def begin(self) -> None:
        self.limited_runs = self.limited_runs + 1 if isinstance(self.down.get("toss"), RateLimitError) else 0
        self.down = {}

    def _restarted(self, key: InstrumentKey, provider: str, start: date, now: datetime) -> bool:
        seen = self.shrunk.setdefault(key, {})
        first, since = seen.get(provider, (start, now))
        if abs(start - first) > SAME_START:
            first, since = start, now
        seen[provider] = first, since
        return now - since >= SHRUNK_FOR or any(abs(start - other) <= SAME_START
                                                for name, (other, _) in seen.items() if name != provider)

    async def _bars(self, provider: str, key: InstrumentKey, floor: date | None, last: date):
        if provider in self.down:
            raise self.down[provider]
        try:
            if provider == "okx":
                bars, oldest, reached = await self.okx.bars(key, floor)
            elif provider == "toss":
                bars, oldest, reached = await toss_bars(self.toss, key, floor)
            else:
                bars, oldest, reached = await kiwoom_bars(self.kiwoom, key, floor, last)
        except httpx.HTTPError as exc:
            failure = ProviderError(f"transport_{type(exc).__name__}")
            if provider == "okx":
                self.down[provider] = failure
            raise failure from None
        except (AuthError, RateLimitError) as exc:
            self.down[provider] = exc
            raise
        return {day: close for day, close in bars.items() if day <= last}, oldest, reached

    async def _refresh(self, provider: str, key: InstrumentKey, row: sqlite3.Row | None, last: date,
                       now: datetime) -> bool:
        stored = load_series(self.conn, row) if row and row["covered_through"] else None
        if stored and stored.days and stored.provider == provider:
            bars, oldest, _ = await self._bars(provider, key, None, last)
            tail = {day: close for day, close in stored.closes.items() if day >= oldest}
            newest = stored.days[-1]
            if newest >= oldest and tail == {day: close for day, close in bars.items() if day <= newest}:
                return store(self.conn, key, provider, bars, covered_day(key.venue, last, bars, now), False, False,
                             now)
        bars, oldest, reached = await self._bars(provider, key, history_floor(now), last)
        if stored and stored.days and (
                not bars or min(bars) > max(stored.days[0], history_floor(now)) + SAME_START
                and not self._restarted(key, provider, min(bars), now)):
            raise ProviderError("history_shrunk")
        return store(self.conn, key, provider, bars, covered_day(key.venue, last, bars, now), reached, True, now)

    async def refresh(self, key: InstrumentKey, row: sqlite3.Row | None, now: datetime) -> bool:
        last, failure, down = settled_day(key.venue, now), None, self.down.get("toss")
        failures = (row["failures"] if row else 0) + 1
        order = [("toss", self.toss), ("kiwoom", self.kiwoom)]
        if row and row["provider"] == "kiwoom" and last.weekday() != 4:
            order.reverse()
        if key.venue == "OKX":
            order = [("okx", self.okx)]
        for provider, adapter in order:
            if adapter is None:
                continue
            if failure is not None and failure.code not in ("toss_stock-not-found", "no_history", "http_404") \
                    and failures < FALLBACK_AFTER and not self._limited() and not (row and row["provider"] == provider):
                break
            try:
                moved = await self._refresh(provider, key, row, last, now)
                self.shrunk.pop(key, None)
                return moved
            except ProviderError as exc:
                failure = failure or exc
        code = failure.code if failure else "no_provider"
        if failure is None or failure is not down or not isinstance(down, RateLimitError):
            record_failure(self.conn, key, code, now)
        raise failure or ProviderError(code)

    def _limited(self) -> bool:
        return isinstance(self.down.get("toss"), RateLimitError) and self.limited_runs >= FALLBACK_AFTER - 1

    async def refresh_rates(self, now: datetime) -> bool:
        try:
            rates, last = await self.fed.won(history_floor(now))
        except ProviderError as exc:
            record_failure(self.conn, FX_KEY, exc.code, now)
            raise
        return store(self.conn, FX_KEY, "fed_h10", rates, last, False, True, now)
