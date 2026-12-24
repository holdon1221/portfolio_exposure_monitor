from __future__ import annotations

from decimal import Decimal

from portfolio_monitor.classification.taxonomy import SECTORS
from portfolio_monitor.exposure.lookthrough import CASH, CASH_EQUIVALENT, COMMODITIES, EQUITY, ETF_CASH, \
    ETF_UNITEMIZED, FIXED_INCOME, FX, INDEX, NON_RISK, STABLECOINS, UNKNOWN, Leaf, worst

DIMENSIONS = ("asset_class", "sector", "industry_group", "industry", "sub_industry", "entity", "index", "country")
LEVELS = ("sector", "industry_group", "industry", "sub_industry")
HUNDRED = Decimal(100)
UNASSIGNED = "unassigned"
NO_INDEX = "no_index"
INDEX_MISSING = "index_missing"
METHOD = "product-exposure-v2"
ZERO = Decimal(0)
CATEGORY = "category"
AMOUNTS = ("long", "short", "long_pct", "short_pct", "net_pct", "gross_pct", "net_pct_of_known", "gross_pct_of_known")


def _bucket_key(leaf: Leaf, dimension: str) -> tuple[str, str]:
    c = leaf.classification
    if dimension == "asset_class":
        return c.asset_class, c.asset_class
    if dimension == "entity":
        return leaf.entity, leaf.entity
    if dimension == "country":
        return c.country or UNASSIGNED, c.country or UNASSIGNED
    if dimension == "index":
        direct = not c.fund and len(leaf.path) == 1 and c.asset_class != UNKNOWN
        value = c.index or (NO_INDEX if c.active or direct else INDEX_MISSING)
        return value, value
    if c.entity and (c.asset_class == INDEX or c.fund and c.asset_class in (COMMODITIES, FX)):
        return f"{c.asset_class} > {c.entity}", c.entity
    if c.asset_class == FIXED_INCOME and c.maturity:
        return f"{FIXED_INCOME} > {c.maturity}", c.maturity
    if c.asset_class != EQUITY:
        return c.asset_class, c.asset_class
    parts: list[str] = []
    for level in LEVELS[: LEVELS.index(dimension) + 1]:
        value = getattr(c, level)
        if value is None:
            parts.append("unspecified" if parts else f"{EQUITY} unclassified")
            break
        parts.append(value)
    return " > ".join(parts), parts[-1]


def _ratio(amount: Decimal, nav: Decimal | None) -> Decimal | None:
    return None if nav is None or nav <= 0 else amount / nav * HUNDRED


