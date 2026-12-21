from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal

from portfolio_monitor.adapters.common import ParseError, num, valid_swap_spec
from portfolio_monitor.exposure.lookthrough import (
    CASH,
    CRYPTO,
    NON_RISK,
    Classification,
    Composition,
    Leaf,
    classified_leaf,
    expand,
    unknown_leaf,
)
from portfolio_monitor.models import AccountFetch, FetchStatus, InstrumentKey, Position

DERIVATIVES = frozenset({"swap", "futures", "option", "unsupported"})
NOTIONAL_TOLERANCE = Decimal("0.005")
MAX_NOTIONAL_KRW = Decimal(10) ** 18
REMAINDER_TOLERANCE = Decimal("1000")
PROVIDER_REL_TOLERANCE = Decimal("0.0005")
REVALUED_REL_TOLERANCE = Decimal("0.005")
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
    nav_quality: str
    leaves: list[Leaf] = field(default_factory=list)
    residuals: list[tuple[tuple[str, ...], Decimal]] = field(default_factory=list)
    unvalued: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    derivatives: list[dict] = field(default_factory=list)
    products: set[str] = field(default_factory=set)
    nav_inputs_exact: bool = True


def _crypto_key(code: str) -> InstrumentKey:
    return InstrumentKey("asset", "CRYPTO", code)


def _valuations(p: Position, market: Market) -> Iterator[tuple[Decimal | None, str]]:
    quantity_known = p.extra.get("quantity_reported", True)
    quote = market.prices.get(p.instrument)
    if quote is not None and quantity_known:
        yield market.to_krw(p.quantity * quote.price, quote.currency), (
            "exact" if quote.quality in ("live", "nav") else "estimated")
    if p.instrument.kind == "asset" and quantity_known:
        yield market.to_krw(p.quantity, p.instrument.symbol), "exact"
    if p.price is not None and p.currency and quantity_known:
        yield market.to_krw(p.quantity * p.price, p.currency), "estimated"
    yield from _provider_values(p, market)


def _provider_values(p: Position, market: Market) -> Iterator[tuple[Decimal | None, str]]:
    if p.extra.get("value_krw") is not None:
        yield Decimal(p.extra["value_krw"]), "estimated"
    if p.market_value is not None and p.currency:
        yield market.to_krw(p.market_value, p.currency), "estimated"


def _first(values: Iterator[tuple[Decimal | None, str]]) -> tuple[Decimal | None, str]:
    for value, quality in values:
        if value is not None:
            return value, quality
    return None, "missing"


def _in_nav(p: Position) -> bool:
    return p.instrument.kind not in DERIVATIVES and not p.extra.get("balance_reflected")


def _sum(values: list[Decimal | None]) -> Decimal | None:
    return None if any(v is None for v in values) else sum(values, Decimal(0))


def _risk_class(classify, key: InstrumentKey) -> Classification | None:
    cls = classify(key)
    if cls is not None and cls.asset_class in NON_RISK:
        return Classification(CRYPTO, entity=cls.entity or key.symbol)
    return cls


def _derivative_leaf(account: str, p: Position, market: Market,
                     classify: Callable[[InstrumentKey], Classification | None]) -> tuple[Leaf | None, list[str]]:
    spec = p.extra.get("spec") or {}
    inst_type = p.extra.get("instType", p.instrument.kind.upper())
    family = str(spec.get("instFamily") or spec.get("uly") or p.instrument.symbol)
    underlying = _crypto_key(family.split("-")[0])
    if inst_type != "SWAP":
        return None, [f"unsupported_product:{p.position_key}"]
    if not valid_swap_spec(spec):
        return None, [f"missing_contract_spec:{p.position_key}"]
    if spec["ctType"] == "linear" and p.price is None:
        return None, [f"missing_mark:{p.position_key}"]
    try:
        size = p.quantity * num(spec["ctVal"], "ctVal") * num(spec["ctMult"], "ctMult")
        if spec["ctType"] == "linear":
            exposure, quality = _collateral_krw(size * p.price, spec["settleCcy"], market)
        else:
            exposure, quality = _collateral_krw(size, spec["ctValCcy"], market)
    except ArithmeticError:
        return None, [f"invalid_contract_value:{p.position_key}"]
    if exposure is not None and (abs(exposure) > MAX_NOTIONAL_KRW or (exposure == 0 and p.quantity != 0)):
        return None, [f"invalid_contract_value:{p.position_key}"]
    if exposure is None:
        return None, [f"missing_fx:{p.position_key}"]
    flags = []
    reported, usd_rate = p.extra.get("notionalUsd"), market.fx.get("USD")
    try:
        reported = None if reported in (None, "") else num(reported, "notionalUsd")
    except ParseError:
        reported = None
        flags.append(f"notional_unparsed:{p.position_key}")
    if reported is not None and reported != 0:
        try:
            mismatch = None if usd_rate is None else \
                abs(abs(exposure / usd_rate) - abs(Decimal(reported))) > abs(Decimal(reported)) * NOTIONAL_TOLERANCE
        except ArithmeticError:
            mismatch = None
        if mismatch is None:
            flags.append(f"notional_unchecked:{p.position_key}")
        elif mismatch:
            quality = "estimated"
            flags.append(f"notional_mismatch:{p.position_key}")
    return classified_leaf(account, underlying, _risk_class(classify, underlying), exposure, quality,
                           (p.instrument.symbol,)), flags


