from __future__ import annotations

import tomllib
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from portfolio_monitor.classification.resolver import LEVELS, common_levels, equity_row
from portfolio_monitor.classification.taxonomy import SECTORS, Taxonomy, TaxonomyError
from portfolio_monitor.models import InstrumentKey

DEFAULT_KRX_MAPPING = Path(__file__).with_name("krx_industries.toml")
SOURCE = "krx_industry"
DISAGREES = "krx_industry_disagrees"


def load_krx_mapping(taxonomy: Taxonomy, path: Path = DEFAULT_KRX_MAPPING) -> dict[str, tuple[tuple[str, ...], ...]]:
    with path.open("rb") as fh:
        entries = tomllib.load(fh).get("industry", [])
    mapping = {}
    for item in entries:
        name, prefix, sectors = item.get("name"), item.get("prefix"), item.get("sectors")
        if not isinstance(name, str) or not name or set(item) not in ({"name", "prefix"}, {"name", "sectors"}):
            raise TaxonomyError("KRX industry entries need a name and either a prefix or sectors")
        if name in mapping:
            raise TaxonomyError(f"duplicate KRX industry {name}")
        if prefix is not None:
            mapping[name] = (_levels(taxonomy, prefix),)
        elif not isinstance(sectors, list) or len(sectors) < 2 or not set(sectors) <= set(SECTORS):
            raise TaxonomyError(f"KRX industry {name} needs at least two taxonomy sectors")
        else:
            mapping[name] = tuple((sector,) for sector in sectors)
    return mapping


def _levels(taxonomy: Taxonomy, target: str) -> tuple[str, ...]:
    return tuple(level for level in taxonomy.path(target) if level)


def _agreeing(taxonomy: Taxonomy, candidates: set[str], allowed: tuple[tuple[str, ...], ...]) -> set[tuple[str, ...]]:
    out = set()
    for levels in (_levels(taxonomy, t) for t in candidates):
        for limit in allowed:
            shared = min(len(levels), len(limit))
            if levels[:shared] == limit[:shared]:
                out.add(max(levels, limit, key=len))
    return out


def krx_rows(taxonomy: Taxonomy, rows: dict[InstrumentKey, dict], problems: dict[InstrumentKey, str],
             candidates: dict[InstrumentKey, set[str]], industries: dict[InstrumentKey, tuple[str, ...]],
             mapping: dict[str, tuple[tuple[str, ...], ...]], now: datetime) -> tuple[dict, dict]:
    names = {k: next((n for n in found if n in mapping), None) for k, found in industries.items()}
    vetoed = {}
    for key, row in rows.items():
        allowed = mapping.get(names.get(key), ())
        target = row["sub_industry"] or " > ".join(row[level] for level in LEVELS if row[level])
        if len(allowed) == 1 and not _agreeing(taxonomy, {target}, allowed):
            vetoed[key] = target
    found = {}
    for key, reason in problems.items():
        allowed, options = mapping.get(names.get(key), ()), candidates.get(key)
        if not allowed or not options and len(allowed) > 1:
            continue
        agreed = _agreeing(taxonomy, options, allowed) if options else set(allowed)
        levels = common_levels([levels + (None,) * (4 - len(levels)) for levels in agreed]) if agreed else ()
        if levels:
            evidence = {"krx_industry": names[key], "toss_problem": reason}
            if options:
                evidence["toss_candidates"] = sorted(options)
            target = levels[3] if len(levels) == 4 else " > ".join(levels)
            found[key] = equity_row(taxonomy, target, SOURCE, now, Decimal("0.7" if options else "0.6"), evidence)
    return found, vetoed
