from __future__ import annotations

import json
import sqlite3
import tomllib
from contextlib import nullcontext
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from portfolio_monitor.classification.etf_indexes import FundEvidence, reviewed_funds
from portfolio_monitor.classification.etf_names import NameFacts, classify_name, is_active, named_facts, registered_type, \
    tracked_index
from portfolio_monitor.classification.products import maturity_bucket
from portfolio_monitor.classification.taxonomy import Taxonomy, TaxonomyError
from portfolio_monitor.exposure.lookthrough import CASH, CASH_EQUIVALENT, COMMODITIES, CRYPTO, \
    EQUITY, FIXED_INCOME, FX, INDEX, MULTI_ASSET, OTHER, STABLECOINS, UNKNOWN, Classification
from portfolio_monitor.market.feeds import sector_path
from portfolio_monitor.models import InstrumentKey, fiat_code, iso, parse_iso
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import write_tx

STABLECOIN_CODES = frozenset({"USDT", "USDC", "DAI", "FDUSD", "TUSD", "USDE", "PYUSD", "USDP", "USDD", "USD1",
                              "RLUSD", "USDG"})
ASSET_CLASSES = frozenset({EQUITY, OTHER, FIXED_INCOME, COMMODITIES, INDEX, CASH_EQUIVALENT, FX, MULTI_ASSET})
DEFAULT_OVERRIDES = Path(__file__).with_name("overrides.toml")
DEFAULT_TOSS_MAPPING = Path(__file__).with_name("toss_sectors.toml")
LEVELS = ("sector", "industry_group", "industry", "sub_industry")
VENUE_MARKETS = {"XKRX": "KR", "US": "US"}


def rule_classification(key: InstrumentKey) -> Classification | None:
    if key.kind == "cash":
        return Classification(CASH, entity=f"cash:{key.symbol}")
    if key.kind == "asset" and key.venue == "CRYPTO":
        code = key.symbol.upper()
        if fiat_code(code):
            return Classification(CASH, entity=f"cash:{code}")
        if code in STABLECOIN_CODES:
            return Classification(STABLECOINS, entity=code)
        return Classification(CRYPTO, entity=code)
    return None


def classification_row(taxonomy: Taxonomy, asset_class: str, source: str, valid_from: datetime,
                       confidence: Decimal, sub_industry: str | None = None, entity: str | None = None,
                       fund: bool = False, evidence: dict | None = None, prefix: tuple[str, ...] = ()) -> dict:
    if asset_class not in ASSET_CLASSES:
        raise TaxonomyError(f"asset class {asset_class!r} cannot be assigned by a source")
    if asset_class == EQUITY and sub_industry is None and not fund and not prefix:
        raise TaxonomyError("equity classifications need a sub-industry unless the instrument is a fund")
    path = taxonomy.path(sub_industry) if sub_industry else taxonomy.prefix(prefix) if prefix else (None,) * 4
    return {"taxonomy_version": taxonomy.version, "asset_class": asset_class, "sector": path[0],
            "industry_group": path[1], "industry": path[2], "sub_industry": path[3],
            "themes": taxonomy.themes.get(sub_industry, ()) if sub_industry else (), "source": source,
            "evidence": evidence or {}, "confidence": confidence, "valid_from": valid_from, "entity": entity,
            "fund": fund}


def equity_row(taxonomy: Taxonomy, target: str, source: str, now: datetime, confidence: Decimal,
               evidence: dict) -> dict:
    levels = taxonomy.path(target)
    if levels[3]:
        return classification_row(taxonomy, EQUITY, source, now, confidence, levels[3], evidence=evidence)
    return classification_row(taxonomy, EQUITY, source, now, confidence, evidence=evidence,
                              prefix=tuple(level for level in levels if level))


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


def _same(existing: dict | None, row: dict) -> bool:
    return existing is not None and existing["asset_class"] != repo.REVOKED and all(
        existing[f] == row[f] for f in repo.CLASSIFICATION_FIELDS) and bool(existing["fund"]) == row["fund"] and \
        json.loads(existing["themes"]) == list(row["themes"]) and \
        json.loads(existing["evidence"]) == json.loads(json.dumps(row["evidence"], default=str)) and \
        Decimal(str(existing["confidence"])) == Decimal(str(row["confidence"]))


