from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from portfolio_monitor.classification.taxonomy import Taxonomy, TaxonomyError
from portfolio_monitor.exposure.lookthrough import CASH_EQUIVALENT, EQUITY, FIXED_INCOME, INDEX, Classification
from portfolio_monitor.models import InstrumentKey

LEVELS = ("sector", "industry_group", "industry", "sub_industry")
TYPES = ("single_sector", "index", "covered_call", "bond", "cash_equivalent")
MATURITIES = ("ultra_short", "short", "intermediate", "long")
CASH_KINDS = ("mmf", "rp", "ultra_short_bond")
DEFAULT_BOUNDS = (Decimal("0.25"), Decimal(3), Decimal(10))
DOCUMENT_RE = re.compile(r"https://[A-Za-z0-9.-]+\.[A-Za-z]{2,}/\S{1,300}")
CODE_RE = re.compile(r"[A-Z]{2,10}")
FIELDS = {"kind", "venue", "symbol", "type", "multiple", "index", "country", "region", "maturity", "cash_kind",
          "document", "statement", "document_date", *LEVELS}


@dataclass(frozen=True)
class Product:
    key: InstrumentKey
    type: str
    multiple: Decimal
    classification: Classification
    document: str
    document_date: str

    @property
    def ref(self) -> str:
        return f"{self.key.kind}:{self.key.venue}:{self.key.symbol}@{self.document_date}"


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


def _product(taxonomy: Taxonomy, item: dict) -> Product:
    if set(item) - FIELDS:
        raise TaxonomyError(f"unknown product fields {sorted(set(item) - FIELDS)}")
    kind, venue, symbol = (_text(item, k) for k in ("kind", "venue", "symbol"))
    kind_type = _text(item, "type")
    document, statement = _text(item, "document"), _text(item, "statement")
    if not kind or not venue or not symbol or kind_type not in TYPES:
        raise TaxonomyError("products need kind, venue, symbol and a known type")
    if not document or not DOCUMENT_RE.fullmatch(document) or not statement:
        raise TaxonomyError("products need an https document and the quoted statement")
    try:
        document_date = date.fromisoformat(str(item.get("document_date"))).isoformat()
        multiple = Decimal(str(item.get("multiple", "1")))
    except (ValueError, InvalidOperation):
        raise TaxonomyError("products need a document_date and a decimal multiple") from None
    if not multiple.is_finite() or multiple == 0 or abs(multiple) > 5:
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
    maturity, cash_kind = _text(item, "maturity"), _text(item, "cash_kind")
    padded = levels + (None,) * (4 - len(levels))
    entity = f"{kind}:{venue}:{symbol}"
    if kind_type in ("single_sector", "covered_call"):
        if not levels or maturity or cash_kind:
            raise TaxonomyError(f"{kind_type} products need taxonomy levels only")
        cls = Classification(EQUITY, *padded, entity=entity, country=country or region, index=index)
    elif kind_type == "index":
        if not index or maturity or cash_kind:
            raise TaxonomyError("index products need an index name")
        cls = Classification(EQUITY, *padded, entity=entity, country=country or region, index=index) if levels \
            else Classification(INDEX, entity=index, country=country or region, index=index)
    elif kind_type == "bond":
        if maturity not in MATURITIES or levels or cash_kind or multiple != 1:
            raise TaxonomyError("bond products need a maturity bucket and no leverage")
        cls = Classification(CASH_EQUIVALENT, entity="ultra_short_bond") if maturity == "ultra_short" \
            else Classification(FIXED_INCOME, entity=maturity, country=country or region)
    else:
        if cash_kind not in CASH_KINDS or levels or maturity or multiple != 1:
            raise TaxonomyError("cash-equivalent products need a cash_kind and no leverage")
        cls = Classification(CASH_EQUIVALENT, entity=cash_kind)
    return Product(InstrumentKey(kind, venue, symbol), kind_type, multiple, cls, document, document_date)


def load_products(taxonomy: Taxonomy, path: Path) -> dict[InstrumentKey, Product]:
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    entries = data.get("product", [])
    if set(data) - {"product"} or not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise TaxonomyError("product file must contain only [[product]] tables")
    out = {}
    for item in entries:
        product = _product(taxonomy, item)
        if product.key in out:
            raise TaxonomyError(f"duplicate product {product.key}")
        out[product.key] = product
    return out
