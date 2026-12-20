from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal


from portfolio_monitor.adapters.common import ParseError, num
from portfolio_monitor.exposure.lookthrough import (
    CASH,
    CRYPTO,
    FX,
    STABLECOINS,
    NON_RISK,
    Classification,
    Composition,
    Leaf,
    classified_leaf,
    expand,
    unknown_leaf,
)
from portfolio_monitor.models import AccountFetch, FetchStatus, InstrumentKey, Position, fiat_code

DERIVATIVES = frozenset({"swap", "futures", "option"})
NOTIONAL_TOLERANCE = Decimal("0.005")
REMAINDER_TOLERANCE = Decimal("1000")
PROVIDER_REL_TOLERANCE = Decimal("0.0005")
REVALUED_REL_TOLERANCE = Decimal("0.005")
def currency_kind(code: str | None, classify, typed: bool) -> str | None:
    if not code or code in ("unknown", "unattributed"):
        return None
    if fiat_code(code):
        return "fiat"
    cls = classify(_crypto_key(code)) if typed else None
    if cls is not None and cls.asset_class == STABLECOINS:
        return "stablecoin"
    return "crypto" if cls is not None and cls.asset_class == CRYPTO else None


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
        if rate is None:
            rate = self.fx.get(fiat_code(currency) or "")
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
    products: set[str] = field(default_factory=set)


def _crypto_key(code: str) -> InstrumentKey:
    return InstrumentKey("asset", "CRYPTO", code)


def _valuations(p: Position, market: Market) -> Iterator[tuple]:
    quantity_known = p.extra.get("quantity_reported", True) and p.extra.get("currency_reported", True)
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
                  peg: str | None = None, ckind: str | None = None) -> None:
    row = result.currencies.setdefault(f"{code}|{kind}", {"currency": code, "kind": kind, "peg": peg,
                                                          "iso": fiat_code(code), "currency_kind": ckind,
                                                          "native": Decimal(0), "krw": Decimal(0)})
    if krw is None or (native is None or ckind is None) and kind != "unattributed":
        result.currency_complete = False
    row["krw"] = None if krw is None or row["krw"] is None else row["krw"] + krw
    row["native"] = None if native is None or row["native"] is None else row["native"] + native


def _code_kind(code: str, classify, typed: bool) -> tuple[str, str | None, str | None]:
    ckind = currency_kind(code, classify, typed)
    return ckind or "unknown", "USD" if ckind == "stablecoin" else None, ckind


def _holding_currency(p: Position, market: Market, classify) -> tuple:
    value, _, currency, native, basis = _source(_valuations(p, market))
    if p.extra.get("currency_reported") is False:
        return value, None, "unknown", None, None, None
    if p.instrument.kind == "asset" and value is not None and basis == "quantity":
        kind, peg, ckind = _code_kind(p.instrument.symbol, classify, True)
        return value, p.instrument.symbol, kind, peg, p.quantity, ckind
    return value, currency, "security", None, native, currency_kind(currency, classify, False)


def _fx_legs(account: str, p: Position, market: Market, classify) -> tuple[Leaf | None, list[dict]]:
    symbol = p.instrument.symbol.upper()
    base, quote = symbol.split("/", 1) if symbol.count("/") == 1 else (symbol[:3], symbol[3:])
    if not base or not quote or "/" not in symbol and len(symbol) != 6 or p.price is None or p.price <= 0 or not p.extra.get("quantity_reported", True):
        return None, []
    base_krw, quote_krw = market.to_krw(p.quantity, base), market.to_krw(-p.quantity * p.price, quote)
    legs = [{"position": p.position_key, "pair": f"{base}/{quote}", "currency": code, "native": native, "krw": krw,
             "currency_kind": currency_kind(code, classify, False), "iso": fiat_code(code)}
            for code, native, krw in ((base, p.quantity, base_krw), (quote, -p.quantity * p.price, quote_krw))]
    entity = f"{base}/{quote}"
    if base_krw is None or quote_krw is None:
        return None, legs
    return Leaf(account, entity, Classification(FX, entity=entity), base_krw, "estimated", (p.position_key,)), legs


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
        return classified_leaf(account, underlying, _risk_class(classify, underlying), exposure, "estimated",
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
    return classified_leaf(account, underlying, _risk_class(classify, underlying), exposure, quality,
                           (p.instrument.symbol,)), flags


def value_account(fetch: AccountFetch, market: Market, classify: Callable[[InstrumentKey], Classification | None],
                  compose: Callable[[InstrumentKey], Composition | None],
                  products: Callable[[InstrumentKey], object | None] | None = None) -> AccountValuation:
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
        kind, peg, ckind = _code_kind(currency, classify, False)
        _add_currency(result, currency, kind, amount, value, peg, ckind)
    for (currency, amount), value in zip(fetch.liabilities.items(), debt_values):
        kind, peg, ckind = _code_kind(currency, classify, bool(fetch.detail.get("crypto_exchange")))
        _add_currency(result, currency, kind, -amount, value, peg, ckind)
    for p in nav_positions:
        value, code, kind, peg, native, ckind = _holding_currency(p, market, classify)
        if code is None or ckind is None:
            result.currency_complete = False
        _add_currency(result, code or "unknown", kind, native, value, peg, ckind)
    if fetch.detail.get("cash_currency_reported") is False:
        result.currency_complete = False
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
            leaf, legs = _fx_legs(account, p, market, classify)
            result.fx_legs.extend(legs)
            if any(leg["currency_kind"] is None for leg in legs):
                result.currency_complete = False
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
                           shares=p.quantity if p.extra.get("quantity_reported", True) else None, products=products)
        result.products |= expansion.products
        result.leaves.extend(expansion.leaves)
        result.residuals.extend(((p.position_key,) + path, r) for path, r in expansion.residuals)
        result.unvalued.extend(f"{p.position_key}:{item}" for item in expansion.unvalued)
    for currency, value in zip(fetch.liabilities, debt_values):
        if value is None:
            result.unvalued.append(f"liability:{currency}")
        elif value and fiat_code(currency):
            entity = f"cash:{currency}"
            result.leaves.append(Leaf(account, entity, Classification(CASH, entity=entity), value, "exact",
                                      (f"liability:{currency}",)))
        elif value and fetch.detail.get("crypto_exchange"):
            key = _crypto_key(currency)
            result.leaves.append(classified_leaf(account, key, classify(key), value, "exact",
                                                 (f"liability:{currency}",)))
        elif value:
            result.leaves.append(unknown_leaf(account, f"liability:{currency}", value, (f"liability:{currency}",),
                                              "unknown_currency", "exact"))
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
