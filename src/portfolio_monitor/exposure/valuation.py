from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal

from portfolio_monitor.adapters.common import ParseError, num
from portfolio_monitor.exposure.lookthrough import (
    CASH,
    FX,
    STABLECOINS,
    Classification,
    Composition,
    Leaf,
    classified_leaf,
    expand,
    unknown_leaf,
)
from portfolio_monitor.models import AccountFetch, FetchStatus, InstrumentKey, Position

DERIVATIVES = frozenset({"swap", "futures", "option"})
NOTIONAL_TOLERANCE = Decimal("0.005")
REMAINDER_TOLERANCE = Decimal("1000")
PROVIDER_REL_TOLERANCE = Decimal("0.0005")
REVALUED_REL_TOLERANCE = Decimal("0.005")
FIAT = frozenset({
    "AED", "AFN", "ALL", "AMD", "ANG", "AOA", "ARS", "AUD", "AWG", "AZN", "BAM", "BBD", "BDT", "BGN", "BHD", "BIF",
    "BMD", "BND", "BOB", "BRL", "BSD", "BTN", "BWP", "BYN", "BZD", "CAD", "CDF", "CHF", "CLP", "CNH", "CNY", "COP",
    "CRC", "CUP", "CVE", "CZK", "DJF", "DKK", "DOP", "DZD", "EGP", "ERN", "ETB", "EUR", "FJD", "FKP", "GBP", "GEL",
    "GHS", "GIP", "GMD", "GNF", "GTQ", "GYD", "HKD", "HNL", "HTG", "HUF", "IDR", "ILS", "INR", "IQD", "IRR", "ISK",
    "JMD", "JOD", "JPY", "KES", "KGS", "KHR", "KMF", "KPW", "KRW", "KWD", "KYD", "KZT", "LAK", "LBP", "LKR", "LRD",
    "LSL", "LYD", "MAD", "MDL", "MGA", "MKD", "MMK", "MNT", "MOP", "MRU", "MUR", "MVR", "MWK", "MXN", "MYR", "MZN",
    "NAD", "NGN", "NIO", "NOK", "NPR", "NZD", "OMR", "PAB", "PEN", "PGK", "PHP", "PKR", "PLN", "PYG", "QAR", "RON",
    "RSD", "RUB", "RWF", "SAR", "SBD", "SCR", "SDG", "SEK", "SGD", "SHP", "SLE", "SOS", "SRD", "SSP", "STN", "SVC",
    "SYP", "SZL", "THB", "TJS", "TMT", "TND", "TOP", "TRY", "TTD", "TWD", "TZS", "UAH", "UGX", "USD", "UYU", "UZS",
    "VES", "VND", "VUV", "WST", "XAF", "XCD", "XOF", "XPF", "YER", "ZAR", "ZMW", "ZWG"
})


@dataclass(frozen=True)
class Quote:
    price: Decimal
    currency: str
    quality: str


@dataclass(frozen=True)
class Market:
    prices: dict[InstrumentKey, Quote]
    fx: dict[str, Decimal]

    def to_krw(self, amount: Decimal, currency: str | None) -> Decimal | None:
        rate = self.fx.get(currency or "")
        return None if rate is None else amount * rate


@dataclass
class AccountValuation:
    account: str
    nav_krw: Decimal | None
    nav_quality: str
    leaves: list[Leaf] = field(default_factory=list)
    residuals: list[tuple[tuple[str, ...], Decimal]] = field(default_factory=list)
    unvalued: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    currencies: dict[str, dict] = field(default_factory=dict)
    fx_legs: list[dict] = field(default_factory=list)
    currency_complete: bool = True


def _crypto_key(code: str) -> InstrumentKey:
    return InstrumentKey("asset", "CRYPTO", code)


def _valuations(p: Position, market: Market) -> Iterator[tuple]:
    quantity_known = p.extra.get("quantity_reported", True)
    quote = market.prices.get(p.instrument)
    if quote is not None and quantity_known:
        native = p.quantity * quote.price
        yield market.to_krw(native, quote.currency), (
            "exact" if quote.quality in ("live", "nav") else "estimated"), quote.currency, native, "quantity"
    if p.instrument.kind == "asset" and quantity_known:
        yield market.to_krw(p.quantity, p.instrument.symbol), "exact", p.instrument.symbol, p.quantity, "quantity"
    if p.price is not None and p.currency and quantity_known:
        yield (market.to_krw(p.quantity * p.price, p.currency), "estimated", p.currency, p.quantity * p.price,
               "quantity")
    yield from _provider_values(p, market)


def _provider_values(p: Position, market: Market) -> Iterator[tuple]:
    if p.extra.get("value_krw") is not None:
        known = p.market_value is not None and p.currency
        yield (Decimal(p.extra["value_krw"]), "estimated", p.currency if known else None,
               p.market_value if known else None, "provider")
    if p.market_value is not None and p.currency:
        yield market.to_krw(p.market_value, p.currency), "estimated", p.currency, p.market_value, "provider"


