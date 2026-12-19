from __future__ import annotations

import hashlib
import sqlite3
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from portfolio_monitor.classification.taxonomy import Taxonomy
from portfolio_monitor.exposure.lookthrough import Component, Composition
from portfolio_monitor.exposure.valuation import Market
from portfolio_monitor.market.feeds import Session
from portfolio_monitor.models import InstrumentKey, dumps, iso, parse_iso
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import write_tx

SOURCE_KINDS = ("issuer_full", "pcf", "partial", "index_proxy")
SOURCE_RANK = {"issuer_full": 0, "pcf": 0, "partial": 1, "index_proxy": 2}
WEIGHT_TOLERANCE = Decimal("0.02")
COUNT_DROP_LIMIT = Decimal("0.2")
JUMP_LOW, JUMP_HIGH = Decimal("0.5"), Decimal(2)
MAX_DEPTH = 5
DEFAULT_REGISTRY = Path(__file__).with_name("registry.toml")
ONE = Decimal(1)
ZERO = Decimal(0)


@dataclass(frozen=True)
class Holding:
    component_key: str
    kind: str
    instrument: InstrumentKey | None = None
    quantity: Decimal | None = None
    weight: Decimal | None = None
    market_value: Decimal | None = None
    notional: Decimal | None = None
    price: Decimal | None = None
    currency: str | None = None
    raw_name: str | None = None


@dataclass
class Parsed:
    as_of_date: date
    source_kind: str
    holdings: list[Holding]
    fund_net_assets: Decimal | None = None
    shares_outstanding: Decimal | None = None
    nav_per_share: Decimal | None = None
    currency: str | None = None
    published_at: datetime | None = None
    effective_at: datetime | None = None


@dataclass(frozen=True)
class RegistryEntry:
    key: InstrumentKey
    issuer: str
    source: str
    source_ref: str
    index_id: str | None = None
    leverage: Decimal | None = None


def load_registry(path: Path = DEFAULT_REGISTRY) -> dict[InstrumentKey, RegistryEntry]:
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    out = {}
    for item in data.get("etf", []):
        key = InstrumentKey(item["kind"], item["venue"], item["symbol"])
        if key in out:
            raise ValueError(f"duplicate registry entry {key}")
        leverage = item.get("leverage")
        out[key] = RegistryEntry(key, item["issuer"], item["source"], item["source_ref"], item.get("index_id"),
                                 None if leverage is None else Decimal(str(leverage)))
    return out


def sync_registry(conn: sqlite3.Connection, registry: dict[InstrumentKey, RegistryEntry], taxonomy: Taxonomy,
                  now: datetime) -> None:
    current = repo.latest_by_source(conn, "issuer")
    for key, entry in registry.items():
        instrument = repo.instrument_id(conn, key, now)
        with write_tx(conn):
            conn.execute(
                """INSERT INTO etf_metadata (instrument_id, issuer, index_id, leverage, source_kind, source_ref,
                     rebalance_rule, updated_at) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
                   ON CONFLICT (instrument_id) DO UPDATE SET issuer = excluded.issuer, index_id = excluded.index_id,
                     leverage = excluded.leverage, source_kind = excluded.source_kind,
                     source_ref = excluded.source_ref, updated_at = excluded.updated_at""",
                (instrument, entry.issuer, entry.index_id, None if entry.leverage is None else str(entry.leverage),
                 entry.source, entry.source_ref, iso(now)))
        if (key.kind, key.venue, key.symbol) not in current:
            row = {"taxonomy_version": taxonomy.version, "asset_class": "Equity", "source": "issuer",
                   "evidence": {"registry": entry.source}, "confidence": ONE, "valid_from": now,
                   "entity": f"{entry.issuer} {key.symbol}", "fund": True, "themes": ()}
            repo.insert_classification(conn, instrument, row, now)


def _digest(parsed: Parsed) -> str:
    rows = sorted((h.component_key, h.kind, str(h.quantity), str(h.weight), str(h.market_value), str(h.notional),
                   str(h.price)) for h in parsed.holdings)
    head = (parsed.as_of_date.isoformat(), parsed.source_kind, str(parsed.fund_net_assets),
            str(parsed.shares_outstanding), str(parsed.nav_per_share))
    return hashlib.sha256(dumps([head, rows]).encode()).hexdigest()


def weights(kind: str, weight: Decimal | None, market_value: Decimal | None, notional: Decimal | None,
            net_assets: Decimal | None) -> tuple[Decimal | None, Decimal | None]:
    if kind == "derivative":
        exposure = _share(notional, net_assets)
        return (exposure if exposure is not None else weight), _share(market_value, net_assets) or ZERO
    stated = weight if weight is not None else _share(market_value, net_assets)
    return stated, stated


def _share(value: Decimal | None, net_assets: Decimal | None) -> Decimal | None:
    return None if value is None or not net_assets else value / net_assets


