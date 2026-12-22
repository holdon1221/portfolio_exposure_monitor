from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal

from portfolio_monitor.adapters.common import ParseError, ProviderError, num
from portfolio_monitor.adapters.mcp_bridge import bridge_call
from portfolio_monitor.models import (
    CURRENCIES,
    fiat_code,
    AccountFetch,
    CashQuality,
    FetchStatus,
    InstrumentKey,
    NavQuality,
    Position,
    RawResponse,
    utc_now,
)

BROKER_IDS = {"shinhan": "shinhansec", "mirae": "miraeasset"}
CATEGORIES = {"domestic_stock", "foreign_stock", "fund", "retirement", "financial_product", "cash", "cma", "unknown"}
NUMBER_RE = re.compile(r"([+-]?)((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?)")
KRW_UNITS = ("원", "KRW")
QUANTITY_UNITS = ("주", "좌")
KR_CODE_RE = re.compile(r"A?([0-9A-Z]{6})")
US_CODE_RE = re.compile(r"[A-Z][A-Z0-9.\-]{0,11}")
CURRENCY_RE = re.compile(r"[A-Z0-9]{2,10}")
FUND_CODE_RE = re.compile(r"[A-Z0-9]{8,12}")
TOLERANCE = Decimal("1000")
REL_TOLERANCE = Decimal("0.0005")
BRIDGE_TIMEOUT = 150.0


def parse_amount(raw, field: str, units: tuple[str, ...] = ()) -> Decimal:
    if isinstance(raw, bool) or raw is None:
        raise ParseError("bad_number", field)
    text = str(raw).strip()
    prefixed = bool(units) and "원" in units and text.startswith("₩")
    if prefixed:
        text = text[1:]
    for unit in sorted(units, key=len, reverse=True):
        rest = text[: -len(unit)].rstrip() if text.endswith(unit) and not prefixed else None
        if rest and (rest[-1] in ")" or rest[-1].isdigit() and not unit[0].isdigit() or text[-len(unit) - 1].isspace()):
            text = rest
            break
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1]
    match = NUMBER_RE.fullmatch(text)
    if not match or (negative and match.group(1)):
        raise ParseError("bad_number", field)
    value = num(match.group(1) + match.group(2).replace(",", ""), field)
    return -value if negative else value


def digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def krw_units() -> tuple[str, ...]:
    return KRW_UNITS + tuple(alias for alias, iso in CURRENCIES["aliases"].items() if iso == "KRW")


def _units(currency: str) -> tuple[str, ...]:
    canonical = fiat_code(currency) or currency
    if canonical == "KRW":
        return krw_units()
    return (currency, canonical) if currency != canonical else (currency,)


def _instrument(holding: dict) -> tuple[InstrumentKey, str]:
    category = holding.get("category")
    code = str(holding.get("productCode") or "").strip().upper()
    currency = str(holding.get("currency") or "").strip().upper() or "KRW"
    if not CURRENCY_RE.fullmatch(currency):
        raise ParseError("unexpected_item")
    match = KR_CODE_RE.fullmatch(code)
    if category == "domestic_stock" and match:
        return InstrumentKey("stock", "XKRX", match.group(1)), currency
    if category == "foreign_stock" and (fiat_code(currency) or currency) == "USD" and US_CODE_RE.fullmatch(code):
        return InstrumentKey("stock", "US", code), currency
    if category in ("fund", "retirement", "financial_product") and FUND_CODE_RE.fullmatch(code):
        return InstrumentKey("fund", "SCRAPED", code), currency
    name = str(holding.get("productName") or "")
    if not code and not name:
        raise ParseError("unidentified_item")
    digest = hashlib.sha256(f"{category}|{code}|{name}".encode()).hexdigest()[:16]
    return InstrumentKey("unresolved", "SCRAPED", digest), currency