def aggregate(leaves: list[Leaf], nav: Decimal | None, nav_complete: bool, unvalued: list[str] = (),
              derivatives: list[dict] = (), nav_exact: bool = True, accounts_complete: bool = True,
              currencies: dict | None = None, fx_legs: list[dict] = (), currency_complete: bool = False) -> dict:
    ratio_nav = nav if nav_complete else None
    risk = [leaf for leaf in leaves if leaf.classification.asset_class not in NON_RISK]
    long = sum((leaf.exposure for leaf in risk if leaf.exposure > 0), ZERO)
    short = sum((-leaf.exposure for leaf in risk if leaf.exposure < 0), ZERO)
    dimensions: dict[str, dict[str, dict]] = {}
    for dimension in DIMENSIONS:
        buckets: dict[str, dict] = {}
        for leaf in risk:
            key, label = _bucket_key(leaf, dimension)
            b = buckets.setdefault(key, {"label": label, "long": ZERO, "short": ZERO, "quality": "exact"})
            if dimension == "entity":
                path = _bucket_key(leaf, "sub_industry")[0]
                b.setdefault("path", path)
                b.setdefault("asset_class", leaf.classification.asset_class)
                split = b.setdefault("paths", {}).setdefault(path, {"long": ZERO, "short": ZERO})
                split["long" if leaf.exposure > 0 else "short"] += abs(leaf.exposure)
            if leaf.exposure > 0:
                b["long"] += leaf.exposure
            else:
                b["short"] -= leaf.exposure
            b["quality"] = worst(b["quality"], leaf.quality)
        for b in buckets.values():
            b["net"] = b["long"] - b["short"]
            b["gross"] = b["long"] + b["short"]
            b["long_pct"] = _ratio(b["long"], ratio_nav)
            b["short_pct"] = _ratio(b["short"], ratio_nav)
            b["net_pct"] = _ratio(b["net"], ratio_nav)
            b["gross_pct"] = _ratio(b["gross"], ratio_nav)
            b["net_pct_of_known"] = _ratio(b["net"], nav)
            b["gross_pct_of_known"] = _ratio(b["gross"], nav)
        dimensions[dimension] = buckets
    total_abs = sum((abs(leaf.exposure) for leaf in risk), ZERO)
    unknown_abs = sum((abs(leaf.exposure) for leaf in risk if leaf.classification.asset_class == UNKNOWN), ZERO)
    unclassified_equity = sum((abs(leaf.exposure) for leaf in risk if leaf.classification.asset_class == EQUITY
                               and leaf.classification.sector is None), ZERO)
    classified_abs = total_abs - unknown_abs - unclassified_equity
    known = [leaf for leaf in risk if leaf.classification.asset_class != UNKNOWN]
    product_level = sum((abs(leaf.exposure) for leaf in known if leaf.classification.fund), ZERO)
    look_through = sum((abs(leaf.exposure) for leaf in known if not leaf.classification.fund and len(leaf.path) > 1),
                       ZERO)
    cash = sum((leaf.exposure for leaf in leaves if leaf.classification.asset_class == CASH), ZERO)
    stablecoins = sum((leaf.exposure for leaf in leaves if leaf.classification.asset_class == STABLECOINS), ZERO)
    equivalents = sum((leaf.exposure for leaf in leaves if leaf.classification.asset_class == CASH_EQUIVALENT), ZERO)
    futures = [d for d in derivatives if d.get("type") == "SWAP"]
    futures_valued = all(d.get("notional_krw") is not None for d in futures)
    return {
        "currencies": {key: {**row, "pct_nav": None if row["krw"] is None or row.get("excluded")
                             or row.get("krw_partial") else _ratio(row["krw"], ratio_nav)}
                       for key, row in sorted((currencies or {}).items())},
        "currency_complete": currency_complete and nav_complete,
        "fx_legs": list(fx_legs),
        "method": METHOD,
        "nav": nav,
        "effective_leverage": (long + short) / ratio_nav if ratio_nav is not None and ratio_nav > 0 else None,
        "effective_leverage_complete": nav_exact and not unvalued and ratio_nav is not None and ratio_nav > 0
        and all(leaf.quality == "exact" for leaf in risk),
        "cash_and_equivalents": cash + stablecoins + equivalents,
        "futures_gross": sum((abs(Decimal(str(d["notional_krw"]))) for d in futures), ZERO) if futures_valued
        else None,
        "futures_complete": futures_valued and accounts_complete,
        "exposure_complete": nav_complete and not unvalued,
        "derivatives": list(derivatives),
        "ratios_defined": nav_complete,
        "totals": {
            "long": long,
            "short": short,
            "net": long - short,
            "gross": long + short,
            "net_pct": _ratio(long - short, ratio_nav),
            "gross_pct": _ratio(long + short, ratio_nav),
            "cash": sum((leaf.exposure for leaf in leaves if leaf.classification.asset_class == CASH), ZERO),
            "etf_cash": sum((leaf.exposure for leaf in leaves if leaf.classification.asset_class == ETF_CASH), ZERO),
            "etf_unitemized": sum((leaf.exposure for leaf in leaves
                                   if leaf.classification.asset_class == ETF_UNITEMIZED), ZERO),
            "cash_equivalents": equivalents,
            "stablecoins": sum((leaf.exposure for leaf in leaves if leaf.classification.asset_class == STABLECOINS),
                               ZERO),
        },
        "dimensions": dimensions,
        "coverage": {
            "classified_abs": classified_abs,
            "unknown_abs": unknown_abs,
            "unclassified_equity_abs": unclassified_equity,
            "product_level_abs": product_level,
            "look_through_abs": look_through,
            "direct_abs": total_abs - unknown_abs - product_level - look_through,
            "total_abs": total_abs,
            "ratio": None if total_abs == 0 else classified_abs / total_abs,
            "unvalued_positions": len(unvalued),
            "partial": not nav_complete or bool(unvalued),
        },
    }


def _category_key(path: str) -> tuple[str, str | None]:
    parts = path.split(" > ")
    if parts[0] not in SECTORS:
        return path, None
    parts = [p for p in parts[:3] if p != "unspecified"]
    return " > ".join(parts), parts[0] if len(parts) > 1 else None


def _amount(value) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _detail(label: str, b: dict) -> dict:
    long, short = _amount(b["long"]), _amount(b["short"])
    return {"label": label, "long": long, "short": short, "net": long - short, "gross": long + short}


def categories(dimensions: dict) -> dict:
    out: dict[str, dict] = {}
    for path, b in dimensions.get("sub_industry", {}).items():
        key, sector = _category_key(path)
        c = out.get(key)
        if c is None:
            c = out[key] = {"label": key.split(" > ")[-1] if key != path or sector else b["label"], "sector": sector,
                            "quality": "exact", "sub_industries": [], "entities": [],
                            **{f: ZERO for f in AMOUNTS}}
        for f in AMOUNTS:
            value = _amount(b.get(f))
            c[f] = None if value is None or c[f] is None else c[f] + value
        c["quality"] = worst(c["quality"], b["quality"])
        if sector and len(path.split(" > ")) == 4 and not path.endswith(" > unspecified"):
            c["sub_industries"].append(_detail(b["label"], b))
    for b in dimensions.get("entity", {}).values():
        merged: dict[str, dict] = {}
        for path, split in (b.get("paths") or {}).items():
            m = merged.setdefault(_category_key(path)[0], {"long": ZERO, "short": ZERO})
            m["long"] += _amount(split["long"])
            m["short"] += _amount(split["short"])
        for key, split in merged.items():
            c = out.get(key)
            if c is not None and b["label"] != c["label"]:
                c["entities"].append(_detail(b["label"], split))
    for c in out.values():
        c["net"], c["gross"] = c["long"] - c["short"], c["long"] + c["short"]
        for name in ("sub_industries", "entities"):
            c[name].sort(key=lambda d: d["gross"], reverse=True)
    return out