def sync_overrides(conn: sqlite3.Connection, overrides: dict, now: datetime, taxonomy_version: str) -> int:
    written = 0
    with write_tx(conn):
        current = repo.latest_by_source(conn, "override")
        for key, row in overrides.items():
            if not _same(current.get((key.kind, key.venue, key.symbol)), row):
                repo.insert_classification_row(conn, repo.instrument_id(conn, key, now), row, now)
                written += 1
        for (kind, venue, symbol), existing in current.items():
            if InstrumentKey(kind, venue, symbol) not in overrides and existing["asset_class"] != repo.REVOKED:
                revoke = {"taxonomy_version": taxonomy_version, "asset_class": repo.REVOKED, "source": "override",
                          "evidence": {"removed_from": DEFAULT_OVERRIDES.name}, "confidence": Decimal(1),
                          "valid_from": max(now, parse_iso(existing["valid_from"])), "fund": False}
                repo.insert_classification_row(conn, existing["instrument_id"], revoke, now)
                written += 1
    return written


class Classifier:
    def __init__(self, rows: dict[tuple, dict]):
        self.rows = rows
        self.used: set[str] = set()

    def __call__(self, key: InstrumentKey) -> Classification | None:
        ruled = rule_classification(key)
        if ruled is not None:
            return ruled
        row = self.rows.get((key.kind, key.venue, key.symbol))
        if row is None and (legacy := key.legacy_scraped_fund()) is not None:
            row = self.rows.get((legacy.kind, legacy.venue, legacy.symbol))
        if row is None:
            return None
        self.used.add(str(row["classification_id"]))
        evidence = json.loads(row.get("evidence") or "{}") if row["fund"] else {}
        multiple = evidence.get("multiple")
        unknown = row["fund"] and row["asset_class"] == EQUITY and "basis" not in evidence
        return Classification(UNKNOWN if unknown else row["asset_class"], row["sector"], row["industry_group"], row["industry"],
                              row["sub_industry"], row["entity"], bool(row["fund"]),
                              country=evidence.get("country"), maturity=evidence.get("maturity"),
                              index=evidence.get("index") or (row["entity"] if row["asset_class"] == INDEX else None),
                              multiple=Decimal(multiple) if multiple else None,
                              active=is_active(evidence.get("name")), named=named_facts(evidence.get("name")))


def classifier_at(conn: sqlite3.Connection, boundary: datetime, knowledge: datetime) -> Classifier:
    return Classifier(repo.classifications_at(conn, boundary, knowledge))


def refresh_queue(conn: sqlite3.Connection, keys: list[InstrumentKey], classify: Classifier,
                  now: datetime) -> list[InstrumentKey]:
    missing, resolved = [], []
    for key in keys:
        instrument = repo.instrument_id(conn, key, now)
        if classify(key) is None:
            repo.enqueue_unclassified(conn, instrument, "unclassified", now)
            missing.append(key)
        else:
            resolved.append(instrument)
    repo.dequeue_resolved(conn, resolved)
    return missing


def load_toss_mapping(taxonomy: Taxonomy, path: Path = DEFAULT_TOSS_MAPPING) -> dict[str, str | None]:
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    entries = data.get("sector", [])
    if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
        raise TaxonomyError("Toss sector mapping must be a list of [[sector]] tables")
    mapping = {}
    for item in entries:
        paths, target = item.get("path"), item.get("sub_industry", item.get("prefix"))
        paths = paths if isinstance(paths, list) else [paths]
        if not paths or not all(isinstance(p, str) and p for p in paths) \
                or set(item) - {"path", "sub_industry", "prefix"} or {"sub_industry", "prefix"} <= set(item) \
                or not (target is None or isinstance(target, str)):
            raise TaxonomyError("Toss sector mapping entries need a path and an optional sub_industry or prefix")
        if target is not None and (taxonomy.path(target)[3] is None) != ("prefix" in item):
            raise TaxonomyError(f"{target!r} is not a {'prefix' if 'prefix' in item else 'sub-industry'}")
        for path in paths:
            if path in mapping:
                raise TaxonomyError(f"duplicate Toss sector mapping for {path}")
            mapping[path] = target
    return mapping


def deepest(taxonomy: Taxonomy, targets: set[str]) -> set[str]:
    paths = {t: tuple(level for level in taxonomy.path(t) if level) for t in targets}
    return {t for t, p in paths.items()
            if not any(other != t and q[:len(p)] == p for other, q in paths.items())}


