from __future__ import annotations

import hashlib
import json
import re
import tomllib
import sqlite3
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from portfolio_monitor.classification.etf_names import benchmark
from portfolio_monitor.classification.taxonomy import Taxonomy, TaxonomyError
from portfolio_monitor.exposure.lookthrough import CASH_EQUIVALENT, EQUITY, FIXED_INCOME, INDEX, Classification, \
    symbol as entity_key
from portfolio_monitor.models import InstrumentKey, iso, parse_iso
from portfolio_monitor.storage.db import write_tx

LEVELS = ("sector", "industry_group", "industry", "sub_industry")
TYPES = ("single_sector", "index", "covered_call", "bond", "cash_equivalent")
CASH_KINDS = ("mmf", "rp", "ultra_short_bond")
DEFAULT_BOUNDS = (Decimal("0.25"), Decimal(3), Decimal(10))
DOCUMENT_RE = re.compile(r"https://[A-Za-z0-9.-]+\.[A-Za-z]{2,}/\S{1,300}")
CODE_RE = re.compile(r"[A-Z]{2,10}")
FIELDS = {"kind", "venue", "symbol", "type", "multiple", "index", "country", "region", "maturity_years", "cash_kind",
          "document", "statement", "document_date", *LEVELS}


@dataclass(frozen=True)
class Product:
    key: InstrumentKey
    type: str
    multiple: Decimal
    classification: Classification
    document: str
    document_date: str
    digest: str
    entry: str
    recorded_at: datetime | None = None
    version_id: int | None = None

    @property
    def ref(self) -> str:
        version = f"#v{self.version_id}" if self.version_id is not None else ""
        return f"{self.key.kind}:{self.key.venue}:{self.key.symbol}@{self.document_date}#{self.digest[:16]}{version}"


def maturity_bucket(years: Decimal, bounds: tuple[Decimal, Decimal, Decimal] = DEFAULT_BOUNDS) -> str:
    if years < 0:
        raise ValueError("remaining maturity must not be negative")
    if years <= bounds[0]:
        return "ultra_short"
    if years <= bounds[1]:
        return "short"
    return "intermediate" if years <= bounds[2] else "long"


def _text(item: dict, name: str) -> str | None:
    value = item.get(name)
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise TaxonomyError(f"product field {name} must be a non-empty string")
    return value.strip() if value else None


def _decimal(value, name: str, limit: int) -> Decimal:
    if not isinstance(value, str):
        raise TaxonomyError(f"product {name} must be a quoted decimal string")
    try:
        number = Decimal(value)
    except (ValueError, InvalidOperation):
        raise TaxonomyError(f"product {name} must be a decimal") from None
    if not number.is_finite() or number.adjusted() > limit:
        raise TaxonomyError(f"product {name} is out of range")
    return number


def _bounds(data: dict) -> tuple[Decimal, Decimal, Decimal]:
    table = data.get("bond_maturity", {})
    if not isinstance(table, dict) or set(table) - {"bounds"}:
        raise TaxonomyError("bond_maturity must only define bounds")
    raw = table.get("bounds", [str(b) for b in DEFAULT_BOUNDS])
    bounds = tuple(_decimal(b, "maturity bound", 3) for b in raw) if isinstance(raw, list) else ()
    if len(bounds) != 3 or not Decimal(0) < bounds[0] < bounds[1] < bounds[2]:
        raise TaxonomyError("bond maturity bounds must be three increasing positive years")
    return bounds