def _source(values) -> tuple[Decimal | None, str, str | None, Decimal | None, str | None]:
    fallback = None
    for value, quality, currency, native, basis in values:
        if value is not None:
            return value, quality, currency, native, basis
        if fallback is None and currency is not None:
            fallback = (None, "missing", currency, native, basis)
    return fallback or (None, "missing", None, None, None)


def _first(values) -> tuple[Decimal | None, str]:
    return _source(values)[:2]


def _in_nav(p: Position) -> bool:
    return p.instrument.kind not in DERIVATIVES and p.instrument.kind != "fx" and not p.extra.get("balance_reflected")


def _add_currency(result: AccountValuation, code: str, kind: str, native: Decimal | None, krw: Decimal | None,
                  peg: str | None = None) -> None:
    row = result.currencies.setdefault(f"{code}|{kind}", {"currency": code, "kind": kind, "peg": peg,
                                                          "native": Decimal(0), "krw": Decimal(0)})
    if krw is None or native is None and kind != "unattributed":
        result.currency_complete = False
    row["krw"] = None if krw is None or row["krw"] is None else row["krw"] + krw
    row["native"] = None if native is None or row["native"] is None else row["native"] + native


def _code_kind(code: str, classify) -> tuple[str, str | None]:
    cls = classify(_crypto_key(code))
    if cls is not None and cls.asset_class == STABLECOINS:
        return "stablecoin", "USD"
    return ("fiat" if code in FIAT else "crypto"), None


def _holding_currency(p: Position, market: Market, classify) -> tuple[Decimal | None, str | None, str, str | None,
                                                                     Decimal | None]:
    value, _, currency, native, basis = _source(_valuations(p, market))
    if p.instrument.kind == "asset":
        kind, peg = _code_kind(p.instrument.symbol, classify)
        if basis == "quantity":
            return value, p.instrument.symbol, kind, peg, p.quantity
        return value, p.instrument.symbol, kind, peg, None
    return value, currency, "security", None, native


def _fx_legs(account: str, p: Position, market: Market) -> tuple[Leaf | None, list[dict]]:
    pair = p.instrument.symbol.replace("/", "").upper()
    base, quote = pair[:3], pair[3:]
    if len(pair) != 6 or p.price is None or p.price <= 0 or not p.extra.get("quantity_reported", True):
        return None, []
    base_krw, quote_krw = market.to_krw(p.quantity, base), market.to_krw(-p.quantity * p.price, quote)
    legs = [{"position": p.position_key, "pair": f"{base}/{quote}", "currency": base, "native": p.quantity,
             "krw": base_krw},
            {"position": p.position_key, "pair": f"{base}/{quote}", "currency": quote, "native": -p.quantity * p.price,
             "krw": quote_krw}]
    entity = f"{base}/{quote}"
    if base_krw is None or quote_krw is None:
        return None, legs
    return Leaf(account, entity, Classification(FX, entity=entity), base_krw, "estimated", (p.position_key,)), legs


def _sum(values: list[Decimal | None]) -> Decimal | None:
    return None if any(v is None for v in values) else sum(values, Decimal(0))


def _derivative_leaf(account: str, p: Position, market: Market,
                     classify: Callable[[InstrumentKey], Classification | None]) -> tuple[Leaf | None, list[str]]:
    spec = p.extra.get("spec") or {}
    inst_type = p.extra.get("instType", p.instrument.kind.upper())
    family = str(spec.get("instFamily") or spec.get("uly") or p.instrument.symbol)
    underlying = _crypto_key(family.split("-")[0])
    if inst_type == "OPTION":
        delta_usd, delta_coin = p.extra.get("deltaBS"), p.extra.get("deltaPA")
        exposure = None
        try:
            if delta_usd not in (None, ""):
                exposure = market.to_krw(num(delta_usd, "deltaBS"), "USD")
            if exposure is None and delta_coin not in (None, "") and underlying in market.prices:
                quote = market.prices[underlying]
                exposure = market.to_krw(num(delta_coin, "deltaPA") * quote.price, quote.currency)
        except ParseError:
            exposure = None
        if exposure is None:
            return None, [f"option_without_delta:{p.position_key}"]
        return classified_leaf(account, underlying, classify(underlying), exposure, "estimated",
                               (p.instrument.symbol,)), []
    try:
        size = p.quantity * num(spec["ctVal"], "ctVal") * num(spec["ctMult"], "ctMult")
    except (KeyError, ParseError):
        return None, [f"missing_contract_spec:{p.position_key}"]
    if spec.get("ctType") == "linear":
        if p.price is None:
            return None, [f"missing_mark:{p.position_key}"]
        exposure = market.to_krw(size * p.price, str(spec.get("settleCcy") or family.split("-")[-1]))
    elif spec.get("ctType") == "inverse":
        exposure = market.to_krw(size, str(spec.get("ctValCcy") or "USD"))
    else:
        return None, [f"unsupported_contract:{p.position_key}"]
    if exposure is None:
        return None, [f"missing_fx:{p.position_key}"]
    quality, flags = "exact", []
    reported, usd_rate = p.extra.get("notionalUsd"), market.fx.get("USD")
    try:
        reported = None if reported in (None, "") else num(reported, "notionalUsd")
    except ParseError:
        reported = None
        flags.append(f"notional_unparsed:{p.position_key}")
    if reported is not None and reported != 0:
        if usd_rate is None:
            quality = "estimated"
            flags.append(f"notional_unchecked:{p.position_key}")
        elif abs(abs(exposure / usd_rate) - abs(Decimal(reported))) > abs(Decimal(reported)) * NOTIONAL_TOLERANCE:
            quality = "estimated"
            flags.append(f"notional_mismatch:{p.position_key}")
    return classified_leaf(account, underlying, classify(underlying), exposure, quality, (p.instrument.symbol,)), flags


