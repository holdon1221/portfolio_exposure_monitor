from __future__ import annotations

import hashlib
import json
import sqlite3
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from portfolio_monitor.classification.etf_names import benchmark
from portfolio_monitor.classification.taxonomy import Taxonomy
from portfolio_monitor.exposure.lookthrough import Component, Composition
from portfolio_monitor.exposure.valuation import Market
from portfolio_monitor.market.feeds import Session
from portfolio_monitor.models import InstrumentKey, dumps, iso, parse_iso
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import write_tx
from portfolio_monitor.storage.repo import REVOKED

SOURCE_KINDS = ("issuer_full", "pcf", "partial", "index_proxy")
SOURCE_RANK = {"issuer_full": 0, "pcf": 1, "partial": 2, "index_proxy": 3}
FULL_SOURCES = ("issuer_full", "pcf")
WEIGHT_TOLERANCE = Decimal("0.02")
COUNT_DROP_LIMIT = Decimal("0.2")
JUMP_LOW, JUMP_HIGH = Decimal("0.5"), Decimal(2)
MAX_DEPTH = 5
UNMAPPED = "[notional not mapped] "
IMMATERIAL = UNMAPPED + "[immaterial] "
INDEX_SWAP = "[index swap] "
BALANCING_KEYS = ("other-assets", "other-liabilities")
BALANCING_SUFFIX = " not itemized (fund totals)"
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
    fx_rate: Decimal | None = None
    raw_name: str | None = None


@dataclass
class Parsed:
    as_of_date: date
    source_kind: str
    holdings: list[Holding]
    fund_net_assets: Decimal | None = None
    shares_outstanding: Decimal | None = None
    fund_close: Decimal | None = None
    currency: str | None = None
    multiple: Decimal | None = None
    published_at: datetime | None = None
    effective_at: datetime | None = None
    effective_basis: str = "source"
    origin: str = "manual"
    parser_revision: str | None = None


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
        existing = current.get((key.kind, key.venue, key.symbol))
        evidence = {"registry": entry.source} | ({} if entry.leverage is None else {"multiple": str(entry.leverage)})
        if existing is None or not existing["fund"] or existing["asset_class"] == REVOKED \
                or json.loads(existing["evidence"]).get("multiple") != evidence.get("multiple"):
            row = {"taxonomy_version": taxonomy.version, "asset_class": "Equity", "source": "issuer",
                   "evidence": evidence, "confidence": ONE, "valid_from": now,
                   "entity": f"{entry.issuer} {key.symbol}", "fund": True, "themes": ()}
            repo.insert_classification(conn, instrument, row, now)


def _text(value) -> str | None:
    return None if value is None else str(value)


def _key_text(key: InstrumentKey | None) -> str | None:
    return None if key is None else f"{key.kind}:{key.venue}:{key.symbol}"


def _digest(parsed: Parsed) -> str:
    rows = sorted(dumps([h.component_key, h.kind, _key_text(h.instrument), _text(h.quantity), _text(h.weight),
                         _text(h.market_value), _text(h.notional), _text(h.price), h.currency, _text(h.fx_rate)]
                        + (["immaterial" if h.raw_name.startswith(IMMATERIAL) else "unmapped"]
                           if h.raw_name and h.raw_name.startswith(UNMAPPED) else [])
                        + ([h.raw_name.split(" | ")[0]] if h.raw_name and h.raw_name.startswith(INDEX_SWAP) else []))
                  for h in parsed.holdings)
    head = [parsed.as_of_date.isoformat(), parsed.source_kind, _text(parsed.fund_net_assets),
            _text(parsed.shares_outstanding), _text(parsed.fund_close), parsed.currency, _text(parsed.multiple),
            iso(parsed.effective_at) if parsed.effective_at else None] + \
        ([parsed.parser_revision] if parsed.parser_revision else [])
    return hashlib.sha256(dumps([head, rows]).encode()).hexdigest()


def _share(value: Decimal | None, net_assets: Decimal | None) -> Decimal | None:
    return None if value is None or not net_assets else value / net_assets