class ScrapedAdapter:
    def __init__(self, account_id: str, provider: str, creds: dict, clock: Callable[[], datetime] = utc_now,
                 nav_confirmed: bool = False, call=bridge_call, account_type: str | None = None):
        self.account_id = account_id
        self.provider = provider
        self.broker = BROKER_IDS[provider]
        self.socket = creds["socket"]
        self.account_digits = digits(creds["account_number"])
        if len(self.account_digits) < 6:
            raise ValueError("account_number must contain at least 6 digits")
        self.clock = clock
        self.nav_confirmed = nav_confirmed
        self._call = call
        self.account_type = account_type

    async def fetch(self, requested_at: datetime) -> AccountFetch:
        accounts = await self._call(self.socket, "get_normalized_accounts", {}, BRIDGE_TIMEOUT)
        rows = accounts.get("accounts")
        if not isinstance(rows, list) or not all(isinstance(a, dict) for a in rows):
            raise ParseError("unexpected_shape")
        self._check_broker(accounts, rows)
        matches = [a for a in rows if digits(a.get("accountNumber")) == self.account_digits]
        if not matches:
            raise ProviderError("account_not_found")
        if len(matches) > 1:
            raise ParseError("duplicate_account")
        account = matches[0]
        if self.provider == "mirae" and self.account_type in ("isa", "pension"):
            kind = "".join(str(account.get("accountType") or "").casefold().split())
            expected = "isa" if self.account_type == "isa" else "연금저축"
            if expected not in kind:
                raise ParseError("account_type_unverified")
        holdings = await self._call(self.socket, "get_normalized_holdings",
                                    {"accountNumber": str(account["accountNumber"])}, BRIDGE_TIMEOUT)
        items = holdings.get("holdings")
        if not isinstance(items, list) or not all(isinstance(h, dict) for h in items):
            raise ParseError("unexpected_shape")
        self._check_broker(holdings, items)
        if self.provider == "mirae" and any(len(digits(h.get("accountNumber"))) < 6 for h in items):
            raise ParseError("holding_account_unverified")
        received_at = self.clock()
        return self._build(account, [h for h in items if digits(h.get("accountNumber")) == self.account_digits],
                           requested_at, received_at)

    def _check_broker(self, response: dict, rows: list[dict]) -> None:
        if response.get("brokerId") != self.broker or any(r.get("brokerId") != self.broker for r in rows):
            raise ProviderError("broker_mismatch")

    def _build(self, account: dict, items: list[dict], requested_at, received_at) -> AccountFetch:
        total = parse_amount(account.get("totalAssetRaw"), "totalAssetRaw", krw_units())
        foreign_ok = True
        cash: dict[str, Decimal] = {}
        unconverted: dict[str, Decimal] = {}
        cash_krw: dict[str, Decimal] = {}
        positions: list[Position] = []
        cash_reported = True
        cash_reconciled = False
        itemized = Decimal(0)
        raw_items = []
        for holding in items:
            category = holding.get("category")
            if category not in CATEGORIES:
                raise ParseError("unexpected_item")
            value = parse_amount(holding.get("evaluationAmountRaw"), "evaluationAmountRaw", krw_units())
            itemized += value
            reported = str(holding.get("currency") or "").strip().upper()
            currency = reported or "KRW"
            canonical = fiat_code(currency) or currency
            fx_fields = any(holding.get(f) not in (None, "") for f in ("nativeEvaluationAmountRaw", "fxRateRaw"))
            if reported:
                native, reconciled = self._native(holding, value, currency, canonical == "KRW")
            else:
                native, reconciled = (None, False) if fx_fields else (value, True)
            foreign_ok &= reconciled
            if category == "cash" and not reported:
                cash_reported = False
                unconverted["unknown"] = unconverted.get("unknown", Decimal(0)) + value
                raw_items.append({"category": category, "currency": None, "value_krw": str(value)})
                continue
            if category == "cash":
                if native is not None:
                    cash[currency] = cash.get(currency, Decimal(0)) + native
                    cash_krw[currency] = cash_krw.get(currency, Decimal(0)) + value
                    cash_reconciled |= reconciled
                else:
                    unconverted[currency] = unconverted.get(currency, Decimal(0)) + value
                raw_items.append({"category": category, "currency": currency, "value_krw": str(value)})
                continue
            instrument, currency = _instrument(holding)
            quantity = (parse_amount(holding["quantityRaw"], "quantityRaw", QUANTITY_UNITS)
                        if holding.get("quantityRaw") not in (None, "") else None)
            if quantity is None and category not in ("cma", "financial_product", "unknown"):
                raise ParseError("missing_quantity")
            known = bool(reported) or instrument.venue == "XKRX"
            if not known:
                currency, native = None, None
            price_units = _units(currency) if currency else ()
            price = (parse_amount(holding["currentPriceRaw"], "currentPriceRaw", price_units)
                     if known and holding.get("currentPriceRaw") not in (None, "") else None)
            key = f"{category}:{instrument.symbol}:{canonical if known else 'unknown'}"
            positions.append(Position(
                position_key=key,
                instrument=instrument,
                quantity=quantity if quantity is not None else Decimal(0),
                currency=currency,
                price=price,
                market_value=native,
                extra={"category": category, "quantity_reported": quantity is not None, "value_krw": value,
                       "currency_reported": known,
                       "resolution": "unresolved" if instrument.kind == "unresolved" else "resolved"},
            ))
            raw_items.append({"category": category, "key": key, "quantity": None if quantity is None else str(quantity),
                              "value_krw": str(value), "value_native": None if native is None else str(native)})
        keys = [p.position_key for p in positions]
        if len(keys) != len(set(keys)):
            raise ParseError("duplicate_item")
        remainder = total - itemized
        checks = {
            "itemized_matches_total": abs(remainder) <= max(TOLERANCE, abs(total) * REL_TOLERANCE),
            "foreign_values_in_krw": foreign_ok,
            "all_quantities_reported": all(p.extra["quantity_reported"] for p in positions),
            "all_instruments_resolved": all(p.extra["resolution"] == "resolved" for p in positions),
        }
        if self.provider == "mirae" and self.account_type in ("isa", "pension"):
            checks["deposit_reported"] = cash_reported and any(h["category"] == "cash" for h in items)
        ok = all(checks.values())
        return AccountFetch(
            account_id=self.account_id,
            status=FetchStatus.OK,
            requested_at=requested_at,
            received_at=received_at,
            cash=cash,
            cash_quality=CashQuality.PROXY if cash_reconciled else CashQuality.MISSING,
            equity_reported={"KRW": total},
            nav_quality=NavQuality.PROXY if ok and self.nav_confirmed else NavQuality.INDETERMINATE,
            positions=positions,
            raw=[RawResponse(f"mcp:{self.broker}", {"total": str(total), "items": raw_items})],
            detail={
                "cash_currency_reported": cash_reported,
                "unconverted_cash": {code: str(krw) for code, krw in unconverted.items()},
                "cash_krw": {code: str(krw) for code, krw in cash_krw.items()},
                "reconciliation": checks,
                "non_holding_remainder_krw": remainder,
                "nav_rule_confirmed": self.nav_confirmed,
                "nav_rule": "broker account total via Oh-My-Stock-MCP; holdings itemized in KRW (foreign rows "
                            "checked against native value x fx); a remainder beyond tolerance keeps NAV "
                            "indeterminate and is Unknown data, never cash; PROXY only after G0a",
            },
        )

    @staticmethod
    def _native(holding: dict, value_krw: Decimal, currency: str, krw: bool) -> tuple[Decimal | None, bool]:
        if not CURRENCY_RE.fullmatch(currency):
            raise ParseError("unexpected_item")
        native_raw, fx_raw = holding.get("nativeEvaluationAmountRaw"), holding.get("fxRateRaw")
        try:
            native = parse_amount(native_raw, "nativeEvaluationAmountRaw", _units(currency)) \
                if native_raw not in (None, "") else None
        except ParseError:
            return None, False
        if native is None and not krw:
            return None, False
        if native is not None and ((native == 0) != (value_krw == 0) or native * value_krw < 0
                                   or krw and native != value_krw):
            return None, False
        try:
            fx = parse_amount(fx_raw, "fxRateRaw", krw_units()) if fx_raw not in (None, "") else None
        except ParseError:
            return native, False
        if krw:
            return (value_krw, True) if fx in (None, Decimal(1)) else (None, False)
        if fx is None:
            return native, False
        if fx <= 0 or fx == 1 or abs(native * fx - value_krw) > max(TOLERANCE, abs(value_krw) * REL_TOLERANCE):
            return None, False
        return native, True

    async def aclose(self) -> None:
        return None
