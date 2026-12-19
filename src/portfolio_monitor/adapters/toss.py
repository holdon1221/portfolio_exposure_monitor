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
    Spacing,
    num,
    opt_num,
    prune,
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
ALLOW = {("POST", TOKEN, None), ("GET", ACCOUNTS, None), ("GET", HOLDINGS, None), ("GET", BUYING_POWER, None)}
TOKEN_MARGIN = timedelta(seconds=60)
OAUTH_ERRORS = {"invalid_request", "invalid_client", "invalid_grant", "unauthorized_client",
                "unsupported_grant_type", "access_denied"}
SYMBOL_RE = re.compile(r"[A-Za-z0-9.\-]{1,20}")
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


class TossAdapter:
    provider = "toss"

    def __init__(self, account_id: str, creds: dict, transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], datetime] = utc_now, nav_confirmed: bool = False):
        self.account_id = account_id
        self._client_id = creds["client_id"]
        self._client_secret = creds["client_secret"]
        seq = creds.get("account_seq")
        self._account_seq = None if seq is None else int(seq)
        self.client = ReadOnlyClient(ORIGINS[0], ALLOW, ORIGINS, transport=transport)
        self.clock = clock
        self.nav_confirmed = nav_confirmed
        self.account_spacing = Spacing(1.1)
        self.spacing = Spacing(0.25)
        self._token: str | None = None
        self._token_expires: datetime | None = None

    async def _issue_token(self) -> str:
        body = urlencode({"grant_type": "client_credentials", "client_id": self._client_id,
                          "client_secret": self._client_secret}).encode()
        try:
            response = await self.client.request(
                "POST", TOKEN, content=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
        except ProviderError as exc:
            if exc.code == "http_400":
                raise AuthError("toss_token_rejected") from None
            raise
        try:
            payload = response.json()
        except ValueError:
            raise ParseError("invalid_json") from None
        if not isinstance(payload, dict):
            raise ParseError("unexpected_shape")
        if "error" in payload:
            error = payload["error"]
            raise AuthError(f"toss_{error}" if error in OAUTH_ERRORS else "toss_token_rejected")
        token = payload.get("access_token")
        expires_in = payload.get("expires_in")
        if not isinstance(token, str) or not token or not isinstance(expires_in, int) or expires_in <= 0:
            raise ParseError("unexpected_shape")
        self._token = token
        self._token_expires = self.clock() + timedelta(seconds=expires_in)
        return token

    async def _bearer(self) -> str:
        if self._token and self._token_expires and self.clock() < self._token_expires - TOKEN_MARGIN:
            return self._token
        return await self._issue_token()

    async def _get(self, path: str, params: dict | None = None, account_seq: int | None = None):
        for attempt in (0, 1):
            headers = {"Authorization": f"Bearer {await self._bearer()}"}
            if account_seq is not None:
                headers["X-Tossinvest-Account"] = str(account_seq)
            await (self.account_spacing if path == ACCOUNTS else self.spacing).wait()
            try:
                response = await self.client.request("GET", path, params=params, headers=headers)
            except AuthError as exc:
                if attempt == 0 and exc.code == "http_401":
                    self._token = None
                    continue
                raise
            break
        try:
            body = response.json()
        except ValueError:
            raise ParseError("invalid_json") from None
        if not isinstance(body, dict) or "result" not in body:
            raise ParseError("unexpected_shape")
        return body

    def _select(self, accounts) -> int:
        if not isinstance(accounts, list) or not all(isinstance(a, dict) for a in accounts):
            raise ParseError("unexpected_shape")
        seqs = {a.get("accountSeq"): a.get("accountType") for a in accounts}
        if self._account_seq is not None:
            if self._account_seq not in seqs:
                raise ProviderError("account_not_found")
            return self._account_seq
        brokerage = [s for s, t in seqs.items() if t == "BROKERAGE"]
        if len(brokerage) != 1:
            raise ProviderError("account_ambiguous")
        return brokerage[0]

    async def fetch(self, requested_at: datetime) -> AccountFetch:
        accounts = await self._get(ACCOUNTS)
        seq = self._select(accounts["result"])
        holdings = await self._get(HOLDINGS, account_seq=seq)
        bp_krw = await self._get(BUYING_POWER, {"currency": "KRW"}, account_seq=seq)
        bp_usd = await self._get(BUYING_POWER, {"currency": "USD"}, account_seq=seq)
        received_at = self.clock()
        raws = [RawResponse(path, prune(body, RAW_KEEP, RAW_NUMERIC)) for path, body in (
            (ACCOUNTS, accounts), (HOLDINGS, holdings), (BUYING_POWER, bp_krw), (BUYING_POWER, bp_usd))]
        account_type = next(a.get("accountType") for a in accounts["result"] if a.get("accountSeq") == seq)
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