def toss_targets(taxonomy: Taxonomy, sectors: dict, members: dict, mapping: dict,
                 key: InstrumentKey) -> tuple[list, list, set]:
    market = VENUE_MARKETS.get(key.venue)
    paths = sorted(p for p in (sector_path(sectors, sid) for sid in members.get((market, key.symbol), ())) if p)
    paths = [p for p in paths if not any(other.startswith(p + "/") for other in paths)]
    unknown, targets = [], set()
    for path in paths:
        node = path
        while node and mapping.get(f"{market}:{node}", mapping.get(node)) is None:
            node = node.rpartition("/")[0]
        if node:
            targets.add(mapping.get(f"{market}:{node}", mapping.get(node)))
        elif path not in mapping:
            unknown.append(path)
    return paths, unknown, deepest(taxonomy, targets)


def common_levels(paths: list[tuple]) -> tuple[str, ...]:
    prefix = ()
    for level in zip(*paths):
        if len(set(level)) != 1 or level[0] is None:
            break
        prefix += (level[0],)
    return prefix


def common_rows(taxonomy: Taxonomy, problems: dict, candidates: dict, now: datetime) -> dict:
    rows = {}
    for key in problems:
        if len(candidates.get(key, ())) < 2:
            continue
        prefix = common_levels([taxonomy.path(t) for t in candidates[key]])
        if prefix:
            rows[key] = classification_row(taxonomy, EQUITY, "toss_common", now, Decimal("0.5"), prefix=prefix,
                                           evidence={"toss_candidates": sorted(candidates[key])})
    return rows


def toss_rows(taxonomy: Taxonomy, sectors: dict, members: dict, mapping: dict, held: list[InstrumentKey],
              now: datetime) -> tuple[dict, dict]:
    rows, problems = {}, {}
    for key in held:
        if key.kind != "stock" or VENUE_MARKETS.get(key.venue) is None:
            continue
        paths, unknown, targets = toss_targets(taxonomy, sectors, members, mapping, key)
        if not paths:
            problems[key] = "not_in_toss_sectors"
            continue
        if len(targets) > 1:
            problems[key] = "conflicting_toss_sectors"
        elif not targets:
            problems[key] = "unmapped_toss_sector" if unknown else "toss_sector_outside_taxonomy"
        else:
            rows[key] = equity_row(taxonomy, targets.pop(), "toss", now, Decimal("0.8"), {"toss_sectors": paths})
    return rows, problems


def share_class_rows(taxonomy: Taxonomy, commons: dict[InstrumentKey, InstrumentKey], current: dict[tuple, dict],
                     now: datetime) -> tuple[dict, dict]:
    rows, problems = {}, {}
    for key, common in commons.items():
        row = current.get((common.kind, common.venue, common.symbol))
        if row is None or row["fund"]:
            problems[key] = "common_share_unclassified"
            continue
        levels = tuple(row[level] for level in LEVELS if row[level])
        rows[key] = classification_row(taxonomy, row["asset_class"], "share_class", now, Decimal(str(row["confidence"])),
                                       row["sub_industry"], row["entity"] or f"{common.kind}:{common.venue}:{common.symbol}",
                                       evidence={"common_share": common.symbol, "common_source": row["source"]},
                                       prefix=() if row["sub_industry"] else levels)
    return rows, problems


def _maturity(facts: NameFacts, now: datetime) -> str | None:
    if facts.years:
        buckets = {maturity_bucket(y) for y in facts.years}
        return buckets.pop() if len(buckets) == 1 else None
    if facts.matures:
        months = (facts.matures[0] - now.year) * 12 + facts.matures[1] - now.month
        return maturity_bucket(Decimal(max(0, months)) / 12)
    return None


def _read_fund(name: str, multiple: Decimal, tracked: str | None, exempt: bool,
               known: FundEvidence | None) -> tuple[NameFacts | None, dict]:
    facts, extra = classify_name(name, multiple, tracked, exempt), {}
    if facts is None and known is not None and known.asset_class:
        facts = registered_type(name, multiple, tracked, known.asset_class, known.country)
        extra = {"filing": known.filing} if facts else {}
    index = facts.index if facts else tracked_index(name, multiple, tracked)
    return facts, extra | ({"index": index} if index else {})


