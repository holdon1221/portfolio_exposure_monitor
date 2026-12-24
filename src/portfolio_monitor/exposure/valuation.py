from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal

from portfolio_monitor.adapters.common import ParseError, num, valid_swap_spec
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

DERIVATIVES = frozenset({"swap", "futures", "option", "unsupported"})
NOTIONAL_TOLERANCE = Decimal("0.005")
MAX_NOTIONAL_KRW = Decimal(10) ** 18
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
    quotes: tuple[tuple[str, str], ...] = ()

    def fx_rate(self, currency: str | None) -> Decimal | None:
        for code in (currency, fiat_code(currency)):
            rate = self.fx.get(code) if code else None
            if rate is not None and rate.is_finite() and rate > 0:
                return rate
        return None

    def to_krw(self, amount: Decimal, currency: str | None) -> Decimal | None:
        rate = self.fx_rate(currency)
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
    derivatives: list[dict] = field(default_factory=list)
    products: set[str] = field(default_factory=set)
    nav_inputs_exact: bool = True
    holdings: list[tuple[InstrumentKey, Decimal | None]] = field(default_factory=list)
    balances: list[tuple[InstrumentKey, Decimal | None]] = field(default_factory=list)
    contracts: list[tuple[InstrumentKey, Decimal | None, str | None]] = field(default_factory=list)


def _crypto_key(code: str) -> InstrumentKey:
    return InstrumentKey("asset", "CRYPTO", code)


def _cash_key(code: str) -> InstrumentKey:
    return InstrumentKey("cash", "FIAT", fiat_code(code) or code)


def _contract_reason(p: Position, leaf: Leaf | None, flags: list[str]) -> str | None:
    spec = p.extra.get("spec") or {}
    if p.instrument.kind != "swap":
        return "unsupported_contract"
    if not valid_swap_spec(spec):
        return "missing_contract_spec"
    if spec["ctType"] != "linear":
        return "inverse_contract"
    if p.instrument.symbol != f"{spec.get('ctValCcy')}-{spec['settleCcy']}-SWAP" or spec["settleCcy"] != "USDT":
        return "unsupported_contract"
    if leaf is None:
        return "unvalued"
    return "notional_mismatch" if any(f.startswith(("notional_mismatch", "notional_unparsed")) for f in flags) else None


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


def _provider_values(p: Position, market: Market, *, reconcile: bool = False) -> Iterator[tuple]:
    currency = p.currency if p.extra.get("currency_reported", True) else None
    amount = p.market_value if currency else None
    krw = p.extra.get("value_krw")
    values = (
        (market.to_krw(amount, currency) if amount is not None else None, "estimated", currency, amount, "provider"),
        (Decimal(krw) if krw is not None else None, "estimated", currency, amount, "provider"),
    )
    yield from reversed(values) if reconcile else values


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
                                                          "native": None, "krw": None, "native_partial": False,
                                                          "krw_partial": False})
    if krw is None or (native is None or ckind is None) and kind != "unattributed":
        result.currency_complete = False
    add_known(row, "krw", krw)
    if kind != "unattributed":
        add_known(row, "native", native)


def add_known(row: dict, name: str, value: Decimal | None, partial: bool = False) -> None:
    if value is not None:
        row[name] = value if row[name] is None else row[name] + value
    row[f"{name}_partial"] = row.get(f"{name}_partial", False) or partial or value is None


def _code_kind(code: str, classify, typed: bool) -> tuple[str, str | None, str | None]:
    ckind = currency_kind(code, classify, typed)
    return ckind or "unknown", "USD" if ckind == "stablecoin" else None, ckind