def _product(taxonomy: Taxonomy, item: dict, bounds: tuple[Decimal, Decimal, Decimal]) -> Product:
    if set(item) - FIELDS:
        raise TaxonomyError(f"unknown product fields {sorted(set(item) - FIELDS)}")
    kind, venue, symbol = (_text(item, k) for k in ("kind", "venue", "symbol"))
    kind_type = _text(item, "type")
    document, statement = _text(item, "document"), _text(item, "statement")
    if not kind or not venue or not symbol or kind_type not in TYPES:
        raise TaxonomyError("products need kind, venue, symbol and a known type")
    if kind not in ("stock", "etf", "fund"):
        raise TaxonomyError("products must be listed securities (kind stock, etf or fund)")
    if not document or not DOCUMENT_RE.fullmatch(document) or not statement:
        raise TaxonomyError("products need an https document and the quoted statement")
    try:
        document_date = date.fromisoformat(str(item.get("document_date"))).isoformat()
    except ValueError:
        raise TaxonomyError("products need a document_date") from None
    if "multiple" not in item:
        raise TaxonomyError("products need an explicit signed multiple")
    multiple = _decimal(item["multiple"], "multiple", 0)
    if multiple == 0 or abs(multiple) > 5:
        raise TaxonomyError("product multiple must be non-zero and at most 5 in absolute value")
    levels = tuple(item[k] for k in LEVELS if k in item)
    if set(item) & set(LEVELS) != set(LEVELS[:len(levels)]) or not all(isinstance(v, str) and v for v in levels):
        raise TaxonomyError("product taxonomy levels must be contiguous from the sector")
    if len(levels) == 4 and taxonomy.path(levels[3]) != levels:
        raise TaxonomyError("product levels do not match the taxonomy")
    if 0 < len(levels) < 4:
        taxonomy.prefix(levels)
    index, country, region = _text(item, "index"), _text(item, "country"), _text(item, "region")
    if (country and not CODE_RE.fullmatch(country)) or (region and not CODE_RE.fullmatch(region)):
        raise TaxonomyError("country and region must be upper-case codes")
    years = _decimal(item["maturity_years"], "maturity_years", 3) if "maturity_years" in item else None
    cash_kind = _text(item, "cash_kind")
    padded = levels + (None,) * (4 - len(levels))
    entity = entity_key(InstrumentKey(kind, venue, symbol))
    if years is not None and kind_type != "bond":
        raise TaxonomyError("only bond products take maturity_years")
    if kind_type == "single_sector" or (kind_type == "covered_call" and levels):
        if not levels or cash_kind:
            raise TaxonomyError(f"{kind_type} products need taxonomy levels")
        cls = Classification(EQUITY, *padded, entity=entity, country=country or region, index=index)
    elif kind_type in ("index", "covered_call"):
        if not index or cash_kind:
            raise TaxonomyError("index products need an index name")
        cls = Classification(EQUITY, *padded, entity=entity, country=country or region, index=index) if levels \
            else Classification(INDEX, entity=index, country=country or region, index=index)
    elif kind_type == "bond":
        if years is None or years < 0 or levels or cash_kind:
            raise TaxonomyError("bond products need a documented remaining maturity")
        maturity = maturity_bucket(years, bounds)
        if maturity == "ultra_short" and multiple == 1:
            cls = Classification(CASH_EQUIVALENT, entity="ultra_short_bond")
        else:
            cls = Classification(FIXED_INCOME, entity=entity, country=country or region, index=index,
                                 maturity=maturity)
    else:
        if cash_kind not in CASH_KINDS or levels or multiple != 1:
            raise TaxonomyError("cash-equivalent products need a cash_kind and no leverage")
        cls = Classification(CASH_EQUIVALENT, entity=cash_kind)
    digest = hashlib.sha256(json.dumps([item, [str(b) for b in bounds]], sort_keys=True, default=str).encode())
    stored = {k: v for k, v in asdict(cls).items() if k not in ("active", "named")}
    entry = json.dumps({"type": kind_type, "multiple": str(multiple), "classification": stored,
                        "document": document, "document_date": document_date}, sort_keys=True)
    return Product(InstrumentKey(kind, venue, symbol), kind_type, multiple, cls, document, document_date,
                   digest.hexdigest(), entry)


def load_products(taxonomy: Taxonomy, path: Path) -> dict[InstrumentKey, Product]:
    return load_products_text(taxonomy, path.read_bytes().decode())


