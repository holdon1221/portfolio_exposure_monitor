from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from decimal import Decimal

from portfolio_monitor.models import InstrumentKey

EQUITY = "Equity"
CRYPTO = "Cryptocurrency"
STABLECOINS = "Stablecoins"
CASH = "Cash"
ETF_CASH = "Cash (ETF-internal)"
ETF_UNITEMIZED = "Unitemized balance (ETF-internal)"
OTHER = "Other"
FX = "FX"
MULTI_ASSET = "Multi-Asset"
INDEX = "Index"
FIXED_INCOME = "Fixed Income"
COMMODITIES = "Commodities"
CASH_EQUIVALENT = "Cash equivalents"
UNKNOWN = "Unknown data"
NON_RISK = frozenset({CASH, ETF_CASH, ETF_UNITEMIZED, CASH_EQUIVALENT, STABLECOINS})
MAX_DEPTH = 5
ONE = Decimal(1)
ZERO = Decimal(0)
QUALITY_RANK = {"exact": 0, "estimated": 1, "approximated": 2}
BASE_LOW, BASE_HIGH = Decimal("0.5"), Decimal(2)


@dataclass(frozen=True)
class Classification:
    asset_class: str
    sector: str | None = None
    industry_group: str | None = None
    industry: str | None = None
    sub_industry: str | None = None
    entity: str | None = None
    fund: bool = False
    country: str | None = None
    index: str | None = None
    maturity: str | None = None
    multiple: Decimal | None = None
    active: bool = False
    named: tuple[str, ...] = ()


@dataclass(frozen=True)
class Component:
    key: InstrumentKey
    kind: str
    weight: Decimal | None
    price_return: Decimal | None = None
    corporate_action: bool = False
    mtm_weight: Decimal | None = None
    quantity: Decimal | None = None
    price_krw: Decimal | None = None


@dataclass(frozen=True)
class Composition:
    source_kind: str
    components: tuple[Component, ...]
    coverage: Decimal = ONE
    fund_return: Decimal | None = None
    multiple: Decimal | None = None
    shares_outstanding: Decimal | None = None
    quality: str | None = None
    index: str | None = None


@dataclass(frozen=True)
class Leaf:
    account: str
    entity: str
    classification: Classification
    exposure: Decimal
    quality: str
    path: tuple[str, ...]
    reason: str | None = None


@dataclass
class Expansion:
    leaves: list[Leaf] = field(default_factory=list)
    residuals: list[tuple[tuple[str, ...], Decimal]] = field(default_factory=list)
    unvalued: list[str] = field(default_factory=list)
    products: set[str] = field(default_factory=set)


def worst(a: str, b: str) -> str:
    return a if QUALITY_RANK.get(a, 1) >= QUALITY_RANK.get(b, 1) else b


def symbol(key: InstrumentKey) -> str:
    return ":".join(part.replace("%", "%25").replace(":", "%3A") for part in (key.kind, key.venue, key.symbol))


def unknown_leaf(account: str, entity: str, value: Decimal, path: tuple[str, ...], reason: str,
                 quality: str = "estimated") -> Leaf:
    return Leaf(account, entity, Classification(UNKNOWN), value, worst(quality, "estimated"), path, reason)


def classified_leaf(account: str, key: InstrumentKey, cls: Classification | None, value: Decimal, quality: str,
                    path: tuple[str, ...]) -> Leaf:
    entity = (cls.entity if cls and cls.entity else None) or symbol(key)
    if cls is None:
        return Leaf(account, entity, Classification(UNKNOWN), value, quality, path, "unclassified")
    if cls.fund:
        value *= cls.multiple
        if cls.asset_class == UNKNOWN:
            leaf = unknown_leaf(account, entity, value, path, "holdings_missing", quality)
            return replace(leaf, classification=replace(leaf.classification, index=cls.index, active=cls.active))
        return Leaf(account, symbol(key), cls, value, worst(quality, "approximated"), path)
    return Leaf(account, entity, cls, value, quality, path)


def _effective_return(component: Component) -> Decimal:
    return ONE if component.corporate_action or component.price_return is None else component.price_return


def _per_share(composition: Composition, component: Component, shares: Decimal | None) -> Decimal | None:
    if shares is None or not composition.shares_outstanding or component.quantity is None \
            or component.price_krw is None:
        return None
    return shares * component.quantity / composition.shares_outstanding * component.price_krw