def _holding_currency(p: Position, market: Market, classify) -> tuple:
    value, _, currency, native, basis = _source(_valuations(p, market))
    if p.extra.get("currency_reported") is False:
        return value, None, "unknown", None, None, None
    if p.instrument.kind == "asset" and (value is not None and basis == "quantity"
                                         or value is None and currency in (None, p.instrument.symbol)):
        kind, peg, ckind = _code_kind(p.instrument.symbol, classify, True)
        return value, p.instrument.symbol, kind, peg, p.quantity if p.extra.get("quantity_reported", True) else None, ckind
    reported = p.currency if isinstance(p.currency, str) and p.currency else None
    canonical = fiat_code(reported) or reported if reported is not None else None
    if value is None and reported and p.market_value is not None:
        currency, native = reported, p.market_value
    elif value is not None and p.instrument.kind != "asset" and canonical and canonical != (fiat_code(currency) or currency):
        rate = market.fx_rate(reported)
        currency, native = canonical, value / rate if rate is not None else p.market_value
    ckind = currency_kind(currency, classify, p.instrument.kind == "asset")
    if ckind == "crypto":
        ckind = None
    return value, currency, "security", "USD" if ckind == "stablecoin" else None, native, ckind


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
    if inst_type != "SWAP":
        return None, [f"unsupported_product:{p.position_key}"]
    if not valid_swap_spec(spec):
        return None, [f"missing_contract_spec:{p.position_key}"]
    if spec["ctType"] == "linear" and p.price is None:
        return None, [f"missing_mark:{p.position_key}"]
    try:
        size = p.quantity * num(spec["ctVal"], "ctVal") * num(spec["ctMult"], "ctMult")
        native, currency = (size * p.price, spec["settleCcy"]) if spec["ctType"] == "linear" else (size, spec["ctValCcy"])
        exposure, quality = _collateral_krw(native, currency, market)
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
        in_dollars = "USD" in (fiat_code(currency), _code_kind(currency, classify, True)[1])
        try:
            dollars = native if in_dollars else None if usd_rate is None else exposure / usd_rate
            mismatch = None if dollars is None else \
                abs(abs(dollars) - abs(reported)) > abs(reported) * NOTIONAL_TOLERANCE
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
    reported_cash = {c: Decimal(str(v)) for c, v in (fetch.detail.get("cash_krw") or {}).items()}
    cash_values = [value if (value := market.to_krw(a, c)) is not None else reported_cash.get(c)
                   for c, a in fetch.cash.items()]
    debt_values = [None if (v := market.to_krw(a, c)) is None else -v for c, a in fetch.liabilities.items()]
    nav_positions = [p for p in fetch.positions if _in_nav(p)]
    unconverted = {code: Decimal(str(krw)) for code, krw in (fetch.detail.get("unconverted_cash") or {}).items()}
    nav_values = [_first(_valuations(p, market)) for p in nav_positions]
    revalued = _sum([value for value, _ in nav_values] + cash_values + debt_values + list(unconverted.values()))
    provider_cash = [reported_cash.get(c, v) for c, v in zip(fetch.cash, cash_values)]
    provider = _sum([_first(_provider_values(p, market, reconcile=True))[0] for p in nav_positions] + provider_cash + debt_values
                    + list(unconverted.values()))
    if fetch.equity_reported:
        nav = _sum([market.to_krw(a, c) for c, a in fetch.equity_reported.items()])
    else:
        nav = revalued
    result = AccountValuation(account, nav, fetch.nav_quality.value if nav is not None else "missing")
    result.holdings = [(p.instrument, value) for p, (value, _) in zip(nav_positions, nav_values)]
    result.holdings += [(p.instrument, None) for p in fetch.positions
                        if p.instrument.kind in DERIVATIVES or p.instrument.kind == "fx"]
    result.balances = [(_cash_key(c), v) for c, v in [*zip(fetch.cash, cash_values), *unconverted.items()]]
    result.balances += [(_crypto_key(c) if fetch.detail.get("crypto_exchange") and not fiat_code(c) else _cash_key(c), v)
                        for c, v in zip(fetch.liabilities, debt_values)]
    for currency, amount, value in zip(fetch.cash, fetch.cash.values(), cash_values):
        kind, peg, ckind = _code_kind(currency, classify, False)
        _add_currency(result, currency, kind, amount, value, peg, ckind)
    for currency, krw in unconverted.items():
        kind, peg, ckind = _code_kind(currency, classify, False)
        _add_currency(result, currency, kind, None, krw, peg, ckind)
    for (currency, amount), value in zip(fetch.liabilities.items(), debt_values):
        kind, peg, ckind = _code_kind(currency, classify, bool(fetch.detail.get("crypto_exchange")))
        _add_currency(result, currency, kind, -amount, value, peg, ckind)
    for p in nav_positions:
        value, code, kind, peg, native, ckind = _holding_currency(p, market, classify)
        if code is None or ckind is None:
            result.currency_complete = False
        _add_currency(result, code or "unknown", kind, native, value, peg, ckind)
    if fetch.detail.get("cash_currency_reported") is False or \
            fetch.detail.get("reconciliation", {}).get("foreign_values_in_krw") is False:
        result.currency_complete = False
    if nav is not None and revalued is not None and nav != revalued:
        _add_currency(result, "unattributed", "unattributed", None, nav - revalued)
    elif nav is None or revalued is None:
        result.currency_complete = False
    result.nav_inputs_exact = bool(fetch.equity_reported) or all(q == "exact" for _, q in nav_values)
    for currency, value in zip(fetch.cash, cash_values):
        if value is None:
            result.unvalued.append(f"cash:{currency}")
            continue
        entity = f"cash:{currency}"
        result.leaves.append(Leaf(account, entity, Classification(CASH, entity=entity), value, "exact", (entity,)))
    for currency, krw in unconverted.items():
        entity = f"cash:{currency}"
        result.leaves.append(Leaf(account, entity, Classification(CASH, entity=entity), krw, "exact", (entity,)))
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
            result.derivatives.append(_derivative_row(p, leaf, market))
            result.contracts.append((p.instrument, leaf.exposure if leaf else None, _contract_reason(p, leaf, flags)))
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
