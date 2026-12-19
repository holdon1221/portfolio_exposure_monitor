from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlencode

import httpx

from portfolio_monitor.adapters.common import (
    AuthError,
    ParseError,
    ProviderError,
    RateLimitError,
    ReadOnlyClient,
    Spacing,
    redact,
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

BASE_URL = "https://www.okx.com"
BALANCE = "/api/v5/account/balance"
POSITIONS = "/api/v5/account/positions"
FUNDING = "/api/v5/asset/balances"
SAVINGS = "/api/v5/finance/savings/balance"
VALUATION = "/api/v5/asset/asset-valuation"
INSTRUMENTS = "/api/v5/public/instruments"
ALLOW = {("GET", p, None) for p in (BALANCE, POSITIONS, FUNDING, SAVINGS, VALUATION, INSTRUMENTS)}
RATE_LIMIT_CODES = {"50011", "50061"}
VALUATION_CCY = "USDT"
SPEC_TTL = timedelta(hours=24)
SPEC_FIELDS = ("ctVal", "ctMult", "ctValCcy", "ctType", "settleCcy", "uly", "instFamily")
REDACT_KEYS = frozenset({"uid", "mainUid", "acctId", "label", "ip", "apiKey"})
FIAT = frozenset({
    "USD", "EUR", "GBP", "KRW", "JPY", "AUD", "BRL", "TRY", "AED", "HKD", "SGD", "CHF", "CAD", "PLN", "ZAR",
    "MXN", "ARS", "IDR", "VND", "PHP", "THB", "INR", "CZK", "RON", "HUF", "SEK", "NOK", "DKK", "NZD", "UAH",
})


def _dec(value) -> Decimal | None:
    if value is None or value == "":
        return None
    return Decimal(value)


def _inst_family(inst_id: str) -> str:
    parts = inst_id.split("-")
    if len(parts) < 2:
        raise ParseError("bad_inst_id", inst_id)
    return "-".join(parts[:2])


class OkxAdapter:
    provider = "okx"

    def __init__(self, account_id: str, creds: dict, transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], datetime] = utc_now):
        self.account_id = account_id
        self._key = creds["api_key"]
        self._secret = creds["secret_key"].encode()
        self._passphrase = creds["passphrase"]
        self.client = ReadOnlyClient(creds.get("base_url", BASE_URL), ALLOW, transport=transport)
        self.spacing = Spacing(0.2)
        self.clock = clock
        self._specs: dict[str, dict] = {}
        self._spec_loaded: dict[tuple[str, str | None], datetime] = {}

    def sign(self, timestamp: str, method: str, request_path: str, body: str = "") -> str:
        digest = hmac.new(self._secret, f"{timestamp}{method}{request_path}{body}".encode(), hashlib.sha256).digest()
        return base64.b64encode(digest).decode()

    async def _get(self, path: str, params: dict | None = None, signed: bool = True) -> tuple[list, dict]:
        headers = {}
        if signed:
            query = urlencode(params) if params else ""
            request_path = f"{path}?{query}" if query else path
            now = self.clock().astimezone(timezone.utc)
            ts = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
            headers = {
                "OK-ACCESS-KEY": self._key,
                "OK-ACCESS-SIGN": self.sign(ts, "GET", request_path),
                "OK-ACCESS-TIMESTAMP": ts,
                "OK-ACCESS-PASSPHRASE": self._passphrase,
            }
        await self.spacing.wait()
        response = await self.client.request("GET", path, params=params, headers=headers)
        try:
            body = response.json()
        except ValueError:
            raise ParseError("invalid_json", path) from None
        code = str(body.get("code"))
        if code != "0":
            if code in RATE_LIMIT_CODES:
                raise RateLimitError(f"okx_{code}")
            if code.startswith("501"):
                raise AuthError(f"okx_{code}")
            raise ProviderError(f"okx_{code}")
        data = body.get("data")
        if not isinstance(data, list):
            raise ParseError("missing_data", path)
        return data, body

    async def _load_specs(self, inst_type: str, family: str | None) -> None:
        loaded = self._spec_loaded.get((inst_type, family))
        if loaded and self.clock() - loaded < SPEC_TTL:
            return
        params = {"instType": inst_type}
        if family:
            params["instFamily"] = family
        data, _ = await self._get(INSTRUMENTS, params, signed=False)
        for item in data:
            self._specs[item["instId"]] = {k: item.get(k) for k in SPEC_FIELDS}
        self._spec_loaded[(inst_type, family)] = self.clock()

    async def fetch(self, requested_at: datetime) -> AccountFetch:
        raws = []
        results = {}
        for name, path, params in (
            ("balance", BALANCE, None),
            ("positions", POSITIONS, None),
            ("funding", FUNDING, None),
            ("savings", SAVINGS, None),
            ("valuation", VALUATION, {"ccy": VALUATION_CCY}),
        ):
            data, body = await self._get(path, params)
            results[name] = data
            raws.append(RawResponse(path, redact(body, REDACT_KEYS)))
        for p in results["positions"]:
            inst_type = p["instType"]
            if inst_type in ("SWAP", "FUTURES"):
                await self._load_specs(inst_type, None)
            elif inst_type == "OPTION":
                await self._load_specs(inst_type, _inst_family(p["instId"]))
        received_at = self.clock()
        return self._build(results, raws, requested_at, received_at)

    def _build(self, results: dict, raws: list, requested_at: datetime, received_at: datetime) -> AccountFetch:
        if len(results["balance"]) != 1 or len(results["valuation"]) != 1:
            raise ParseError("unexpected_shape", "balance/valuation")
        cash: dict[str, Decimal] = {}
        positions: list[Position] = []

        def asset(key: str, ccy: str, qty: Decimal, extra: dict) -> None:
            if qty == 0:
                return
            if ccy in FIAT:
                cash[ccy] = cash.get(ccy, Decimal(0)) + qty
            else:
                positions.append(Position(key, InstrumentKey("asset", "CRYPTO", ccy), qty, ccy, extra=extra))

        for d in results["balance"][0]["details"]:
            asset(f"trading:{d['ccy']}", d["ccy"], Decimal(d["eq"]),
                  {"wallet": "trading", "cashBal": d.get("cashBal"), "upl": d.get("upl"), "liab": d.get("liab")})
        for d in results["funding"]:
            asset(f"funding:{d['ccy']}", d["ccy"], Decimal(d["bal"]), {"wallet": "funding"})
        for d in results["savings"]:
            asset(f"earn:savings:{d['ccy']}", d["ccy"], Decimal(d["amt"]), {"wallet": "earn_savings"})
        for p in results["positions"]:
            positions.append(self._position(p))
        valuation = results["valuation"][0]
        return AccountFetch(
            account_id=self.account_id,
            status=FetchStatus.OK,
            requested_at=requested_at,
            received_at=received_at,
            cash=cash,
            cash_quality=CashQuality.EXACT,
            equity_reported={VALUATION_CCY: Decimal(valuation["totalBal"])},
            nav_quality=NavQuality.EXACT,
            positions=positions,
            raw=raws,
            detail={
                "valuation_ccy": VALUATION_CCY,
                "valuation_components": {k: valuation.get("details", {}).get(k)
                                         for k in ("trading", "funding", "earn", "classic")},
                "valuation_ts": valuation.get("ts"),
                "trading_total_eq_usd": results["balance"][0].get("totalEq"),
                "nav_rule": "asset-valuation total; trading/funding/savings itemized; remainder is Unknown data",
            },
        )

    def _position(self, p: dict) -> Position:
        pos = Decimal(p["pos"])
        side = p.get("posSide") or "net"
        if side == "net":
            qty = pos
        elif side == "long":
            qty = abs(pos)
        elif side == "short":
            qty = -abs(pos)
        else:
            raise ParseError("bad_pos_side", side)
        inst_type = p["instType"]
        extra = {
            "instType": inst_type,
            "posSide": side,
            "mgnMode": p.get("mgnMode"),
            "ccy": p.get("ccy"),
            "lever": p.get("lever"),
            "deltaBS": p.get("deltaBS"),
            "deltaPA": p.get("deltaPA"),
            "notionalUsd": p.get("notionalUsd"),
            "spec": self._specs.get(p["instId"]),
            "balance_reflected": inst_type == "MARGIN",
        }
        return Position(
            position_key=f"pos:{p['posId']}",
            instrument=InstrumentKey(inst_type.lower(), "OKX", p["instId"]),
            quantity=qty,
            currency=p.get("ccy"),
            price=_dec(p.get("markPx")),
            notional=_dec(p.get("notionalUsd")),
            margin=_dec(p.get("imr")) if p.get("mgnMode") == "cross" else _dec(p.get("margin")),
            upnl=_dec(p.get("upl")),
            extra=extra,
        )

    async def aclose(self) -> None:
        await self.client.aclose()
