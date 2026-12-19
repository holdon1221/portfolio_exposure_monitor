from __future__ import annotations

import re
import tomllib
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from portfolio_monitor.classification.resolver import classification_row
from portfolio_monitor.classification.taxonomy import Taxonomy, TaxonomyError
from portfolio_monitor.exposure.lookthrough import EQUITY
from portfolio_monitor.models import InstrumentKey

DEFAULT_SIC_MAPPING = Path(__file__).with_name("sic_sectors.toml")
LEVELS = ("sector", "industry_group", "industry", "sub_industry")
CODE_RE = re.compile(r"\d{4}")
CONFLICT = "conflicting_toss_sectors"


def load_sic_mapping(taxonomy: Taxonomy, path: Path = DEFAULT_SIC_MAPPING) -> dict[str, tuple[str, ...]]:
    with path.open("rb") as fh:
        entries = tomllib.load(fh).get("sic", [])
    if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
        raise TaxonomyError("SIC mapping must be a list of [[sic]] tables")
    mapping = {}
    for item in entries:
        code = item.get("code")
        levels = tuple(item[level] for level in LEVELS if level in item)
        if not isinstance(code, str) or not CODE_RE.fullmatch(code) or set(item) - {"code", *LEVELS} \
                or not levels or set(item) - {"code"} != set(LEVELS[:len(levels)]) \
                or not all(isinstance(v, str) and v for v in levels):
            raise TaxonomyError("SIC mapping entries need a code and contiguous taxonomy levels from the sector")
        if code in mapping:
            raise TaxonomyError(f"duplicate SIC mapping for {code}")
        if len(levels) == 4 and taxonomy.path(levels[3]) != levels:
            raise TaxonomyError(f"SIC {code} levels do not match the taxonomy")
        if len(levels) < 4:
            taxonomy.prefix(levels)
        mapping[code] = levels
    return mapping


def _row(taxonomy: Taxonomy, levels: tuple[str, ...], now: datetime, evidence: dict) -> dict:
    if len(levels) == 4:
        return classification_row(taxonomy, EQUITY, "sec_sic", now, Decimal("0.6"), levels[3], evidence=evidence)
    return classification_row(taxonomy, EQUITY, "sec_sic", now, Decimal("0.6"), prefix=levels, evidence=evidence)


def sic_rows(taxonomy: Taxonomy, problems: dict[InstrumentKey, str], candidates: dict[InstrumentKey, set],
             codes: dict[InstrumentKey, str], mapping: dict[str, tuple[str, ...]], now: datetime) -> dict:
    rows = {}
    for key, reason in problems.items():
        code = codes.get(key)
        levels = mapping.get(code) if code else None
        if levels is None:
            continue
        evidence = {"sic": code, "toss_problem": reason}
        if reason == CONFLICT:
            options = sorted(t for t in candidates.get(key, ()) if taxonomy.path(t)[:len(levels)] == levels)
            if not options:
                continue
            evidence["toss_candidates"] = sorted(candidates[key])
            if len(options) == 1:
                rows[key] = classification_row(taxonomy, EQUITY, "sec_sic", now, Decimal("0.7"), options[0],
                                               evidence=evidence)
                continue
        rows[key] = _row(taxonomy, levels, now, evidence)
    return rows


def sic_still_valid(evidence: dict, reason: str, candidates: set) -> bool:
    return evidence.get("toss_problem") == reason and set(evidence.get("toss_candidates", ())) == set(candidates)
