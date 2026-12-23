from __future__ import annotations

import asyncio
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
    ProviderTimeout,
    RateLimitError,
    ReadOnlyClient,
    Spacing,
    num,
    opt_num,
    provider_code,
    prune,
    valid_swap_spec,
)
from portfolio_monitor.models import (
    AccountFetch,
    CashQuality,
    FetchStatus,
    InstrumentKey,
    NavQuality,
    Position,
    RawResponse,
    fiat_code,
    utc_now,
)

ORIGINS = ("https://www.okx.com", "https://my.okx.com", "https://app.okx.com")
BALANCE = "/api/v5/account/balance"
POSITIONS = "/api/v5/account/positions"
FUNDING = "/api/v5/asset/balances"
SAVINGS = "/api/v5/finance/savings/balance"
VALUATION = "/api/v5/asset/asset-valuation"
INSTRUMENTS = "/api/v5/public/instruments"
ALLOW = {("GET", p, None) for p in (BALANCE, POSITIONS, FUNDING, SAVINGS, VALUATION, INSTRUMENTS)}
RATE_LIMIT_CODES = {"50011", "50061"}
TIMEOUT_CODES = {"50004"}
VALUATION_CCY = "USDT"
DERIVATIVES = {"SWAP", "FUTURES", "OPTION"}
SPEC_TTL = timedelta(hours=24)
SPEC_MISS_RETRY = timedelta(minutes=5)
SPEC_FIELDS = ("ctVal", "ctMult", "ctValCcy", "ctType", "settleCcy", "uly", "instFamily")
REL_TOLERANCE = Decimal("0.0005")
ABS_TOLERANCE = Decimal("1")
ROW_TOLERANCE = Decimal("0.000001")
USDT_USD_BAND = Decimal("0.05")
PUBLIC_SPACING = Spacing(0.12)
RAW_KEEP = frozenset({
    "code", "data", "details", "ccy", "eq", "eqUsd", "cashBal", "upl", "liab", "totalEq", "bal", "availBal",
    "frozenBal", "amt", "earnings", "totalBal", "ts", "funding", "trading", "earn", "classic", "instType",
    "instId", "posId", "posSide", "pos", "posCcy", "liabCcy", "mgnMode", "markPx", "notionalUsd", "imr", "margin",
    "lever", "deltaBS", "deltaPA", "uTime",
})
RAW_NUMERIC = frozenset({
    "eq", "eqUsd", "cashBal", "upl", "liab", "totalEq", "bal", "availBal", "frozenBal", "amt", "earnings",
    "totalBal", "ts", "funding", "trading", "earn", "classic", "pos", "markPx", "notionalUsd", "imr", "margin",
    "lever", "deltaBS", "deltaPA", "uTime",
})


def _close(a: Decimal, b: Decimal) -> bool:
    return abs(a - b) <= max(ABS_TOLERANCE, abs(b) * REL_TOLERANCE)


def _imr(value) -> tuple[Decimal | None, bool]:
    try:
        return opt_num(value, "imr"), False
    except ParseError:
        return None, True


