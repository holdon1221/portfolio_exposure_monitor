from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal

from portfolio_monitor.exposure.lookthrough import (
    CASH,
    Classification,
    Composition,
    Expansion,
    Leaf,
    classified_leaf,
    expand,
    unknown_leaf,
)
from portfolio_monitor.models import AccountFetch, InstrumentKey, Position

DERIVATIVES = frozenset({"swap", "futures", "option"})
NOTIONAL_TOLERANCE = Decimal("0.005")
REMAINDER_TOLERANCE = Decimal("1000")
REMAINDER_REL_TOLERANCE = Decimal("0.0005")
FIAT = frozenset({"KRW", "USD", "EUR", "JPY", "GBP", "CNY", "HKD", "SGD", "AUD", "CAD", "CHF"})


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
    leaves: list[Leaf] = field(default_factory=list)
    residuals: list[tuple[tuple[str, ...], Decimal]] = field(default_factory=list)
    unvalued: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)


def _crypto_key(symbol: str) -> InstrumentKey:
    return InstrumentKey("asset", "CRYPTO", symbol)


def _position_value(p: Position, market: Market) -> tuple[Decimal | None, str]:
    quote = market.prices.get(p.instrument)
    if quote is not None:
        value = market.to_krw(p.quantity * quote.price, quote.currency)
        return value, "exact" if quote.quality in ("live", "nav") else "estimated"
    if p.instrument.kind == "asset" and p.instrument.symbol in market.fx:
        return market.to_krw(p.quantity, p.instrument.symbol), "exact"
    if p.price is not None and p.currency:
        return market.to_krw(p.quantity * p.price, p.currency), "estimated"
    if p.market_value is not None and p.currency:
        return market.to_krw(p.market_value, p.currency), "estimated"
    if p.extra.get("value_krw") is not None:
        return Decimal(p.extra["value_krw"]), "estimated"
    return None, "missing"


def _derivative_leaf(account: str, p: Position, market: Market,
                     classify: Callable[[InstrumentKey], Classification | None]) -> tuple[Leaf | None, list[str]]:
    spec = p.extra.get("spec") or {}
    inst_type = p.extra.get("instType", p.instrument.kind.upper())
    flags = []
    try:
        ct_val, ct_mult = Decimal(spec["ctVal"]), Decimal(spec["ctMult"])
    except (KeyError, TypeError, ArithmeticError):
        return None, [f"missing_contract_spec:{p.position_key}"]
    family = str(spec.get("instFamily") or spec.get("uly") or p.instrument.symbol)
    base = family.split("-")[0]
    underlying = _crypto_key(base)
    if inst_type == "OPTION":
        delta = p.extra.get("deltaBS")
        quote = market.prices.get(underlying)
        if delta in (None, "") or quote is None:
            return None, [f"option_without_delta:{p.position_key}"]
        exposure = market.to_krw(Decimal(delta) * quote.price, quote.currency)
        if exposure is None:
            return None, [f"missing_fx:{p.position_key}"]
        return classified_leaf(account, underlying, classify(underlying), exposure, "estimated",
                               (p.instrument.symbol,)), flags
    if spec.get("ctType") == "linear":
        if p.price is None:
            return None, [f"missing_mark:{p.position_key}"]
        quote_ccy = str(spec.get("settleCcy") or family.split("-")[-1])
        exposure = market.to_krw(p.quantity * ct_val * ct_mult * p.price, quote_ccy)
        usd = p.quantity * ct_val * ct_mult * p.price
    elif spec.get("ctType") == "inverse":
        face_ccy = str(spec.get("ctValCcy") or "USD")
        exposure = market.to_krw(p.quantity * ct_val * ct_mult, face_ccy)
        usd = p.quantity * ct_val * ct_mult
    else:
        return None, [f"unsupported_contract:{p.position_key}"]
    if exposure is None:
        return None, [f"missing_fx:{p.position_key}"]
    quality = "exact"
    reported = p.extra.get("notionalUsd")
    if reported not in (None, "") and Decimal(reported) != 0:
        if abs(abs(usd) - abs(Decimal(reported))) > abs(Decimal(reported)) * NOTIONAL_TOLERANCE:
            quality = "estimated"
            flags.append(f"notional_mismatch:{p.position_key}")
    return classified_leaf(account, underlying, classify(underlying), exposure, quality, (p.instrument.symbol,)), flags


def account_nav(fetch: AccountFetch, market: Market) -> tuple[Decimal | None, Decimal | None]:
    itemized = Decimal(0)
    for p in fetch.positions:
        if p.instrument.kind in DERIVATIVES or p.extra.get("balance_reflected"):
            continue
        value, _ = _position_value(p, market)
        if value is None:
            itemized = None
            break
        itemized += value
    for currency, amount in fetch.cash.items():
        converted = market.to_krw(amount, currency)
        itemized = None if itemized is None or converted is None else itemized + converted
    for currency, amount in fetch.liabilities.items():
        converted = market.to_krw(amount, currency)
        itemized = None if itemized is None or converted is None else itemized - converted
    if fetch.equity_reported:
        total = Decimal(0)
        for currency, amount in fetch.equity_reported.items():
            converted = market.to_krw(amount, currency)
            if converted is None:
                return None, itemized
            total += converted
        return total, itemized
    return itemized, itemized


def value_account(fetch: AccountFetch, market: Market, classify: Callable[[InstrumentKey], Classification | None],
                  compose: Callable[[InstrumentKey], Composition | None]) -> AccountValuation:
    account = fetch.account_id
    nav, itemized = account_nav(fetch, market)
    result = AccountValuation(account, nav)
    for currency, amount in fetch.cash.items():
        converted = market.to_krw(amount, currency)
        if converted is None:
            result.unvalued.append(f"cash:{currency}")
            continue
        entity = f"cash:{currency}"
        result.leaves.append(Leaf(account, entity, Classification(CASH, entity=entity), converted, "exact",
                                  (entity,)))
    for p in fetch.positions:
        if p.extra.get("balance_reflected"):
            continue
        if p.instrument.kind in DERIVATIVES:
            leaf, flags = _derivative_leaf(account, p, market, classify)
            result.flags.extend(flags)
            if leaf is None:
                result.unvalued.append(p.position_key)
            else:
                result.leaves.append(leaf)
            continue
        value, quality = _position_value(p, market)
        if value is None:
            result.unvalued.append(p.position_key)
            continue
        expansion: Expansion = expand(account, p.instrument, value, quality, classify, compose)
        result.leaves.extend(expansion.leaves)
        result.residuals.extend(expansion.residuals)
    for currency, amount in fetch.liabilities.items():
        converted = market.to_krw(amount, currency)
        if converted is None:
            result.unvalued.append(f"liability:{currency}")
        elif converted and currency in FIAT:
            entity = f"cash:{currency}"
            result.leaves.append(Leaf(account, entity, Classification(CASH, entity=entity), -converted, "exact",
                                      (f"liability:{currency}",)))
        elif converted:
            key = _crypto_key(currency)
            result.leaves.append(classified_leaf(account, key, classify(key), -converted, "exact",
                                                 (f"liability:{currency}",)))
    remainder = fetch.detail.get("non_holding_remainder_krw")
    if nav is not None and itemized is not None and fetch.equity_reported:
        remainder = nav - itemized
    if remainder is not None and abs(Decimal(remainder)) > max(REMAINDER_TOLERANCE,
                                                              abs(nav or 0) * REMAINDER_REL_TOLERANCE):
        result.leaves.append(unknown_leaf(account, f"unitemized:{account}", Decimal(remainder),
                                          ("unitemized",), "unitemized_balance"))
    return result