def load_products_text(taxonomy: Taxonomy, text: str) -> dict[InstrumentKey, Product]:
    data = tomllib.loads(text)
    entries = data.get("product", [])
    if set(data) - {"product", "bond_maturity"} or not isinstance(entries, list) \
            or not all(isinstance(e, dict) for e in entries):
        raise TaxonomyError("product file must contain only [[product]] tables and bond_maturity")
    bounds = _bounds(data)
    out = {}
    for item in entries:
        product = _product(taxonomy, item, bounds)
        if product.key in out:
            raise TaxonomyError(f"duplicate product {product.key}")
        out[product.key] = product
    return out


def _key_text(key: InstrumentKey) -> str:
    return json.dumps([key.kind, key.venue, key.symbol])


def record_products(conn: sqlite3.Connection, products: dict[InstrumentKey, Product], now: datetime) -> int:
    written = 0
    with write_tx(conn):
        latest = {r[0]: (r[1], r[2]) for r in conn.execute(
            """SELECT instrument_key, digest, entry FROM product_versions v WHERE version_id = (
                 SELECT version_id FROM product_versions WHERE instrument_key = v.instrument_key
                 ORDER BY recorded_at DESC, version_id DESC LIMIT 1)""")}
        rows = {_key_text(k): (p.digest, p.entry) for k, p in products.items()}
        rows |= {k: (None, None) for k, (digest, _) in latest.items() if digest is not None and k not in rows}
        for key, (digest, entry) in sorted(rows.items()):
            if latest.get(key, (None, None)) != (digest, entry):
                conn.execute("INSERT INTO product_versions (instrument_key, recorded_at, digest, entry) "
                             "VALUES (?, ?, ?, ?)", (key, iso(now), digest, entry))
                written += 1
    return written


class ProductLookup:
    def __init__(self, conn: sqlite3.Connection, knowledge: datetime):
        self.products: dict[InstrumentKey, Product] = {}
        self.removed: dict[InstrumentKey, tuple[datetime, int]] = {}
        self.used: set[str] = set()
        self.recorded: datetime | None = None
        self.failed: list[str] = []
        rows = conn.execute(
            """SELECT instrument_key, recorded_at, entry, version_id, digest FROM product_versions v WHERE version_id = (
                 SELECT version_id FROM product_versions WHERE instrument_key = v.instrument_key AND recorded_at <= ?
                 ORDER BY recorded_at DESC, version_id DESC LIMIT 1)""", (iso(knowledge),)).fetchall()
        for key, recorded, entry, version_id, digest in rows:
            instrument = InstrumentKey(*json.loads(key))
            if entry is None:
                self.removed[instrument] = (parse_iso(recorded), version_id)
                continue
            try:
                stored = json.loads(entry)
                cls = Classification(**stored["classification"])
                product = Product(instrument, stored["type"], Decimal(stored["multiple"]),
                                  replace(cls, index=benchmark(cls.index)), stored["document"],
                                  stored["document_date"], digest, entry, parse_iso(recorded), version_id)
            except (ValueError, TypeError, KeyError, ArithmeticError):
                self.failed.append(key)
                continue
            self.products[instrument] = product

    def _note(self, ref: str, recorded: datetime) -> None:
        self.used.add(ref)
        self.recorded = recorded if self.recorded is None else max(self.recorded, recorded)

    def __call__(self, key: InstrumentKey) -> Product | None:
        product = self.products.get(key)
        if product is None and key.kind in ("stock", "etf"):
            alternate = InstrumentKey("etf" if key.kind == "stock" else "stock", key.venue, key.symbol)
            removed = self.removed.get(key)
            alternate_removed = self.removed.get(alternate)
            product = self.products.get(alternate)
            if product is None and alternate_removed and (removed is None or alternate_removed > removed):
                key = alternate
        elif product is None and key not in self.removed and (legacy := key.legacy_scraped_fund()) is not None:
            key = legacy
            product = self.products.get(key)
        if product is not None:
            self._note(product.ref, product.recorded_at)
        if key in self.removed:
            recorded, version_id = self.removed[key]
            self._note(f"{_key_text(key)}@removed#v{version_id}", recorded)
        return product
