import asyncio
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest

from portfolio_monitor.classification.resolver import sync_toss, toss_rows
from portfolio_monitor.classification.sic import load_sic_mapping, sic_rows
from portfolio_monitor.classification.taxonomy import TaxonomyError, load_taxonomy
from portfolio_monitor.etf.sec import SecClient, SecError, parse_company_sic
from portfolio_monitor.exposure.aggregate import aggregate
from portfolio_monitor.exposure.lookthrough import Classification, Leaf
from portfolio_monitor.models import InstrumentKey as K
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate

NOW = datetime(2026, 12, 19, tzinfo=timezone.utc)
AGENT = "Example Monitor ops@example.invalid"
TAX = load_taxonomy()
A, B, C, E = K("stock", "US", "AAA"), K("stock", "US", "BBB"), K("stock", "US", "CCC"), K("stock", "US", "EEE")


def company_feed(cik, sic):
    sic_xml = f"<assigned-sic>{sic}</assigned-sic>" if sic is not None else ""
    return (f'<?xml version="1.0" encoding="ISO-8859-1"?><feed xmlns="http://www.w3.org/2005/Atom">'
            f"<company-info>{sic_xml}<cik>{cik}</cik></company-info></feed>").encode()


def test_company_feed_parsing():
    assert parse_company_sic(company_feed("0000000001", "2834"), "0000000001") == "2834"
    assert parse_company_sic(company_feed("0000000001", None), "0000000001") is None
    for body in (company_feed("0000000001", "28X4"), company_feed("0000000002", "2834"),
                 b'<html><body>maintenance</body></html>',
                 b'<feed xmlns="http://www.w3.org/2005/Atom"><title>x</title></feed>'):
        with pytest.raises(SecError):
            parse_company_sic(body, "0000000001")


def test_shipped_sic_mapping_and_validation(tmp_path):
    mapping = load_sic_mapping(TAX)
    assert mapping["2836"] == ("Health Care", "Pharmaceuticals & Biotechnology", "Biotechnology", "Biotechnology")
    assert mapping["2834"] == ("Health Care", "Pharmaceuticals & Biotechnology")
    for text in ('[[sic]]\ncode = "2834"\nindustry = "Biotechnology"\n',
                 '[[sic]]\ncode = "28"\nsector = "Health Care"\n',
                 '[[sic]]\ncode = "2834"\nsector = "Health Care"\nindustry_group = "Banks"\n',
                 '[[sic]]\ncode = "2834"\nsector = "Financials"\nindustry_group = "Banks"\nindustry = "Banks"\n'
                 'sub_industry = "Biotechnology"\n',
                 '[[sic]]\ncode = "2834"\nsector = "Health Care"\n[[sic]]\ncode = "2834"\nsector = "Health Care"\n',
                 '[[sic]]\ncode = "2834"\nsector = "Health Care"\nnote = "x"\n'):
        f = tmp_path / "m.toml"
        f.write_text(text)
        with pytest.raises(TaxonomyError):
            load_sic_mapping(TAX, f)


def test_sic_rows_fill_gaps_and_break_toss_conflicts_only_with_agreement():
    mapping = load_sic_mapping(TAX)
    problems = {A: "not_in_toss_sectors", B: "conflicting_toss_sectors", C: "conflicting_toss_sectors",
                E: "conflicting_toss_sectors", K("stock", "US", "FFF"): "not_in_toss_sectors"}
    candidates = {B: {"Biotechnology", "Medical Devices"}, C: {"Logic & Processors", "Memory"},
                  E: {"Logic & Processors", "Enterprise Applications"}}
    codes = {A: "2834", B: "2836", C: "3674", E: "3841", K("stock", "US", "FFF"): "9999"}
    rows = sic_rows(TAX, problems, candidates, codes, mapping, NOW)
    assert set(rows) == {A, B, C}
    assert (rows[A]["sector"], rows[A]["industry_group"], rows[A]["industry"], rows[A]["sub_industry"]) == \
        ("Health Care", "Pharmaceuticals & Biotechnology", None, None)
    assert rows[B]["sub_industry"] == "Biotechnology" and rows[B]["evidence"]["toss_candidates"]
    assert rows[C]["industry"] == "Semiconductor Devices" and rows[C]["sub_industry"] is None
    assert all(r["source"] == "sec_sic" for r in rows.values())


def test_sic_rows_rank_below_toss_and_take_over_when_toss_revokes(tmp_path):
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    toss = toss_rows(TAX, {"1": ("Bio", None)}, {("US", "AAA"): {"1"}},
                     {"Bio": "Biotechnology"}, [A], NOW)
    sync_toss(conn, *toss, NOW, TAX.version)
    sic = sic_rows(TAX, {A: "not_in_toss_sectors"}, {}, {A: "3841"}, load_sic_mapping(TAX), NOW)
    sync_toss(conn, sic, {}, NOW, TAX.version, source="sec_sic", enqueue=False)
    assert repo.classifications_at(conn, NOW, NOW)[("stock", "US", "AAA")]["source"] == "toss"
    later = NOW + timedelta(days=1)
    sync_toss(conn, {}, {A: "not_in_toss_sectors"}, later, TAX.version)
    sync_toss(conn, sic, {}, later, TAX.version, source="sec_sic", enqueue=False)
    current = repo.classifications_at(conn, later, later)[("stock", "US", "AAA")]
    assert current["source"] == "sec_sic" and current["industry"] == "Medical Devices"
    assert conn.execute("SELECT COUNT(*) FROM reclassification_queue").fetchone()[0] == 0
    sync_toss(conn, {}, {A: "no_sic_classification"}, later + timedelta(hours=1), TAX.version, source="sec_sic",
              enqueue=False)
    assert ("stock", "US", "AAA") not in repo.classifications_at(conn, later + timedelta(hours=1),
                                                                  later + timedelta(hours=1))


