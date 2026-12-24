from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import urlencode

import httpx

from portfolio_monitor.adapters.common import (
    AuthError,
    ParseError,
    ProviderError,
    ReadOnlyClient,
    client_state,
    num,
    opt_num,
    prune,
    raise_for_status,
)
from portfolio_monitor.models import (
    AccountFetch,
    CashQuality,
    FetchStatus,
    InstrumentKey,
    NavQuality,
    Position,
    RawResponse,
    utc_now,
)

ORIGINS = ("https://openapi.tossinvest.com",)
TOKEN = "/oauth2/token"
ACCOUNTS = "/api/v1/accounts"
HOLDINGS = "/api/v1/holdings"
BUYING_POWER = "/api/v1/buying-power"
PRICES = "/api/v1/prices"
EXCHANGE_RATE = "/api/v1/exchange-rate"
CALENDARS = {"KR": "/api/v1/market-calendar/KR", "US": "/api/v1/market-calendar/US"}
SECTORS = "/api/v1/sectors"
STOCKS_ALL = "/api/v1/stocks/all"
STOCKS = "/api/v1/stocks"
CANDLES = "/api/v1/candles"
SECTOR_STOCKS_RE = re.compile(r"/api/v1/sectors/\d{1,10}/stocks")
ALLOW = {("POST", TOKEN, None), ("GET", SECTOR_STOCKS_RE, None)} | {
    ("GET", p, None) for p in (ACCOUNTS, HOLDINGS, BUYING_POWER, PRICES, EXCHANGE_RATE, SECTORS, STOCKS, STOCKS_ALL,
                               CANDLES, *CALENDARS.values())}
TOKEN_MARGIN = timedelta(seconds=60)
OAUTH_ERRORS = {"invalid_request", "invalid_client", "invalid_grant", "unauthorized_client",
                "unsupported_grant_type", "access_denied"}
SYMBOL_RE = re.compile(r"[A-Za-z0-9.\-]{1,20}")
ERROR_CODE_RE = re.compile(r"[a-z][a-z-]{0,39}")
ACCOUNT_TYPES = {"BROKERAGE", "OVERSEAS_DERIVATIVES", "PENSION_SAVINGS", "RESHORING_INVESTMENT"}
TOKEN_RETRY_CODES = {"expired-token", "token-revoked", "invalid-token"}
GROUP_INTERVALS = {"AUTH": 0.25, "ACCOUNT": 1.1, "ASSET": 0.25, "ORDER_INFO": 0.4, "MARKET_DATA": 0.08,
                   "MARKET_INFO": 0.4, "SECTOR": 0.25, "STOCK": 0.4, "STOCK_ALL": 1.1,
                   "MARKET_DATA_CHART": 0.2}
PATH_GROUP = {TOKEN: "AUTH", ACCOUNTS: "ACCOUNT", HOLDINGS: "ASSET", BUYING_POWER: "ORDER_INFO", PRICES: "MARKET_DATA",
              EXCHANGE_RATE: "MARKET_INFO", SECTORS: "SECTOR", STOCKS: "STOCK", STOCKS_ALL: "STOCK_ALL", CANDLES: "MARKET_DATA_CHART",
              **{p: "MARKET_INFO" for p in CALENDARS.values()}}
VENUES = {("KR", "KRW"): "XKRX", ("US", "USD"): "US"}
TOLERANCE = Decimal("0.01")
RAW_KEEP = frozenset({
    "result", "items", "symbol", "marketCountry", "currency", "quantity", "lastPrice", "averagePurchasePrice",
    "marketValue", "purchaseAmount", "amount", "amountAfterCost", "krw", "usd", "totalPurchaseAmount",
    "profitLoss", "rate", "rateAfterCost", "dailyProfitLoss", "cost", "commission", "tax", "cashBuyingPower",
    "accountType",
})
RAW_NUMERIC = frozenset({
    "quantity", "lastPrice", "averagePurchasePrice", "purchaseAmount", "amount", "amountAfterCost", "krw", "usd",
    "rate", "rateAfterCost", "commission", "tax", "cashBuyingPower",
})