def validate(parsed: Parsed, previous_count: int | None) -> tuple[str, Decimal | None, list[str]]:
    problems = []
    if parsed.source_kind not in SOURCE_KINDS:
        return "failed", None, [f"unknown source kind {parsed.source_kind}"]
    keys = [h.component_key for h in parsed.holdings]
    if not keys or len(keys) != len(set(keys)):
        problems.append("empty or duplicate components")
    pairs = [weights(h.kind, h.weight, h.market_value, h.notional, parsed.fund_net_assets) for h in parsed.holdings]
    if any(exposure is None for exposure, _ in pairs):
        problems.append("component without weight, market value or notional")
    physical = [p for _, p in pairs if p is not None]
    coverage = sum(physical, ZERO) if physical else None
    if coverage is not None and coverage > ONE + WEIGHT_TOLERANCE:
        problems.append(f"physical weights {coverage} exceed 100%")
    if parsed.source_kind in ("issuer_full", "pcf"):
        if coverage is None or abs(coverage - ONE) > WEIGHT_TOLERANCE:
            problems.append(f"physical weights {coverage} do not sum to 100%")
        if previous_count and len(keys) < previous_count * (ONE - COUNT_DROP_LIMIT):
            problems.append(f"component count fell from {previous_count} to {len(keys)}")
    status = "failed" if problems else ("complete" if parsed.source_kind in ("issuer_full", "pcf") else "partial")
    return status, coverage, problems


def effective_time(parsed: Parsed, sessions: list[Session]) -> tuple[datetime, str]:
    if parsed.effective_at is not None:
        return parsed.effective_at, "source"
    after = datetime.combine(parsed.as_of_date + timedelta(days=1), time(0), timezone.utc)
    starts = sorted(s.start for s in sessions if s.start >= after)
    return (starts[0] if starts else after), "rule"


def store_version(conn: sqlite3.Connection, etf: InstrumentKey, parsed: Parsed, source_url: str | None,
                  retrieved_at: datetime, sessions: list[Session], now: datetime) -> tuple[int | None, str]:
    etf_id = repo.instrument_id(conn, etf, now)
    digest = _digest(parsed)
    with write_tx(conn):
        last_any = conn.execute("""SELECT version_id, sha256 FROM etf_versions WHERE etf_id = ? AND
                                   completeness != 'failed' ORDER BY recorded_at DESC, version_id DESC LIMIT 1""",
                                (etf_id,)).fetchone()
        same_day = conn.execute("""SELECT version_id, sha256, effective_at, effective_basis FROM etf_versions WHERE etf_id = ? AND as_of_date = ?
                                   ORDER BY recorded_at DESC, version_id DESC LIMIT 1""",
                                (etf_id, parsed.as_of_date.isoformat())).fetchone()
        if same_day is not None and same_day["sha256"] == digest:
            _retrieval(conn, etf_id, retrieved_at, parsed, digest, same_day["version_id"], "unchanged")
            return same_day["version_id"], "unchanged"
        previous = None
        if last_any is not None:
            previous = conn.execute("SELECT COUNT(*) AS n FROM etf_holdings WHERE version_id = ?",
                                    (last_any["version_id"],)).fetchone()["n"]
        completeness, coverage, problems = validate(parsed, previous)
        if same_day is not None and parsed.effective_at is None:
            effective, basis = parse_iso(same_day["effective_at"]), same_day["effective_basis"]
        else:
            effective, basis = effective_time(parsed, sessions)
        cur = conn.execute(
            """INSERT INTO etf_versions (etf_id, as_of_date, effective_at, effective_basis, published_at, retrieved_at,
                 recorded_at, source_kind, source_url, sha256, completeness, coverage, fund_net_assets,
                 shares_outstanding, supersedes_version_id, is_correction, nav_per_share, currency)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (etf_id, parsed.as_of_date.isoformat(), iso(effective), basis,
             iso(parsed.published_at) if parsed.published_at else None, iso(retrieved_at), iso(now),
             parsed.source_kind, source_url, digest, completeness, None if coverage is None else str(coverage),
             _text(parsed.fund_net_assets), _text(parsed.shares_outstanding),
             same_day["version_id"] if same_day else None, int(same_day is not None), _text(parsed.nav_per_share),
             parsed.currency))
        version_id = cur.lastrowid
        for h in parsed.holdings:
            component = repo.instrument_id(conn, h.instrument, now) if h.instrument else None
            conn.execute(
                """INSERT INTO etf_holdings (version_id, component_key, component_instrument_id, kind, quantity, weight,
                     market_value, notional, raw_name, price, currency) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (version_id, h.component_key, component, h.kind, _text(h.quantity), _text(h.weight),
                 _text(h.market_value), _text(h.notional), h.raw_name, _text(h.price), h.currency))
        status = "failed:" + "; ".join(problems) if problems else ("correction" if same_day else "new")
        _retrieval(conn, etf_id, retrieved_at, parsed, digest, version_id, status[:200])
    return version_id, status