def test_partial_classification_counts_at_sector_level():
    leaf = Leaf("acct", "AAA", Classification("Equity", "Health Care", "Pharmaceuticals & Biotechnology"),
                Decimal(100), "exact", ("AAA",))
    agg = aggregate([leaf], Decimal(100), True)
    assert "Health Care" in agg["dimensions"]["sector"]
    assert "Health Care > Pharmaceuticals & Biotechnology > unspecified" in agg["dimensions"]["industry"]
    assert agg["coverage"]["unclassified_equity_abs"] == 0


def sec_transport(seen, companies=None, sic="2834"):
    def handler(request):
        seen.append(request.url.path)
        if request.url.path == "/files/company_tickers.json":
            if companies is None:
                return httpx.Response(503)
            return httpx.Response(200, content=json.dumps(companies).encode())
        cik = request.url.params["CIK"]
        return httpx.Response(200, content=company_feed(cik, sic))
    return httpx.MockTransport(handler)


def test_cik_lookup_handles_share_classes_and_backs_off():
    seen = []
    companies = {"0": {"cik_str": 1, "ticker": "BRK-B", "title": "x"}, "1": {"cik_str": True, "ticker": "BAD"}}
    client = SecClient(AGENT, transport=sec_transport(seen, companies))
    assert asyncio.run(client.cik_for("BRK.B")) == "0000000001"
    assert asyncio.run(client.cik_for("BAD")) is None
    assert asyncio.run(client.sic_for("0000000001")) == "2834"
    with pytest.raises(SecError):
        asyncio.run(client.sic_for("1"))
    failing = SecClient(AGENT, transport=sec_transport([], None))
    with pytest.raises(Exception):
        asyncio.run(failing.cik_for("AAA"))
    with pytest.raises(SecError):
        asyncio.run(failing.cik_for("AAA"))


def test_collector_sic_refresh_keeps_rows_on_transient_failure(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from portfolio_monitor.collector import Collector
    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    companies = {"0": {"cik_str": 1, "ticker": "AAA", "title": "x"}}
    stub = SimpleNamespace(conn=conn, taxonomy=TAX, clock=lambda: NOW,
                           sec=SecClient(AGENT, transport=sec_transport([], companies, "3841")))
    asyncio.run(Collector.refresh_sic(stub, {A: "not_in_toss_sectors"}, {}, NOW))
    assert repo.classifications_at(conn, NOW, NOW)[("stock", "US", "AAA")]["industry"] == "Medical Devices"
    later = NOW + timedelta(days=1)
    stub.clock = lambda: later
    stub.sec = SecClient(AGENT, transport=sec_transport([], None))
    asyncio.run(Collector.refresh_sic(stub, {A: "not_in_toss_sectors"}, {}, later))
    assert repo.classifications_at(conn, later, later)[("stock", "US", "AAA")]["industry"] == "Medical Devices"
    alerts = conn.execute("SELECT alert_key FROM alerts WHERE resolved_at IS NULL").fetchall()
    assert [r[0] for r in alerts] == ["classification:sec_sic"]


def test_collector_sic_rows_are_recorded_at_write_time(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from portfolio_monitor.collector import Collector
    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    companies = {"0": {"cik_str": 1, "ticker": "AAA", "title": "x"}}
    written = NOW + timedelta(minutes=2)
    stub = SimpleNamespace(conn=conn, taxonomy=TAX, clock=lambda: written,
                           sec=SecClient(AGENT, transport=sec_transport([], companies, "2836")))
    asyncio.run(Collector.refresh_sic(stub, {A: "not_in_toss_sectors"}, {}, NOW))
    assert ("stock", "US", "AAA") not in repo.classifications_at(conn, written, NOW + timedelta(minutes=1))
    assert repo.classifications_at(conn, written, written)[("stock", "US", "AAA")]["sub_industry"] == "Biotechnology"


def test_failed_sic_refresh_drops_rows_whose_toss_situation_changed(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from portfolio_monitor.collector import Collector
    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    companies = {"0": {"cik_str": 1, "ticker": "AAA", "title": "x"}}
    stub = SimpleNamespace(conn=conn, taxonomy=TAX, clock=lambda: NOW,
                           sec=SecClient(AGENT, transport=sec_transport([], companies, "2836")))
    asyncio.run(Collector.refresh_sic(stub, {A: "not_in_toss_sectors"}, {}, NOW))
    later = NOW + timedelta(days=1)
    stub.clock, stub.sec = (lambda: later), SecClient(AGENT, transport=sec_transport([], None))
    asyncio.run(Collector.refresh_sic(stub, {A: "conflicting_toss_sectors"},
                                      {A: {"Logic & Processors", "Memory"}}, later))
    assert ("stock", "US", "AAA") not in repo.classifications_at(conn, later, later)