def _error_code(response: httpx.Response) -> str | None:
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        return None
    code = error.get("code") if isinstance(error, dict) else error
    return code if isinstance(code, str) and ERROR_CODE_RE.fullmatch(code) else None


def _raise(response: httpx.Response) -> None:
    code = _error_code(response)
    try:
        raise_for_status(response)
    except ProviderError as exc:
        if code:
            exc.code = f"toss_{code}"
        raise


class TossAdapter:
    provider = "toss"

    def __init__(self, account_id: str, creds: dict, transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], datetime] = utc_now, nav_confirmed: bool = False):
        self.account_id = account_id
        self._client_id = creds["client_id"]
        self._client_secret = creds["client_secret"]
        seq = creds.get("account_seq")
        if seq is not None and (isinstance(seq, bool) or not isinstance(seq, (int, str))):
            raise ValueError("account_seq must be an integer")
        self._account_seq = None if seq is None else int(seq)
        self.client = ReadOnlyClient(ORIGINS[0], ALLOW, ORIGINS, transport=transport)
        self.clock = clock
        self.nav_confirmed = nav_confirmed
        self.state = client_state("toss", self._client_id, self._client_secret, GROUP_INTERVALS)

    async def _issue_token(self) -> str:
        body = urlencode({"grant_type": "client_credentials", "client_id": self._client_id,
                          "client_secret": self._client_secret}).encode()
        await self.state.spacing["AUTH"].wait()
        response = await self.client.request(
            "POST", TOKEN, content=body, headers={"Content-Type": "application/x-www-form-urlencoded"},
            check_status=False)
        try:
            payload = response.json()
        except ValueError:
            payload = None
        error = payload.get("error") if isinstance(payload, dict) else None
        if response.status_code in (400, 401, 403) or (response.status_code == 200 and error is not None):
            raise AuthError(f"toss_{error}" if error in OAUTH_ERRORS else "toss_token_rejected")
        _raise(response)
        if not isinstance(payload, dict):
            raise ParseError("unexpected_shape")
        token = payload.get("access_token")
        expires_in = payload.get("expires_in")
        if not isinstance(token, str) or not token or not isinstance(expires_in, int) or expires_in <= 0:
            raise ParseError("unexpected_shape")
        self.state.token = token
        self.state.expires = self.clock() + timedelta(seconds=expires_in)
        return token

    async def _bearer(self) -> str:
        async with self.state.lock():
            state = self.state
            if state.token and state.expires and self.clock() < state.expires - TOKEN_MARGIN:
                return state.token
            return await self._issue_token()

    async def get(self, path: str, params: dict | None = None, account_seq: int | None = None):
        for attempt in (0, 1):
            token = await self._bearer()
            headers = {"Authorization": f"Bearer {token}"}
            if account_seq is not None:
                headers["X-Tossinvest-Account"] = str(account_seq)
            group = "SECTOR" if SECTOR_STOCKS_RE.fullmatch(path) else PATH_GROUP[path]
            await self.state.spacing[group].wait()
            response = await self.client.request("GET", path, params=params, headers=headers, check_status=False)
            if response.status_code == 401:
                code = _error_code(response)
                if attempt == 0 and code in TOKEN_RETRY_CODES:
                    if self.state.token == token:
                        self.state.token = None
                    continue
            _raise(response)
            break
        try:
            body = response.json()
        except ValueError:
            raise ParseError("invalid_json") from None
        if not isinstance(body, dict) or "result" not in body:
            raise ParseError("unexpected_shape")
        return body

    def _select(self, accounts) -> tuple[int, str]:
        if not isinstance(accounts, list) or not all(isinstance(a, dict) for a in accounts):
            raise ParseError("unexpected_shape")
        seqs = {}
        for a in accounts:
            seq, kind = a.get("accountSeq"), a.get("accountType")
            if isinstance(seq, bool) or not isinstance(seq, int):
                raise ParseError("unexpected_account")
            if seq in seqs:
                raise ParseError("duplicate_account")
            seqs[seq] = kind if isinstance(kind, str) and kind in ACCOUNT_TYPES else "OTHER"
        if self._account_seq is not None:
            if self._account_seq not in seqs:
                raise ProviderError("account_not_found")
            return self._account_seq, seqs[self._account_seq]
        brokerage = [s for s, t in seqs.items() if t == "BROKERAGE"]
        if len(brokerage) != 1:
            raise ProviderError("account_ambiguous")
        return brokerage[0], "BROKERAGE"

    async def fetch(self, requested_at: datetime) -> AccountFetch:
        accounts = await self.get(ACCOUNTS)
        seq, account_type = self._select(accounts["result"])
        holdings = await self.get(HOLDINGS, account_seq=seq)
        bp_krw = await self.get(BUYING_POWER, {"currency": "KRW"}, account_seq=seq)
        bp_usd = await self.get(BUYING_POWER, {"currency": "USD"}, account_seq=seq)
        received_at = self.clock()
        raws = [RawResponse(path, prune(body, RAW_KEEP, RAW_NUMERIC)) for path, body in (
            (ACCOUNTS, accounts), (HOLDINGS, holdings), (BUYING_POWER, bp_krw), (BUYING_POWER, bp_usd))]
        return self._build(holdings["result"], bp_krw["result"], bp_usd["result"], account_type, raws,
                           requested_at, received_at)

    def _build(self, holdings, bp_krw, bp_usd, account_type, raws, requested_at, received_at) -> AccountFetch:
        if not isinstance(holdings, dict) or not isinstance(holdings.get("items"), list):
            raise ParseError("unexpected_shape")
        cash = {}
        for currency, bp in (("KRW", bp_krw), ("USD", bp_usd)):
            if not isinstance(bp, dict) or bp.get("currency") != currency:
                raise ParseError("unexpected_shape")
            cash[currency] = num(bp.get("cashBuyingPower"), "cashBuyingPower")
        positions = []
        sums = {"KRW": Decimal(0), "USD": Decimal(0)}
        for item in holdings["items"]:
            if not isinstance(item, dict):
                raise ParseError("unexpected_shape")
            symbol = item.get("symbol")
            venue = VENUES.get((item.get("marketCountry"), item.get("currency")))
            if not isinstance(symbol, str) or not SYMBOL_RE.fullmatch(symbol) or venue is None:
                raise ParseError("unexpected_item")
            value = num((item.get("marketValue") or {}).get("amount"), "marketValue.amount")
            sums[item["currency"]] += value
            positions.append(Position(
                position_key=f"{item['marketCountry']}:{symbol}",
                instrument=InstrumentKey("stock", venue, symbol),
                quantity=num(item.get("quantity"), "quantity"),
                currency=item["currency"],
                price=num(item.get("lastPrice"), "lastPrice"),
                market_value=value,
                upnl=opt_num((item.get("profitLoss") or {}).get("amount"), "profitLoss.amount"),
            ))
        keys = [p.position_key for p in positions]
        if len(keys) != len(set(keys)):
            raise ParseError("duplicate_item")
        overview = ((holdings.get("marketValue") or {}).get("amount")) or {}
        reported = {"KRW": num(overview.get("krw"), "marketValue.krw"),
                    "USD": opt_num(overview.get("usd"), "marketValue.usd") or Decimal(0)}
        checks = {f"holdings_sum_{c}": abs(sums[c] - reported[c]) <= TOLERANCE for c in sums}
        checks["account_type_brokerage"] = account_type == "BROKERAGE"
        nav_quality = NavQuality.PROXY if self.nav_confirmed and all(checks.values()) else NavQuality.INDETERMINATE
        return AccountFetch(
            account_id=self.account_id,
            status=FetchStatus.OK,
            requested_at=requested_at,
            received_at=received_at,
            cash=cash,
            cash_quality=CashQuality.PROXY,
            unsettled=None,
            nav_quality=nav_quality,
            positions=positions,
            raw=raws,
            detail={
                "reconciliation": checks,
                "nav_rule_confirmed": self.nav_confirmed,
                "account_type": account_type,
                "nav_rule": "KR/US stock holdings market value + KRW and USD cash buying power; no provider total, "
                            "unsettled amounts or non-stock products; PROXY only after G0a confirmation, never EXACT",
            },
        )

    async def aclose(self) -> None:
        await self.client.aclose()