def _text(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _retrieval(conn, etf_id, retrieved_at, parsed, digest, version_id, status) -> None:
    conn.execute("""INSERT INTO etf_retrievals (etf_id, retrieved_at, as_of_date, sha256, version_id, status)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                 (etf_id, iso(retrieved_at), parsed.as_of_date.isoformat(), digest, version_id, status))


def version_at(conn: sqlite3.Connection, etf: InstrumentKey, boundary: datetime,
               knowledge: datetime) -> sqlite3.Row | None:
    rows = conn.execute(
        """SELECT v.* FROM etf_versions v JOIN instruments i ON i.instrument_id = v.etf_id
           WHERE i.kind = ? AND i.venue = ? AND i.symbol = ? AND v.completeness != 'failed'
             AND v.effective_at <= ? AND v.recorded_at <= ?""",
        (etf.kind, etf.venue, etf.symbol, iso(boundary), iso(knowledge))).fetchall()
    if not rows:
        return None
    best_rank = min(SOURCE_RANK[r["source_kind"]] for r in rows)
    return max((r for r in rows if SOURCE_RANK[r["source_kind"]] == best_rank),
               key=lambda r: (r["as_of_date"], r["recorded_at"], r["version_id"]))


@dataclass
class Composer:
    conn: sqlite3.Connection
    market: Market
    boundary: datetime
    knowledge: datetime
    used: set[str] = field(default_factory=set)
    _cache: dict = field(default_factory=dict)

    def __call__(self, key: InstrumentKey) -> Composition | None:
        if key not in self._cache:
            self._cache[key] = self._build(key)
        return self._cache[key]

    def _quote(self, key: InstrumentKey):
        return self.market.prices.get(key)

    def _return(self, key: InstrumentKey, currency: str | None, base: Decimal | None) -> Decimal | None:
        quote = self._quote(key)
        if quote is None or not base or not currency or quote.currency != currency:
            return None
        return quote.price / base

    def _build(self, key: InstrumentKey) -> Composition | None:
        version = version_at(self.conn, key, self.boundary, self.knowledge)
        if version is None:
            return None
        self.used.add(str(version["version_id"]))
        rows = self.conn.execute(
            """SELECT h.*, i.kind AS ikind, i.venue, i.symbol FROM etf_holdings h
               LEFT JOIN instruments i ON i.instrument_id = h.component_instrument_id WHERE h.version_id = ?
               ORDER BY h.component_key""", (version["version_id"],)).fetchall()
        net_assets = _dec(version["fund_net_assets"])
        components = []
        for r in rows:
            instrument = InstrumentKey(r["ikind"], r["venue"], r["symbol"]) if r["ikind"] else \
                InstrumentKey("unresolved", "ETF", r["component_key"])
            exposure, physical = weights(r["kind"], _dec(r["weight"]), _dec(r["market_value"]), _dec(r["notional"]),
                                         net_assets)
            price_return = self._return(instrument, r["currency"], _dec(r["price"]))
            jump = price_return is not None and not JUMP_LOW <= price_return <= JUMP_HIGH
            quote = self._quote(instrument)
            price_krw = self.market.to_krw(quote.price, quote.currency) if quote is not None else None
            components.append(Component(instrument, r["kind"], exposure or ZERO, price_return, jump,
                                        physical if r["kind"] == "derivative" else None, _dec(r["quantity"]),
                                        price_krw))
        fund_return = self._return(key, version["currency"], _dec(version["nav_per_share"]))
        multiple = None
        if version["source_kind"] == "index_proxy":
            meta = self.conn.execute("SELECT leverage FROM etf_metadata WHERE instrument_id = ?",
                                     (version["etf_id"],)).fetchone()
            multiple = _dec(meta["leverage"]) if meta else None
        return Composition(version["source_kind"], tuple(components), _dec(version["coverage"]) or ZERO, fund_return,
                           multiple, _dec(version["shares_outstanding"]))


def _dec(value) -> Decimal | None:
    return None if value is None else Decimal(value)


def component_keys(conn: sqlite3.Connection, held: set[InstrumentKey], boundary: datetime,
                   knowledge: datetime) -> set[InstrumentKey]:
    found: set[InstrumentKey] = set()
    frontier = set(held)
    for _ in range(MAX_DEPTH):
        nxt = set()
        for etf in frontier:
            version = version_at(conn, etf, boundary, knowledge)
            if version is None:
                continue
            for r in conn.execute("""SELECT i.kind, i.venue, i.symbol FROM etf_holdings h JOIN instruments i
                                     ON i.instrument_id = h.component_instrument_id WHERE h.version_id = ?""",
                                  (version["version_id"],)):
                key = InstrumentKey(r["kind"], r["venue"], r["symbol"])
                if key not in found and key not in held:
                    nxt.add(key)
        found |= nxt
        frontier = nxt
        if not frontier:
            break
    return found


def latest_version_recorded(conn: sqlite3.Connection, knowledge: datetime) -> datetime | None:
    row = conn.execute("SELECT MAX(recorded_at) AS r FROM etf_versions WHERE recorded_at <= ?",
                       (iso(knowledge),)).fetchone()
    return parse_iso(row["r"]) if row["r"] else None