def _asof_value(quantity, price, currency, fx_rate, fund_currency) -> Decimal | None:
    if quantity is None or price is None:
        return None
    if fx_rate is not None:
        return quantity * price * fx_rate
    if currency is not None and currency == fund_currency:
        return quantity * price
    return None


def weights(kind: str, weight: Decimal | None, market_value: Decimal | None, notional: Decimal | None,
            quantity: Decimal | None, price: Decimal | None, currency: str | None, fx_rate: Decimal | None,
            net_assets: Decimal | None, fund_currency: str | None) -> tuple[Decimal | None, Decimal]:
    if kind == "derivative":
        exposure = _share(notional, net_assets)
        return (exposure if exposure is not None else weight), _share(market_value, net_assets) or ZERO
    value = market_value if market_value is not None else \
        _asof_value(quantity, price, currency, fx_rate, fund_currency)
    stated = _share(value, net_assets)
    if stated is None:
        stated = weight
    return stated, stated or ZERO


def _holding_weights(parsed: Parsed, h: Holding) -> tuple[Decimal | None, Decimal]:
    return weights(h.kind, h.weight, h.market_value, h.notional, h.quantity, h.price, h.currency, h.fx_rate,
                   parsed.fund_net_assets, parsed.currency)


def validate(parsed: Parsed, previous_count: int | None) -> tuple[str, Decimal | None, list[str]]:
    problems = []
    if parsed.source_kind not in SOURCE_KINDS:
        return "failed", None, [f"unknown source kind {parsed.source_kind}"]
    keys = [h.component_key for h in parsed.holdings]
    if not keys or len(keys) != len(set(keys)):
        problems.append("empty or duplicate components")
    for name, value in (("fund net assets", parsed.fund_net_assets), ("shares outstanding", parsed.shares_outstanding),
                        ("fund close", parsed.fund_close)):
        if value is not None and value <= 0:
            problems.append(f"{name} must be positive")
    pairs = [_holding_weights(parsed, h) for h in parsed.holdings]
    if any(exposure is None for (exposure, _), h in zip(pairs, parsed.holdings) if h.kind != "derivative"):
        problems.append("component without weight, market value, quantity value or notional")
    coverage = sum((p for _, p in pairs), ZERO) if pairs else None
    if coverage is not None and coverage > ONE + WEIGHT_TOLERANCE:
        problems.append(f"physical weights {coverage} exceed 100%")
    if parsed.source_kind in FULL_SOURCES:
        if coverage is None or abs(coverage - ONE) > WEIGHT_TOLERANCE:
            problems.append(f"physical weights {coverage} do not sum to 100%")
        count = sum(1 for h in parsed.holdings if h.kind != "cash")
        if previous_count and count < previous_count * (ONE - COUNT_DROP_LIMIT):
            problems.append(f"component count fell from {previous_count} to {count}")
    status = "failed" if problems else ("complete" if parsed.source_kind in FULL_SOURCES else "partial")
    return status, coverage, problems


def effective_time(parsed: Parsed, sessions: list[Session]) -> tuple[datetime, str] | None:
    if parsed.effective_at is not None:
        return parsed.effective_at, parsed.effective_basis
    after = datetime.combine(parsed.as_of_date + timedelta(days=1), time(0), timezone.utc)
    starts = sorted(s.start for s in sessions if s.start >= after)
    return (starts[0], "rule") if starts else None


