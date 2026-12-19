from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal

from portfolio_monitor.models import InstrumentKey

EQUITY = "Equity"
CRYPTO = "Cryptocurrency"
STABLECOINS = "Stablecoins"
CASH = "Cash"
ETF_CASH = "Cash (ETF-internal)"
OTHER = "Other"
UNKNOWN = "Unknown data"
NON_RISK = frozenset({CASH, ETF_CASH})
MAX_DEPTH = 5
ONE = Decimal(1)


@dataclass(frozen=True)
class Classification:
    asset_class: str
    sector: str | None = None
    industry_group: str | None = None
    industry: str | None = None
    sub_industry: str | None = None
    entity: str | None = None


@dataclass(frozen=True)
class Component:
    key: InstrumentKey
    kind: str
    weight: Decimal
    price_return: Decimal | None = None
    corporate_action: bool = False


@dataclass(frozen=True)
class Composition:
    source_kind: str
    components: tuple[Component, ...]
    coverage: Decimal = ONE
    fund_return: Decimal | None = None
    multiple: Decimal | None = None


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


def _symbol(key: InstrumentKey) -> str:
    return f"{key.kind}:{key.venue}:{key.symbol}"


def unknown_leaf(account: str, entity: str, value: Decimal, path: tuple[str, ...], reason: str) -> Leaf:
    return Leaf(account, entity, Classification(UNKNOWN), value, "estimated", path, reason)


def classified_leaf(account: str, key: InstrumentKey, cls: Classification | None, value: Decimal, quality: str,
                    path: tuple[str, ...]) -> Leaf:
    entity = (cls.entity if cls and cls.entity else None) or _symbol(key)
    if cls is None:
        return unknown_leaf(account, entity, value, path, "unclassified")
    return Leaf(account, entity, cls, value, quality, path)


def expand(account: str, key: InstrumentKey, value: Decimal, quality: str,
           classify: Callable[[InstrumentKey], Classification | None],
           compose: Callable[[InstrumentKey], Composition | None],
           path: tuple[str, ...] = (), out: Expansion | None = None) -> Expansion:
    out = out if out is not None else Expansion()
    here = path + (_symbol(key),)
    composition = compose(key)
    if composition is None:
        out.leaves.append(classified_leaf(account, key, classify(key), value, quality, here))
        return out
    if _symbol(key) in path or len(path) >= MAX_DEPTH:
        out.leaves.append(unknown_leaf(account, _symbol(key), value, here, "cycle"))
        return out
    approximated = composition.multiple is not None
    scale = composition.multiple if approximated else ONE
    fund_return = composition.fund_return
    physical = Decimal(0)
    for component in composition.components:
        estimated = component.corporate_action or component.price_return is None or (
            not approximated and fund_return is None)
        drift = ONE if component.corporate_action or component.price_return is None else component.price_return
        if not approximated and fund_return is not None:
            drift = drift / fund_return
        child = value * scale * component.weight * drift
        child_quality = "approximated" if approximated else ("estimated" if estimated or quality != "exact"
                                                             else quality)
        if component.kind == "cash":
            entity = f"cash:{component.key.symbol}"
            out.leaves.append(Leaf(account, entity, Classification(ETF_CASH, entity=entity), child, child_quality,
                                   here + (entity,)))
        elif component.kind == "derivative":
            expand(account, component.key, child, child_quality, classify, compose, here, out)
            continue
        else:
            expand(account, component.key, child, child_quality, classify, compose, here, out)
        if not approximated:
            physical += child
    uncovered = value * scale * max(Decimal(0), ONE - composition.coverage)
    if uncovered:
        out.leaves.append(unknown_leaf(account, _symbol(key), uncovered, here, "holdings_incomplete"))
    if not approximated:
        residual = value - physical - uncovered
        if residual:
            out.residuals.append((here, residual))
    return out