def sync_listing_funds(conn: sqlite3.Connection, taxonomy: Taxonomy, targets: set[InstrumentKey],
                       listings: dict[InstrumentKey, bool | None], now: datetime,
                       info: dict[InstrumentKey, tuple[str, Decimal | None]],
                       profiles: dict[InstrumentKey, tuple[str | None, bool | None]] | None = None,
                       official: dict[str, tuple[str, str]] | None = None) -> None:
    source = "toss_listing"
    previous = repo.latest_by_source(conn, source)
    rows = {}
    for key in targets:
        if listings.get(key) is not True:
            continue
        existing = previous.get((key.kind, key.venue, key.symbol))
        active = existing is not None and existing["asset_class"] != repo.REVOKED
        name, multiple = info.get(key, (None, None))
        stored = json.loads(existing["evidence"]) if active else {}
        if multiple is None and active and (name is None or stored.get("name") in (None, name)):
            continue
        evidence, facts = {"listing": "ETF"} | ({"name": name} if name else {}), None
        if multiple is not None:
            evidence["multiple"] = format(multiple.normalize(), "f")
            tracked, exempt = (profiles or {}).get(key, (None, None))
            if stored.get("name") == name:
                tracked = tracked or stored.get("tracked_index")
                exempt = stored.get("tax_exempt") if exempt is None else exempt
            evidence |= {k: v for k, v in (("tracked_index", tracked), ("tax_exempt", exempt)) if v}
            if key.venue == "XKRX":
                known = reviewed_funds().get(key.symbol)
                known = known if known is not None and known.name == name else None
                listed, published = (official or {}).get(key.symbol, (None, None))
                if listed is None or listed.replace(" ", "") != name.replace(" ", ""):
                    published = stored.get("official_index") if stored.get("name") == name else None
                evidence |= {"official_index": published} if published else {}
                reviewed = {"reviewed_index": known.index, "document": known.document} if known and known.index else {}
                sources = [(published, {}), (reviewed.get("reviewed_index"), reviewed), (tracked, {})]
                sources = [found for found in sources if found[0]] or [(None, {})]
                readings = (_read_fund(name, multiple, source, bool(exempt), known) + (used,) for source, used in sources)
                first = next(readings)
                facts, extra, used = first if first[1].get("index") else next(
                    (found for found in readings if found[1].get("index")), first)
                evidence |= used | extra
        if facts is not None:
            found = {"basis": "provider", "country": facts.country, "index": facts.index, "issuer": facts.issuer,
                     "maturity": _maturity(facts, now)}
            evidence |= {k: v for k, v in found.items() if v}
        rows[key] = classification_row(taxonomy, facts.asset_class if facts else EQUITY, source, now,
                                       Decimal("0.8") if facts else Decimal(1), entity=facts.entity if facts else None,
                                       fund=True, evidence=evidence, prefix=facts.levels if facts else ())
    retired = {}
    for ident, row in previous.items():
        key = InstrumentKey(*ident)
        if row["asset_class"] != repo.REVOKED and listings.get(key) is False:
            retired[key] = "listing_type_changed"
    if rows or retired:
        sync_toss(conn, rows, retired, now, taxonomy.version, source=source, enqueue=False)


def sync_toss(conn: sqlite3.Connection, rows: dict, problems: dict, now: datetime, taxonomy_version: str,
              source: str = "toss", enqueue: bool = True, tx: bool = True, evidence: dict | None = None) -> int:
    written = 0
    with write_tx(conn) if tx else nullcontext(conn):
        current = repo.latest_by_source(conn, source)
        for key, row in rows.items():
            instrument = repo.instrument_id(conn, key, now)
            if not _same(current.get((key.kind, key.venue, key.symbol)), row):
                repo.insert_classification_row(conn, instrument, row, now)
                written += 1
            conn.execute("DELETE FROM reclassification_queue WHERE instrument_id = ?", (instrument,))
        for key, reason in problems.items():
            instrument = repo.instrument_id(conn, key, now)
            existing = current.get((key.kind, key.venue, key.symbol))
            state = {"reason": reason, **(evidence or {}).get(key, {})}
            active = existing is not None and existing["asset_class"] != repo.REVOKED
            changed = evidence is not None and (existing is None or json.loads(existing["evidence"]) != state)
            if active or changed:
                revoke = {"taxonomy_version": taxonomy_version, "asset_class": repo.REVOKED, "source": source,
                          "evidence": state, "confidence": Decimal(1),
                          "valid_from": max(now, parse_iso(existing["valid_from"])) if existing else now,
                          "fund": False}
                repo.insert_classification_row(conn, instrument, revoke, now)
                written += 1
            if not enqueue:
                continue
            conn.execute("""INSERT INTO reclassification_queue
                              (instrument_id, reason, first_at, last_attempt_at, attempts)
                            VALUES (?, ?, ?, NULL, 0)
                            ON CONFLICT (instrument_id) DO UPDATE SET reason = excluded.reason""",
                         (instrument, reason, iso(now)))
    return written