def store_version(conn: sqlite3.Connection, etf: InstrumentKey, parsed: Parsed, source_url: str | None,
                  retrieved_at: datetime, sessions: list[Session], now: datetime) -> tuple[int | None, str]:
    etf_id = repo.instrument_id(conn, etf, now)
    digest = _digest(parsed)
    with write_tx(conn):
        same_day = conn.execute("""SELECT version_id, sha256, effective_at, effective_basis, completeness
                                   FROM etf_versions
                                   WHERE etf_id = ? AND source_kind = ? AND origin = ? AND as_of_date = ?
                                   ORDER BY recorded_at DESC, version_id DESC LIMIT 1""",
                                (etf_id, parsed.source_kind, parsed.origin, parsed.as_of_date.isoformat())).fetchone()
        if same_day is not None and same_day["sha256"] == digest:
            status = "failed: unchanged" if same_day["completeness"] == "failed" else "unchanged"
            _retrieval(conn, etf_id, retrieved_at, parsed, digest, same_day["version_id"], status, source_url)
            return same_day["version_id"], status
        prior = conn.execute("""SELECT version_id, effective_at, effective_basis FROM etf_versions
                                WHERE etf_id = ? AND source_kind = ? AND origin = ? AND as_of_date = ?
                                  AND completeness != 'failed'
                                ORDER BY recorded_at DESC, version_id DESC LIMIT 1""",
                             (etf_id, parsed.source_kind, parsed.origin, parsed.as_of_date.isoformat())).fetchone()
        if prior is not None and parsed.effective_at is None:
            timing = parse_iso(prior["effective_at"]), prior["effective_basis"]
        else:
            timing = effective_time(parsed, sessions)
        if timing is None:
            _retrieval(conn, etf_id, retrieved_at, parsed, digest, None, "deferred: no session calendar", source_url)
            return None, "deferred"
        multiple = parsed.multiple
        if multiple is None and parsed.source_kind == "index_proxy":
            meta = conn.execute("SELECT leverage FROM etf_metadata WHERE instrument_id = ?", (etf_id,)).fetchone()
            multiple = _dec(meta["leverage"]) if meta else None
        last = conn.execute("""SELECT version_id FROM etf_versions
                               WHERE etf_id = ? AND source_kind = ? AND origin = ? AND completeness != 'failed'
                                 AND as_of_date < ? AND parser_revision IS ?
                               ORDER BY as_of_date DESC, recorded_at DESC, version_id DESC LIMIT 1""",
                            (etf_id, parsed.source_kind, parsed.origin, parsed.as_of_date.isoformat(),
                             parsed.parser_revision)).fetchone()
        meta = conn.execute("SELECT index_id FROM etf_metadata WHERE instrument_id = ?", (etf_id,)).fetchone()
        previous = None if last is None else conn.execute(
            "SELECT COUNT(*) AS n FROM etf_holdings WHERE version_id = ? AND kind != 'cash'",
            (last["version_id"],)).fetchone()["n"]
        completeness, coverage, problems = validate(parsed, previous)
        cur = conn.execute(
            """INSERT INTO etf_versions (etf_id, as_of_date, effective_at, effective_basis, published_at, retrieved_at,
                 recorded_at, source_kind, source_url, sha256, completeness, coverage, fund_net_assets,
                 shares_outstanding, supersedes_version_id, is_correction, fund_close, currency, multiple, origin,
                 index_id, parser_revision) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (etf_id, parsed.as_of_date.isoformat(), iso(timing[0]), timing[1],
             iso(parsed.published_at) if parsed.published_at else None, iso(retrieved_at), iso(now),
             parsed.source_kind, source_url, digest, completeness, _text(coverage),
             _text(parsed.fund_net_assets), _text(parsed.shares_outstanding),
             prior["version_id"] if prior else None, int(prior is not None), _text(parsed.fund_close),
             parsed.currency, _text(multiple), parsed.origin, meta["index_id"] if meta else None,
             parsed.parser_revision))
        version_id = cur.lastrowid
        if not problems:
            for h in parsed.holdings:
                component = repo.instrument_id(conn, h.instrument, now) if h.instrument else None
                conn.execute(
                    """INSERT INTO etf_holdings (version_id, component_key, component_instrument_id, kind, quantity,
                         weight, market_value, notional, raw_name, price, currency, fx_rate)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (version_id, h.component_key, component, h.kind, _text(h.quantity), _text(h.weight),
                     _text(h.market_value), _text(h.notional), h.raw_name, _text(h.price), h.currency,
                     _text(h.fx_rate)))
        status = "failed: " + "; ".join(problems) if problems else ("correction" if prior else "new")
        _retrieval(conn, etf_id, retrieved_at, parsed, digest, version_id, status[:200], source_url)
    return version_id, status