def _code(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _reported_quantity(p: dict) -> Decimal | None:
    try:
        pos = num(p.get("pos"), "pos")
    except ParseError:
        return None
    side = p.get("posSide") or "net"
    if side == "net":
        return pos
    return pos.copy_abs() if side == "long" else pos.copy_abs().copy_negate() if side == "short" else None


class OkxAdapter:
    provider = "okx"

    def __init__(self, account_id: str, creds: dict, transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], datetime] = utc_now, nav_confirmed: bool = False):
        self.account_id = account_id
        self.nav_confirmed = nav_confirmed
        self._key = creds["api_key"]
        self._secret = creds["secret_key"].encode()
        self._passphrase = creds["passphrase"]
        self.client = ReadOnlyClient(creds.get("base_url", ORIGINS[0]), ALLOW, ORIGINS, transport=transport)
        self.spacing = Spacing(0.2)
        self.public_spacing = PUBLIC_SPACING
        self.clock = clock
        self._specs: dict[str, tuple[datetime, dict[str, dict]]] = {}
        self._spec_missing = False
        self._miss_refresh: datetime | None = None
        self._spec_task: asyncio.Task | None = None

    def sign(self, timestamp: str, method: str, request_path: str, body: str = "") -> str:
        digest = hmac.new(self._secret, f"{timestamp}{method}{request_path}{body}".encode(), hashlib.sha256).digest()
        return base64.b64encode(digest).decode()

    async def _get(self, path: str, params: dict | None = None, signed: bool = True,
                   strict: bool = True) -> tuple[list, dict]:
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
        else:
            await self.public_spacing.wait()
        response = await self.client.request("GET", path, params=params, headers=headers)
        try:
            body = response.json()
        except ValueError:
            raise ParseError("invalid_json") from None
        if not isinstance(body, dict):
            raise ParseError("unexpected_shape")
        code = str(body.get("code"))
        if code != "0":
            mapped = provider_code("okx", code)
            if code in RATE_LIMIT_CODES:
                raise RateLimitError(mapped)
            if code in TIMEOUT_CODES:
                raise ProviderTimeout(mapped)
            if code.startswith("501"):
                raise AuthError(mapped)
            raise ProviderError(mapped)
        data = body.get("data")
        if not isinstance(data, list) or (strict and not all(isinstance(item, dict) for item in data)):
            raise ParseError("unexpected_shape")
        return data, body

    async def _load_swap_specs(self) -> None:
        data, _ = await self._get(INSTRUMENTS, {"instType": "SWAP"}, signed=False, strict=False)
        specs = {item["instId"]: {k: item.get(k) for k in SPEC_FIELDS} for item in data
                 if isinstance(item, dict) and isinstance(item.get("instId"), str)}
        if specs:
            self._specs["SWAP"] = (self.clock(), specs)

    def _refresh_specs(self) -> None:
        cached = self._specs.get("SWAP")
        now = self.clock()
        retry = self._spec_missing and (self._miss_refresh is None or now - self._miss_refresh >= SPEC_MISS_RETRY)
        if (not cached or now - cached[0] >= SPEC_TTL or retry) and (self._spec_task is None or self._spec_task.done()):
            if retry:
                self._miss_refresh, self._spec_missing = now, False
            self._spec_task = asyncio.create_task(self._load_swap_specs())
            self._spec_task.add_done_callback(lambda task: task.cancelled() or task.exception())

    def _swap_specs(self) -> tuple[dict[str, dict], str | None]:
        cached = self._specs.get("SWAP")
        if cached and self.clock() - cached[0] < SPEC_TTL:
            return cached[1], None
        task = self._spec_task
        if cached and (task is None or task.done()):
            return {}, "catalog_expired"
        if task is None or not task.done():
            return {}, "catalog_pending"
        exc = None if task.cancelled() else task.exception()
        return {}, (getattr(exc, "code", None) or type(exc).__name__) if exc else "missing_contract_spec"

    async def fetch(self, requested_at: datetime) -> AccountFetch:
        self._refresh_specs()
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
            raws.append(RawResponse(path, prune(body, RAW_KEEP, RAW_NUMERIC)))
        specs, catalog, failure = {}, None, None
        for p in results["positions"]:
            if p.get("instType") == "SWAP" and isinstance(p.get("instId"), str):
                if catalog is None and failure is None:
                    catalog, failure = self._swap_specs()
                spec = (catalog or {}).get(p["instId"])
                if failure is None and spec is None:
                    self._spec_missing = True
                if failure is not None:
                    spec = {"unavailable": failure}
                elif not valid_swap_spec(spec):
                    spec = {"unavailable": "missing_contract_spec"}
                specs[p["instId"]] = spec
        received_at = self.clock()
        return self._build(results, specs, raws, requested_at, received_at)

    def rebuild(self, payloads: dict[str, dict], specs: dict, requested_at: datetime,
                received_at: datetime) -> AccountFetch:
        results = {name: payloads[path]["data"] for name, path in (
            ("balance", BALANCE), ("positions", POSITIONS), ("funding", FUNDING), ("savings", SAVINGS),
            ("valuation", VALUATION))}
        return self._build(results, specs, [], requested_at, received_at)

    def _build(self, results: dict, specs: dict, raws: list, requested_at: datetime,
               received_at: datetime) -> AccountFetch:
        if len(results["balance"]) != 1 or len(results["valuation"]) != 1:
            raise ParseError("unexpected_shape")
        balance = results["balance"][0]
        valuation = results["valuation"][0]
        details = balance.get("details")
        if not isinstance(details, list) or not all(isinstance(d, dict) for d in details):
            raise ParseError("unexpected_shape")
        cash: dict[str, Decimal] = {}
        liabilities: dict[str, Decimal] = {}
        positions: list[Position] = []
        row_mismatches: list[str] = []

        def asset(key: str, ccy: str, qty: Decimal, extra: dict) -> None:
            if qty == 0:
                return
            if fiat_code(ccy):
                cash[ccy] = cash.get(ccy, Decimal(0)) + qty
            else:
                positions.append(Position(key, InstrumentKey("asset", "CRYPTO", ccy), qty, ccy, extra=extra))

        isolated: dict[str, Decimal] = {}
        for p in results["positions"]:
            if p.get("instType") == "SWAP" and p.get("mgnMode") == "isolated":
                ccy = _code(p.get("ccy")) or "unknown"
                isolated[ccy] = isolated.get(ccy, Decimal(0)) + (opt_num(p.get("margin"), "margin") or Decimal(0))

        eq_usd_sum = Decimal(0)
        for d in details:
            ccy = d["ccy"]
            eq = num(d["eq"], "eq")
            cash_bal = num(d["cashBal"], "cashBal")
            upl = opt_num(d.get("upl"), "upl") or Decimal(0)
            liab = opt_num(d.get("liab"), "liab") or Decimal(0)
            eq_usd_sum += num(d.get("eqUsd"), "eqUsd")
            margin = isolated.pop(ccy, Decimal(0))
            if abs(cash_bal + upl + margin - liab - eq) > max(ROW_TOLERANCE, abs(eq) * ROW_TOLERANCE):
                row_mismatches.append(ccy)
            asset(f"trading:{ccy}", ccy, cash_bal, {"wallet": "trading"})
            asset(f"trading_upl:{ccy}", ccy, upl, {"wallet": "trading_upl"})
            asset(f"isolated_margin:{ccy}", ccy, margin, {"wallet": "isolated_margin"})
            if liab:
                liabilities[ccy] = liabilities.get(ccy, Decimal(0)) + liab
        row_mismatches.extend(ccy for ccy, margin in isolated.items() if margin)
        for d in results["funding"]:
            asset(f"funding:{d['ccy']}", d["ccy"], num(d["bal"], "bal"), {"wallet": "funding"})
        for d in results["savings"]:
            asset(f"earn:savings:{d['ccy']}", d["ccy"], num(d["amt"], "amt"), {"wallet": "earn_savings"})
        for index, p in enumerate(results["positions"]):
            inst_type = p.get("instType")
            if not isinstance(inst_type, str) or inst_type in DERIVATIVES and inst_type != "SWAP":
                inst_id = p.get("instId") if isinstance(p.get("instId"), str) and p.get("instId") else f"row{index}"
                kind = inst_type.lower() if isinstance(inst_type, str) else "unsupported"
                qty = _reported_quantity(p)
                positions.append(Position(f"unsupported:{index}:{kind}:{inst_id}", InstrumentKey(kind, "OKX", inst_id),
                                          qty if qty is not None else Decimal(0),
                                          extra={"instType": inst_type if isinstance(inst_type, str) else None,
                                                 "unsupported": True, "quantity_reported": qty is not None,
                                                 "posId": _code(p.get("posId"))}))
                continue
            positions.append(self._position(p, specs.get(p["instId"])))

        total = num(valuation["totalBal"], "totalBal")
        components = valuation.get("details")
        if not isinstance(components, dict):
            raise ParseError("unexpected_shape")
        parts = {k: opt_num(components.get(k), k) for k in ("trading", "funding", "earn", "classic")}
        total_eq = num(balance["totalEq"], "totalEq")
        present = all(parts[k] is not None for k in ("trading", "funding", "earn"))
        trading_val = parts["trading"] if parts["trading"] is not None else Decimal(0)
        checks = {
            "valuation_components_present": present,
            "valuation_components_sum": _close(sum(v for v in parts.values() if v is not None), total),
            "trading_eq_usd_sum": _close(eq_usd_sum, total_eq),
            "currency_rows_cash_upl_liab_eq": not row_mismatches,
            "trading_valuation_vs_total_eq": abs(trading_val - total_eq) <= max(ABS_TOLERANCE, total_eq * USDT_USD_BAND),
        }
        nav_quality = NavQuality.EXACT if all(checks.values()) and self.nav_confirmed else NavQuality.INDETERMINATE
        return AccountFetch(
            account_id=self.account_id,
            status=FetchStatus.OK,
            requested_at=requested_at,
            received_at=received_at,
            cash=cash,
            cash_quality=CashQuality.EXACT,
            liabilities=liabilities,
            equity_reported={VALUATION_CCY: total},
            nav_quality=nav_quality,
            positions=positions,
            raw=raws,
            detail={
                "crypto_exchange": True,
                "valuation_ccy": VALUATION_CCY,
                "valuation_components": parts,
                "reconciliation": checks,
                "row_mismatches": row_mismatches,
                "nav_rule_confirmed": self.nav_confirmed,
                "trading_total_eq_usd": total_eq,
                "nav_rule": "asset-valuation total (USDT); trading rows itemized as cashBal, uPnL, isolated swap margin "
                            "and liabilities, checked against eq; funding and savings itemized; remainder is Unknown data; "
                            "EXACT only after G0a confirmation",
            },
        )

    def _position(self, p: dict, spec: dict | None) -> Position:
        pos = num(p["pos"], "pos")
        side = p.get("posSide") or "net"
        if side == "net":
            qty = pos
        elif side == "long":
            qty = pos.copy_abs()
        elif side == "short":
            qty = pos.copy_abs().copy_negate()
        else:
            raise ParseError("bad_pos_side")
        inst_type = p["instType"]
        margin_leg = inst_type == "MARGIN"
        return Position(
            position_key=f"pos:{p['posId']}",
            instrument=InstrumentKey(inst_type.lower(), "OKX", p["instId"]),
            quantity=qty,
            currency=_code(p.get("posCcy")) or _code(p.get("ccy")) if margin_leg else _code(p.get("ccy")),
            price=opt_num(p.get("markPx"), "markPx"),
            notional=opt_num(p.get("notionalUsd"), "notionalUsd"),
            margin=opt_num(p.get("margin"), "margin") if p.get("mgnMode") == "isolated" else None,
            upnl=opt_num(p.get("upl"), "upl"),
            extra={
                "instType": inst_type,
                "posSide": side,
                "mgnMode": p.get("mgnMode"),
                "ccy": p.get("ccy"),
                "posCcy": p.get("posCcy"),
                "liab": p.get("liab"),
                "liabCcy": p.get("liabCcy"),
                "lever": p.get("lever"),
                "imr": _imr(p.get("imr"))[0],
                "imr_invalid": _imr(p.get("imr"))[1],
                "notionalUsd": p.get("notionalUsd"),
                "spec": spec,
                "balance_reflected": margin_leg,
            },
        )

    async def aclose(self) -> None:
        await self.client.aclose()