def _tag_benchmark(leaves: list[Leaf], start: int, fund: Classification | None, index: str | None) -> None:
    active = fund is not None and fund.active
    index = (fund.index if fund else None) or (None if active else index)
    active = active and index is None
    if index or active:
        leaves[start:] = [replace(leaf, classification=replace(leaf.classification, active=active,
                                                               index=index or leaf.classification.index))
                          for leaf in leaves[start:]]


def expand(account: str, key: InstrumentKey, value: Decimal, quality: str,
           classify: Callable[[InstrumentKey], Classification | None],
           compose: Callable[[InstrumentKey], Composition | None],
           path: tuple[str, ...] = (), out: Expansion | None = None, shares: Decimal | None = None,
           products: Callable[[InstrumentKey], object | None] | None = None, in_derivative: bool = False) -> Expansion:
    out = out if out is not None else Expansion()
    here = path + (symbol(key),)
    product = products(key) if products else None
    if in_derivative:
        target = product.classification if product is not None else classify(key)
        if key.kind == "cash" or (target is not None and target.asset_class in NON_RISK) or \
                (target is None and compose(key) is None):
            out.unvalued.append("/".join(here))
            return out
    if product is not None:
        leaf_quality = worst(quality, "approximated") if product.type == "covered_call" else quality
        cls = replace(product.classification, fund=True)
        listed = classify(key) if cls.index is None else None
        if listed is not None:
            cls = replace(cls, index=listed.index, active=listed.active)
        out.leaves.append(Leaf(account, symbol(key), cls,
                               value * product.multiple, leaf_quality, here))
        out.products.add(product.ref)
        return out
    composition = compose(key)
    if composition is None:
        cls = classify(key)
        if cls is not None and cls.fund and cls.multiple is None:
            out.unvalued.append("/".join(here))
        else:
            out.leaves.append(classified_leaf(account, key, cls, value, quality, here))
        return out
    if symbol(key) in path or len(path) >= MAX_DEPTH:
        out.leaves.append(unknown_leaf(account, symbol(key), value, here, "cycle", quality))
        return out
    disclosed_derivatives = any(c.kind == "derivative" for c in composition.components)
    approximated = composition.multiple is not None and not disclosed_derivatives
    scale = composition.multiple if approximated else ONE
    base_return = composition.fund_return
    if not base_return:
        physical = [c for c in composition.components if c.kind != "derivative"]
        disclosed = sum((c.weight for c in physical), ZERO)
        estimate = sum((c.weight * _effective_return(c) for c in physical), ZERO) + max(ZERO, ONE - disclosed)
        base_return = estimate if BASE_LOW <= estimate <= BASE_HIGH else None
    physical, start = ZERO, len(out.leaves)
    for component in composition.components:
        exact_value = None if approximated else _per_share(composition, component, shares)
        use_exact = exact_value is not None and not component.corporate_action
        unknown = not use_exact and component.weight is None
        if unknown:
            out.unvalued.append("/".join(here + (symbol(component.key),)))
        elif use_exact:
            child, child_quality = exact_value, worst(quality, composition.quality or quality)
            child_shares = None if component.kind == "derivative" else \
                shares * component.quantity / composition.shares_outstanding
        else:
            drift = ONE
            if base_return:
                drift = _effective_return(component) / base_return
            child = value * scale * component.weight * drift
            child_quality = worst(quality, "approximated" if approximated else "estimated")
            child_shares = None
        if not unknown and in_derivative and component.kind == "cash":
            out.unvalued.append("/".join(here + (symbol(component.key),)))
            unknown = True
        if unknown:
            pass
        elif component.kind == "cash":
            unitemized = component.key.kind == "unitemized"
            entity = f"{'unitemized' if unitemized else 'cash'}:{component.key.symbol}"
            out.leaves.append(Leaf(account, entity, Classification(ETF_UNITEMIZED if unitemized else ETF_CASH,
                                                                   entity=entity), child, child_quality,
                                   here + (entity,)))
        else:
            expand(account, component.key, child, child_quality, classify, compose, here, out, child_shares,
                   products, in_derivative or component.kind == "derivative")
        if approximated:
            continue
        if component.kind == "derivative":
            if component.mtm_weight is not None:
                physical += value * component.mtm_weight / (composition.fund_return or ONE)
        else:
            physical += child
    uncovered = value * max(ZERO, ONE - composition.coverage)
    if uncovered:
        out.leaves.append(unknown_leaf(account, symbol(key), uncovered, here, "holdings_incomplete",
                                       "approximated" if approximated else quality))
    if not approximated:
        residual = value - physical - uncovered
        if residual:
            out.residuals.append((here, residual))
    _tag_benchmark(out.leaves, start, classify(key), composition.index)
    return out