def value_account(fetch: AccountFetch, market: Market, classify: Callable[[InstrumentKey], Classification | None],
                  compose: Callable[[InstrumentKey], Composition | None]) -> AccountValuation:
    account = fetch.account_id
    if fetch.status is not FetchStatus.OK:
        return AccountValuation(account, None, "missing")
    cash_values = [market.to_krw(a, c) for c, a in fetch.cash.items()]
    debt_values = [None if (v := market.to_krw(a, c)) is None else -v for c, a in fetch.liabilities.items()]
    nav_positions = [p for p in fetch.positions if _in_nav(p)]
    revalued = _sum([_first(_valuations(p, market))[0] for p in nav_positions] + cash_values + debt_values)
    provider = _sum([_first(_provider_values(p, market))[0] for p in nav_positions] + cash_values + debt_values)
    if fetch.equity_reported:
        nav = _sum([market.to_krw(a, c) for c, a in fetch.equity_reported.items()])
    else:
        nav = revalued
    result = AccountValuation(account, nav, fetch.nav_quality.value if nav is not None else "missing")
    for currency, amount, value in zip(fetch.cash, fetch.cash.values(), cash_values):
        kind, peg = _code_kind(currency, classify)
        _add_currency(result, currency, kind, amount, value, peg)
    for (currency, amount), value in zip(fetch.liabilities.items(), debt_values):
        kind, peg = _code_kind(currency, classify)
        _add_currency(result, currency, kind, -amount, value, peg)
    for p in nav_positions:
        value, code, kind, peg, native = _holding_currency(p, market, classify)
        if code is None:
            result.currency_complete = False
        _add_currency(result, code or "unknown", kind, native, value, peg)
    if nav is not None and revalued is not None and nav != revalued:
        _add_currency(result, "unattributed", "unattributed", None, nav - revalued)
    elif nav is None or revalued is None:
        result.currency_complete = False
    for currency, value in zip(fetch.cash, cash_values):
        if value is None:
            result.unvalued.append(f"cash:{currency}")
            continue
        entity = f"cash:{currency}"
        result.leaves.append(Leaf(account, entity, Classification(CASH, entity=entity), value, "exact", (entity,)))
    for p in fetch.positions:
        if p.extra.get("balance_reflected") or p.extra.get("wallet") == "trading_upl":
            continue
        if p.instrument.kind == "fx":
            leaf, legs = _fx_legs(account, p, market)
            result.fx_legs.extend(legs)
            if leaf is None:
                result.unvalued.append(p.position_key)
                result.currency_complete = False
            else:
                result.leaves.append(leaf)
            continue
        if p.instrument.kind in DERIVATIVES:
            leaf, flags = _derivative_leaf(account, p, market, classify)
            result.flags.extend(flags)
            if leaf is None:
                result.unvalued.append(p.position_key)
            else:
                result.leaves.append(leaf)
            continue
        value, quality = _first(_valuations(p, market))
        if value is None:
            result.unvalued.append(p.position_key)
            continue
        expansion = expand(account, p.instrument, value, quality, classify, compose,
                           shares=p.quantity if p.extra.get("quantity_reported", True) else None)
        result.leaves.extend(expansion.leaves)
        result.residuals.extend(((p.position_key,) + path, r) for path, r in expansion.residuals)
        result.unvalued.extend(f"{p.position_key}:{item}" for item in expansion.unvalued)
    for currency, value in zip(fetch.liabilities, debt_values):
        if value is None:
            result.unvalued.append(f"liability:{currency}")
        elif value and currency in FIAT:
            entity = f"cash:{currency}"
            result.leaves.append(Leaf(account, entity, Classification(CASH, entity=entity), value, "exact",
                                      (f"liability:{currency}",)))
        elif value:
            key = _crypto_key(currency)
            result.leaves.append(classified_leaf(account, key, classify(key), value, "exact",
                                                 (f"liability:{currency}",)))
    if fetch.equity_reported and nav is not None:
        base, rel = (provider, PROVIDER_REL_TOLERANCE) if provider is not None else (revalued, REVALUED_REL_TOLERANCE)
        if base is None:
            result.flags.append("remainder_unknown")
            result.nav_quality = "indeterminate"
        elif abs(nav - base) > max(REMAINDER_TOLERANCE, abs(nav) * rel):
            result.leaves.append(unknown_leaf(account, f"unitemized:{account}", nav - base, ("unitemized",),
                                              "unitemized_balance"))
            result.nav_quality = "indeterminate"
            if provider is None:
                result.flags.append("remainder_from_revaluation")
    return result