def _retrieval(conn, etf_id, retrieved_at, parsed, digest, version_id, status, source_url) -> None:
    conn.execute("""INSERT INTO etf_retrievals (etf_id, retrieved_at, as_of_date, sha256, version_id, status,
                      source_url) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                 (etf_id, iso(retrieved_at), parsed.as_of_date.isoformat(), digest, version_id, status, source_url))


def version_at(conn: sqlite3.Connection, etf: InstrumentKey, boundary: datetime,
               knowledge: datetime) -> sqlite3.Row | None:
    rows = conn.execute(
        """SELECT v.* FROM etf_versions v JOIN instruments i ON i.instrument_id = v.etf_id
           WHERE i.kind = ? AND i.venue = ? AND i.symbol = ? AND v.completeness != 'failed'
             AND v.effective_at <= ? AND v.recorded_at <= ? AND NOT EXISTS (
               SELECT 1 FROM etf_versions c WHERE c.supersedes_version_id = v.version_id AND c.origin = v.origin
                 AND c.completeness != 'failed' AND c.recorded_at <= ?)""",
        (etf.kind, etf.venue, etf.symbol, iso(boundary), iso(knowledge), iso(knowledge))).fetchall()
    if not rows:
        legacy = etf.legacy_scraped_fund()
        return version_at(conn, legacy, boundary, knowledge) if legacy is not None else None
    best_rank = min(SOURCE_RANK[r["source_kind"]] for r in rows)
    return max((r for r in rows if SOURCE_RANK[r["source_kind"]] == best_rank),
               key=lambda r: (r["effective_at"], r["recorded_at"], r["version_id"]))


@dataclass
class Composer:
    conn: sqlite3.Connection
    market: Market
    boundary: datetime
    knowledge: datetime
    carried_forward: Callable[[sqlite3.Row], bool] = lambda version: False
    used: set[str] = field(default_factory=set)
    isins_used: set[str] = field(default_factory=set)
    flags: set[str] = field(default_factory=set)
    recorded: datetime | None = None
    _cache: dict = field(default_factory=dict)
    _isins: dict | None = None

    def __call__(self, key: InstrumentKey) -> Composition | None:
        if self._isins is None:
            self._isins = repo.isin_rows(self.conn, self.knowledge)
        if key not in self._cache:
            self._cache[key] = self._build(key)
        return self._cache[key]

    def _fx(self, source: str | None, target: str | None) -> Decimal | None:
        if source is None or target is None:
            return None
        if source == target:
            return ONE
        rate, base = self.market.fx.get(source), self.market.fx.get(target)
        return rate / base if rate is not None and base else None

    def _component_return(self, key: InstrumentKey, row,
                          fund_currency: str | None) -> tuple[Decimal | None, Decimal | None]:
        quote = self.market.prices.get(key)
        price = _dec(row["price"])
        if quote is None or not price or row["currency"] is None or quote.currency != row["currency"]:
            return None, None
        local = quote.price / price
        fx_now = self._fx(row["currency"], fund_currency)
        fx_asof = _dec(row["fx_rate"]) or (ONE if row["currency"] == fund_currency else None)
        if fx_now is None or not fx_asof:
            return None, local
        return local * fx_now / fx_asof, local

    def _build(self, key: InstrumentKey) -> Composition | None:
        version = version_at(self.conn, key, self.boundary, self.knowledge)
        if version is None:
            return None
        self.used.add(str(version["version_id"]))
        recorded = parse_iso(version["recorded_at"])
        self.recorded = recorded if self.recorded is None else max(self.recorded, recorded)
        rows = self.conn.execute(
            """SELECT h.*, i.kind AS ikind, i.venue, i.symbol FROM etf_holdings h
               LEFT JOIN instruments i ON i.instrument_id = h.component_instrument_id WHERE h.version_id = ?
               ORDER BY h.component_key""", (version["version_id"],)).fetchall()
        net_assets, currency = _dec(version["fund_net_assets"]), version["currency"]
        components = []
        for r in rows:
            swap_ref = r["kind"] == "derivative" and (r["raw_name"] or "").startswith(INDEX_SWAP)
            instrument = InstrumentKey(r["ikind"], r["venue"], r["symbol"]) if r["ikind"] and not swap_ref else None
            if swap_ref:
                ref, _, label = r["raw_name"][len(INDEX_SWAP):].split(" | ")[0].partition(" ")
                instrument = InstrumentKey("index", "SWAP", f"{label[:40]} [{ref}]")
            mapped = self._isins.get(r["component_key"]) if instrument is None and r["kind"] != "cash" else None
            if mapped is not None:
                instrument = mapped[0]
                self.isins_used.add(f"{r['component_key']}@{mapped[1]}")
                recorded = parse_iso(mapped[1])
                self.recorded = recorded if self.recorded is None else max(self.recorded, recorded)
            if instrument is None and r["kind"] == "cash" and version["origin"] == "sec" \
                    and r["component_key"] in BALANCING_KEYS and (r["raw_name"] or "").endswith(BALANCING_SUFFIX):
                instrument = InstrumentKey("unitemized", "ETF", r["component_key"])
            instrument = instrument or InstrumentKey("unresolved", "ETF", r["component_key"])
            derivative = r["kind"] == "derivative"
            marker = derivative and (r["raw_name"] or "").startswith(UNMAPPED)
            exposure, physical = weights(r["kind"], _dec(r["weight"]), _dec(r["market_value"]), _dec(r["notional"]),
                                         _dec(r["quantity"]), _dec(r["price"]), r["currency"], _dec(r["fx_rate"]),
                                         net_assets, currency)
            price_return, local = self._component_return(instrument, r, currency)
            jump = local is not None and not JUMP_LOW <= local <= JUMP_HIGH
            if jump:
                self.flags.add(f"possible_corporate_action:{_key_text(key)}:{_key_text(instrument)}")
            if derivative:
                quantity = None if marker else _dec(r["notional"])
                price_krw = self.market.to_krw(ONE, currency)
            else:
                quote = self.market.prices.get(instrument)
                quantity = _dec(r["quantity"])
                price_krw = self.market.to_krw(quote.price, quote.currency) if quote is not None else None
            if marker:
                exposure = None
            weight = exposure if derivative else exposure or ZERO
            component = Component(instrument, r["kind"], weight, price_return, jump,
                                  physical if derivative else None, quantity, price_krw)
            components.append(component)
        fund_quote = self.market.prices.get(key)
        close = _dec(version["fund_close"])
        fund_return = fund_quote.price / close if fund_quote is not None and close and currency \
            and fund_quote.currency == currency else None
        full = version["source_kind"] in FULL_SOURCES
        coverage = ONE if full else _dec(version["coverage"]) or ZERO
        multiple = _dec(version["multiple"]) if version["source_kind"] == "index_proxy" else None
        carried = self.carried_forward(version)
        if carried:
            self.flags.add(f"holdings_carried_forward:{_key_text(key)}")
        return Composition(version["source_kind"], tuple(components), coverage, fund_return, multiple,
                           _dec(version["shares_outstanding"]), "estimated" if carried else None,
                           benchmark(version["index_id"]))


def _dec(value) -> Decimal | None:
    return None if value is None else Decimal(value)


def component_keys(conn: sqlite3.Connection, held: set[InstrumentKey], boundary: datetime,
                   knowledge: datetime) -> set[InstrumentKey]:
    found: set[InstrumentKey] = set()
    frontier = set(held)
    isins = repo.isin_keys(conn, knowledge)
    for _ in range(MAX_DEPTH):
        nxt = set()
        for etf in frontier:
            version = version_at(conn, etf, boundary, knowledge)
            if version is None:
                continue
            for r in conn.execute("""SELECT h.component_key, i.kind, i.venue, i.symbol FROM etf_holdings h
                                     LEFT JOIN instruments i ON i.instrument_id = h.component_instrument_id
                                     WHERE h.version_id = ? AND h.kind != 'cash'""", (version["version_id"],)):
                key = InstrumentKey(r["kind"], r["venue"], r["symbol"]) if r["kind"] else isins.get(r["component_key"])
                if key is None:
                    continue
                if key not in found and key not in held:
                    nxt.add(key)
        found |= nxt
        frontier = nxt
        if not frontier:
            break
    return found
