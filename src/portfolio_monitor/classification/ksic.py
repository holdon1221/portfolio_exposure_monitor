from __future__ import annotations

import re
import tomllib
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from portfolio_monitor.classification.krx import _agreeing, _levels
from portfolio_monitor.classification.resolver import LEVELS, common_levels, equity_row
from portfolio_monitor.classification.taxonomy import SECTORS, Taxonomy, TaxonomyError
from portfolio_monitor.models import InstrumentKey

DEFAULT_KSIC_MAPPING = Path(__file__).with_name("ksic_industries.toml")
SOURCE = "opendart"
DISAGREES = "ksic_disagrees"
REVISION = "KSIC-11"
CODE_RE = re.compile(r"\d{2,5}")
MARKET_NEUTRAL = ("45", "46", "47", "58", "61", "62", "63")
Paths = tuple[tuple[str, ...], ...]


def load_ksic_mapping(taxonomy: Taxonomy, path: Path = DEFAULT_KSIC_MAPPING) -> dict[str, Paths]:
    with path.open("rb") as fh:
        entries = tomllib.load(fh).get("industry", [])
    mapping: dict[str, Paths] = {}
    for item in entries:
        codes, target, sectors = item.get("codes"), item.get("target"), item.get("sectors")
        if set(item) not in ({"codes", "target"}, {"codes", "sectors"}) or not isinstance(codes, dict) or not codes \
                or not all(CODE_RE.fullmatch(c) and isinstance(n, str) and n for c, n in codes.items()):
            raise TaxonomyError("KSIC entries need named codes and either a target or sectors")
        if target is not None:
            paths = (_levels(taxonomy, target),)
        elif not isinstance(sectors, list) or len(sectors) < 2 or not set(sectors) <= set(SECTORS):
            raise TaxonomyError(f"KSIC {', '.join(codes)} needs at least two taxonomy sectors")
        else:
            paths = tuple((sector,) for sector in sectors)
        for code in codes:
            if code in mapping:
                raise TaxonomyError(f"duplicate KSIC mapping for {code}")
            mapping[code] = paths
    return mapping


def ksic_paths(mapping: dict[str, Paths], code: str) -> Paths:
    return next((mapping[code[:n]] for n in range(len(code), 1, -1) if code[:n] in mapping), ())


def _target(levels: tuple[str, ...]) -> str:
    return levels[3] if len(levels) == 4 else " > ".join(levels)


def _row_levels(row: dict) -> tuple[str, ...]:
    return tuple(row[level] for level in LEVELS if row[level])


def row_target(row: dict) -> str:
    return _target(_row_levels(row))


def ksic_rows(taxonomy: Taxonomy, rows: dict[InstrumentKey, dict], candidates: dict[InstrumentKey, set[str]],
              krx: dict[InstrumentKey, dict], industries: dict[InstrumentKey, Paths],
              codes: dict[InstrumentKey, tuple[str, str]], mapping: dict[str, Paths],
              now: datetime) -> tuple[dict[InstrumentKey, dict], set[InstrumentKey]]:
    def agree(options, allowed) -> set[tuple[str, ...]]:
        return _agreeing(taxonomy, options, allowed)

    found, refused = {}, set()
    for key, (code, corp) in codes.items():
        own, listed = ksic_paths(mapping, code), industries.get(key, ())
        if not own:
            continue
        row = rows.get(key)
        toss = {row_target(row)} if row else candidates.get(key, set())
        settled, confidence = agree(toss, own), "0.75"
        if settled:
            settled = agree({_target(p) for p in settled}, listed) or settled
        elif not toss:
            settled = agree({_target(p) for p in own}, listed) if listed else set(own)
            confidence = "0.7" if listed else "0.6"
            if not settled:
                refused.add(key)
        elif len(toss) == 1 and listed and code[:2] not in MARKET_NEUTRAL and not agree(toss, listed):
            refused.add(key)
        levels = common_levels([p + (None,) * (4 - len(p)) for p in settled]) if settled else ()
        before = row or krx.get(key)
        if not levels or before and levels == _row_levels(before)[:len(levels)]:
            continue
        evidence = {"ksic": code, "ksic_revision": REVISION, "corp_code": corp}
        if toss:
            evidence["toss_candidates"] = sorted(toss)
        found[key] = equity_row(taxonomy, _target(levels), SOURCE, now, Decimal(confidence), evidence)
    return found, refused
