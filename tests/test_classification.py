import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from portfolio_monitor.classification.resolver import (
    classification_row,
    classifier_at,
    load_overrides,
    queue_unclassified,
    rule_classification,
    sync_overrides,
)
from portfolio_monitor.classification.taxonomy import SECTORS, TaxonomyError, load_taxonomy
from portfolio_monitor.models import InstrumentKey as K
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
TAX = load_taxonomy()
AAPL, SAMSUNG = K("stock", "US", "AAPL"), K("stock", "XKRX", "005930")


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "c.db")
    migrate(c)
    return c


def test_taxonomy_structure():
    assert TAX.version == "pem-2026.1"
    assert {p[0] for p in TAX.paths.values()} == set(SECTORS)
    assert TAX.path("Memory") == ("Information Technology", "Semiconductors & Equipment", "Semiconductor Devices",
                                  "Memory")
    assert TAX.themes["Cybersecurity Software"] == ("cybersecurity",)
    assert "Memory" not in {theme for themes in TAX.themes.values() for theme in themes}


@pytest.mark.parametrize("mutate", [
    lambda d: d["sectors"].pop("Utilities"),
    lambda d: d["sectors"]["Energy"]["Energy"]["Oil, Gas & Fuels"].append("Memory"),
    lambda d: d["themes"].update(bad=["Nope"]),
    lambda d: d["sectors"]["Energy"]["Energy"].update({"Empty": []}),
])
def test_invalid_taxonomy_rejected(tmp_path, mutate):
    data = json.loads((load_taxonomy.__defaults__[0]).read_text())
    mutate(data)
    path = tmp_path / "t.json"
    path.write_text(json.dumps(data))
    with pytest.raises(TaxonomyError):
        load_taxonomy(path)


@pytest.mark.parametrize("symbol,asset_class,entity", [
    ("USDT", "Stablecoins", "USDT"), ("usdc", "Stablecoins", "USDC"), ("BTC", "Cryptocurrency", "BTC"),
    ("USD", "Cash", "cash:USD"), ("KRW", "Cash", "cash:KRW"),
])
def test_rules(symbol, asset_class, entity):
    cls = rule_classification(K("asset", "CRYPTO", symbol))
    assert (cls.asset_class, cls.entity) == (asset_class, entity)


def test_rules_ignore_non_crypto():
    assert rule_classification(AAPL) is None


def test_classification_row_validation():
    with pytest.raises(TaxonomyError):
        classification_row(TAX, "Equity", "sec", T0, D(1))
    with pytest.raises(TaxonomyError):
        classification_row(TAX, "Equity", "sec", T0, D(1), "Quantum Widgets")
    with pytest.raises(TaxonomyError):
        classification_row(TAX, "Cash", "sec", T0, D(1))
    fund = classification_row(TAX, "Equity", "override", T0, D(1), fund=True, entity="Some ETF")
    assert fund["sector"] is None and fund["fund"] is True
    other = classification_row(TAX, "Other", "issuer", T0, D("0.5"), entity="Odd Product")
    assert other["asset_class"] == "Other"


def test_overrides_sync_is_idempotent_and_point_in_time(conn):
    overrides = load_overrides(TAX, T0)
    assert sync_overrides(conn, overrides, T0) == 2
    assert sync_overrides(conn, overrides, T0 + timedelta(hours=1)) == 0
    classify, refs = classifier_at(conn, T0, T0)
    cls = classify(SAMSUNG)
    assert (cls.sub_industry, cls.entity, cls.fund) == ("Memory", "Samsung Electronics", False)
    assert len(refs) == 2
    assert classifier_at(conn, T0 - timedelta(seconds=1), T0)[0](SAMSUNG) is None


def test_precedence_and_recency(conn):
    iid = repo.instrument_id(conn, AAPL, T0)
    repo.insert_classification(conn, iid, classification_row(TAX, "Equity", "issuer", T0, D("0.6"),
                                                              "Consumer Software", "Apple"), T0)
    repo.insert_classification(conn, iid, classification_row(TAX, "Equity", "sec", T0 - timedelta(days=1), D("0.9"),
                                                              "Computers & Storage", "Apple"), T0)
    classify, _ = classifier_at(conn, T0, T0)
    assert classify(AAPL).sub_industry == "Computers & Storage"
    later = T0 + timedelta(days=1)
    repo.insert_classification(conn, iid, classification_row(TAX, "Equity", "sec", later, D("0.9"),
                                                              "Home Appliances & Consumer Electronics", "Apple"), later)
    assert classifier_at(conn, later, later)[0](AAPL).sub_industry == "Home Appliances & Consumer Electronics"
    assert classifier_at(conn, later, T0)[0](AAPL).sub_industry == "Computers & Storage"
    repo.insert_classification(conn, iid, classification_row(TAX, "Equity", "override", T0 - timedelta(days=9),
                                                              D(1), "Computers & Storage", "Apple Inc."), later)
    assert classifier_at(conn, later, later)[0](AAPL).entity == "Apple Inc."


def test_unknown_source_rejected(conn):
    iid = repo.instrument_id(conn, AAPL, T0)
    row = classification_row(TAX, "Equity", "guess", T0, D(1), "Memory")
    with pytest.raises(ValueError):
        repo.insert_classification(conn, iid, row, T0)


def test_queue_unclassified_and_clear_on_insert(conn):
    classify, _ = classifier_at(conn, T0, T0)
    btc = K("asset", "CRYPTO", "BTC")
    missing = queue_unclassified(conn, [AAPL, btc], classify, T0)
    assert missing == [AAPL]
    queue_unclassified(conn, [AAPL], classify, T0 + timedelta(days=1))
    row = conn.execute("SELECT attempts, first_at FROM reclassification_queue").fetchone()
    assert row["attempts"] == 2 and row["first_at"].startswith("2026-12-01")
    repo.insert_classification(conn, repo.instrument_id(conn, AAPL, T0),
                               classification_row(TAX, "Equity", "sec", T0, D(1), "Computers & Storage"), T0)
    assert conn.execute("SELECT COUNT(*) FROM reclassification_queue").fetchone()[0] == 0


def test_classification_rows_are_append_only(conn):
    iid = repo.instrument_id(conn, AAPL, T0)
    repo.insert_classification(conn, iid, classification_row(TAX, "Equity", "sec", T0, D(1), "Memory"), T0)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE classifications SET sector = 'x'")