def _collateral_krw(amount: Decimal, currency: str | None, market: Market) -> tuple[Decimal | None, str]:
    if currency is None:
        return None, "exact"
    direct = market.to_krw(amount, currency)
    quote = market.prices.get(_crypto_key(currency))
    if direct is not None or quote is None:
        return direct, "exact"
    return market.to_krw(amount * quote.price, quote.currency), "exact" if quote.quality in ("live", "nav") else "estimated"


def _derivative_row(p: Position, leaf: Leaf | None, market: Market) -> dict:
    notional = leaf.exposure if leaf is not None else None
    cross = p.extra.get("mgnMode") == "cross"
    assigned = None if cross else p.margin
    requirement = p.extra.get("imr") if p.extra.get("imr") is not None else (
        p.margin if cross and p.margin is not None else None)
    currency = next((c for c in (p.currency, (p.extra.get("spec") or {}).get("settleCcy"))
                     if isinstance(c, str) and c), None)
    isolated = p.extra.get("mgnMode") == "isolated"
    try:
        margin = _collateral_krw(assigned, currency, market)[0] if assigned is not None else None
        leverage = abs(notional) / margin if isolated and notional is not None and margin is not None and margin > 0 \
            else None
    except ArithmeticError:
        margin = leverage = None
    return {"position": p.position_key, "type": p.extra.get("instType", p.instrument.kind.upper()),
            "side": None if p.quantity == 0 else ("long" if p.quantity > 0 else "short"),
            "notional_krw": notional, "configured_leverage": p.extra.get("lever"), "margin": assigned,
            "margin_currency": currency, "margin_krw": margin, "margin_mode": p.extra.get("mgnMode"),
            "initial_margin_requirement": requirement,
            "upnl": p.upnl, "position_leverage": leverage}


def value_account(fetch: AccountFetch, market: Market, classify: Callable[[InstrumentKey], Classification | None],
                  compose: Callable[[InstrumentKey], Composition | None],
                  products: Callable[[InstrumentKey], object | None] | None = None) -> AccountValuation:
    account = fetch.account_id
    if fetch.status is not FetchStatus.OK:
        return AccountValuation(account, None, "missing")
    cash_values = [market.to_krw(a, c) for c, a in fetch.cash.items()]
    debt_values = [None if (v := market.to_krw(a, c)) is None else -v for c, a in fetch.liabilities.items()]
    nav_positions = [p for p in fetch.positions if _in_nav(p)]
    nav_values = [_first(_valuations(p, market)) for p in nav_positions]
    revalued = _sum([value for value, _ in nav_values] + cash_values + debt_values)
    provider = _sum([_first(_provider_values(p, market))[0] for p in nav_positions] + cash_values + debt_values)
    if fetch.equity_reported:
        nav = _sum([market.to_krw(a, c) for c, a in fetch.equity_reported.items()])
    else:
        nav = revalued
    result = AccountValuation(account, nav, fetch.nav_quality.value if nav is not None else "missing")
    result.nav_inputs_exact = bool(fetch.equity_reported) or all(q == "exact" for _, q in nav_values)
    for currency, value in zip(fetch.cash, cash_values):
        if value is None:
            result.unvalued.append(f"cash:{currency}")
            continue
        entity = f"cash:{currency}"
        result.leaves.append(Leaf(account, entity, Classification(CASH, entity=entity), value, "exact", (entity,)))
    for p in fetch.positions:
        if p.extra.get("balance_reflected") or p.extra.get("wallet") == "trading_upl":
            continue
        if p.instrument.kind in DERIVATIVES:
            leaf, flags = _derivative_leaf(account, p, market, classify)
            result.flags.extend(flags)
            result.derivatives.append(_derivative_row(p, leaf, market))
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
                           shares=p.quantity if p.extra.get("quantity_reported", True) else None, products=products)
        result.products |= expansion.products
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
