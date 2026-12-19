from __future__ import annotations

import sqlite3
import tomllib
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from portfolio_monitor.classification.taxonomy import Taxonomy, TaxonomyError
from portfolio_monitor.exposure.lookthrough import CASH, CRYPTO, EQUITY, OTHER, STABLECOINS, Classification
from portfolio_monitor.models import InstrumentKey
from portfolio_monitor.storage import repo

STABLECOIN_CODES = frozenset({"USDT", "USDC", "DAI", "FDUSD", "TUSD", "USDE", "PYUSD", "USDP", "USDD", "USD1",
                              "RLUSD"})
FIAT_CODES = frozenset({"KRW", "USD", "EUR", "JPY", "GBP", "CNY", "HKD", "SGD", "AUD", "CAD", "CHF"})
ASSET_CLASSES = frozenset({EQUITY, OTHER, "Fixed Income", "Commodities"})
DEFAULT_OVERRIDES = Path(__file__).with_name("overrides.toml")


def rule_classification(key: InstrumentKey) -> Classification | None:
    if key.kind == "asset" and key.venue == "CRYPTO":
        code = key.symbol.upper()
        if code in STABLECOIN_CODES:
            return Classification(STABLECOINS, entity=code)
        if code in FIAT_CODES:
            return Classification(CASH, entity=f"cash:{code}")
        return Classification(CRYPTO, entity=code)
    return None


def classification_row(taxonomy: Taxonomy, asset_class: str, source: str, valid_from: datetime,
                       confidence: Decimal, sub_industry: str | None = None, entity: str | None = None,
                       fund: bool = False, evidence: dict | None = None) -> dict:
    if asset_class not in ASSET_CLASSES:
        raise TaxonomyError(f"asset class {asset_class!r} cannot be assigned by a source")
    if asset_class == EQUITY and sub_industry is None and not fund:
        raise TaxonomyError("equity classifications need a sub-industry unless the instrument is a fund")
    path = taxonomy.path(sub_industry) if sub_industry else (None, None, None, None)
    return {"taxonomy_version": taxonomy.version, "asset_class": asset_class, "sector": path[0],
            "industry_group": path[1], "industry": path[2], "sub_industry": path[3],
            "themes": taxonomy.themes.get(sub_industry, ()) if sub_industry else (), "source": source,
            "evidence": evidence or {}, "confidence": confidence, "valid_from": valid_from, "entity": entity,
            "fund": fund}


def load_overrides(taxonomy: Taxonomy, valid_from: datetime, path: Path = DEFAULT_OVERRIDES) -> dict:
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    out = {}
    for item in data.get("override", []):
        key = InstrumentKey(item["kind"], item["venue"], item["symbol"])
        if key in out:
            raise TaxonomyError(f"duplicate override for {key}")
        out[key] = classification_row(taxonomy, item.get("asset_class", EQUITY), "override", valid_from,
                                      Decimal("1"), item.get("sub_industry"), item.get("entity"),
                                      bool(item.get("fund", False)), {"file": path.name})
    return out


def sync_overrides(conn: sqlite3.Connection, overrides: dict, now: datetime) -> int:
    current = repo.classifications_at(conn, now, now)
    written = 0
    for key, row in overrides.items():
        existing = current.get((key.kind, key.venue, key.symbol))
        same = existing is not None and existing["source"] == "override" and all(
            existing[f] == row[f] for f in ("asset_class", "sector", "industry_group", "industry", "sub_industry",
                                             "entity")) and bool(existing["fund"]) == row["fund"]
        if not same:
            repo.insert_classification(conn, repo.instrument_id(conn, key, now), row, now)
            written += 1
    return written


def classifier_at(conn: sqlite3.Connection, boundary: datetime,
                  knowledge: datetime) -> tuple[Callable[[InstrumentKey], Classification | None], list[str]]:
    rows = repo.classifications_at(conn, boundary, knowledge)
    refs = [str(row["classification_id"]) for row in rows.values()]

    def classify(key: InstrumentKey) -> Classification | None:
        ruled = rule_classification(key)
        if ruled is not None:
            return ruled
        row = rows.get((key.kind, key.venue, key.symbol))
        if row is None:
            return None
        return Classification(row["asset_class"], row["sector"], row["industry_group"], row["industry"],
                              row["sub_industry"], row["entity"], bool(row["fund"]))

    return classify, refs


def queue_unclassified(conn: sqlite3.Connection, keys: list[InstrumentKey],
                       classify: Callable[[InstrumentKey], Classification | None], now: datetime) -> list[InstrumentKey]:
    missing = [k for k in keys if classify(k) is None]
    for key in missing:
        repo.enqueue_reclassification(conn, repo.instrument_id(conn, key, now), "unclassified", now)
    return missing
