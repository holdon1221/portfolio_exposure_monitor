import asyncio
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest

from portfolio_monitor.classification.resolver import common_rows, sync_toss, toss_rows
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
                 company_feed("0000000001", "2834").replace(b"</cik>", b"</cik><cik>0000000003</cik>"),
                 company_feed("0000000001", "2834").replace(b"</assigned-sic>",
                                                            b"</assigned-sic><assigned-sic>2836</assigned-sic>"),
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
    assert set(rows) == {A, B}
    assert (rows[A]["sector"], rows[A]["industry_group"], rows[A]["industry"], rows[A]["sub_industry"]) == \
        ("Health Care", "Pharmaceuticals & Biotechnology", None, None)
    assert rows[B]["sub_industry"] == "Biotechnology" and rows[B]["evidence"]["toss_candidates"]
    assert all(r["source"] == "sec_sic" for r in rows.values())
    common = common_rows(TAX, problems, candidates, NOW)
    assert common[C]["industry"] == "Semiconductor Devices" and common[C]["sub_industry"] is None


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
    with pytest.raises(SecError):
        asyncio.run(client.cik_for("BAD"))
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
    stub = SimpleNamespace(conn=conn, taxonomy=TAX, clock=lambda: NOW, sync_share_classes=lambda *a: None,
                           sec=SecClient(AGENT, transport=sec_transport([], companies, "3841")))
    asyncio.run(Collector.refresh_sic(stub, ({}, {A: "not_in_toss_sectors"}, {})))
    assert repo.classifications_at(conn, NOW, NOW)[("stock", "US", "AAA")]["industry"] == "Medical Devices"
    later = NOW + timedelta(days=1)
    stub.clock = lambda: later
    stub.sec = SecClient(AGENT, transport=sec_transport([], None))
    asyncio.run(Collector.refresh_sic(stub, ({}, {A: "not_in_toss_sectors"}, {})))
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
    stub = SimpleNamespace(conn=conn, taxonomy=TAX, clock=lambda: written, sync_share_classes=lambda *a: None,
                           sec=SecClient(AGENT, transport=sec_transport([], companies, "2836")))
    asyncio.run(Collector.refresh_sic(stub, ({}, {A: "not_in_toss_sectors"}, {})))
    assert ("stock", "US", "AAA") not in repo.classifications_at(conn, written, NOW + timedelta(minutes=1))
    assert repo.classifications_at(conn, written, written)[("stock", "US", "AAA")]["sub_industry"] == "Biotechnology"


def test_failed_sic_refresh_drops_rows_whose_toss_situation_changed(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from portfolio_monitor.collector import Collector
    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    companies = {"0": {"cik_str": 1, "ticker": "AAA", "title": "x"}}
    stub = SimpleNamespace(conn=conn, taxonomy=TAX, clock=lambda: NOW, sync_share_classes=lambda *a: None,
                           sec=SecClient(AGENT, transport=sec_transport([], companies, "2836")))
    asyncio.run(Collector.refresh_sic(stub, ({}, {A: "not_in_toss_sectors"}, {})))
    later = NOW + timedelta(days=1)
    stub.clock, stub.sec = (lambda: later), SecClient(AGENT, transport=sec_transport([], None))
    asyncio.run(Collector.refresh_sic(stub, ({}, {A: "conflicting_toss_sectors"},
                                             {A: {"Logic & Processors", "Memory"}})))
    assert repo.classifications_at(conn, later, later)[("stock", "US", "AAA")]["source"] == "toss_common"


SECTORS3 = {"1": ("Bio", None), "2": ("Memory", None), "3": ("Logic", None), "4": ("Mystery", None)}
MAPPING3 = {"Bio": "Biotechnology", "Memory": "Memory", "Logic": "Logic & Processors"}


def collector_stub(conn, monkeypatch, members, sec_client, toss_ok=True, held=(), sectors_map=None, mapping=None):
    from types import MethodType, SimpleNamespace
    import portfolio_monitor.collector as collector
    from portfolio_monitor.adapters.common import ProviderError

    async def sectors(_):
        if not toss_ok:
            raise ProviderError("http_503")
        return sectors_map or SECTORS3, members

    async def listings(_):
        return {}, {}, {}

    async def fund_info(_, keys):
        return {k: ("Synthetic Fund", Decimal(1)) for k in keys}
    monkeypatch.setattr(collector, "toss_fund_info", fund_info)
    monkeypatch.setattr(collector, "toss_sectors", sectors)
    monkeypatch.setattr(collector, "toss_listings", listings)
    monkeypatch.setattr(collector, "component_keys", lambda *a: set())
    monkeypatch.setattr(collector, "load_toss_mapping", lambda taxonomy: mapping or MAPPING3)
    monkeypatch.setattr(repo, "latest_position_keys", lambda c, ids, now: set(held))
    stub = SimpleNamespace(conn=conn, taxonomy=TAX, clock=lambda: NOW, accounts=[], sec=sec_client,
                           toss_market=object(), adapters={}, industries={}, commons=None, dart_codes={},
                           etf_index=None, index_names={})
    for name, fn in vars(collector.Collector).items():
        if callable(fn) and not name.startswith("__"):
            setattr(stub, name, MethodType(fn, stub))
    return stub


def seed_toss_and_hidden_sic(conn, at):
    toss = toss_rows(TAX, SECTORS3, {("US", "AAA"): {"1"}}, MAPPING3, [A], at)
    sync_toss(conn, *toss, at, TAX.version)
    sic = sic_rows(TAX, {A: "not_in_toss_sectors"}, {}, {A: "2836"}, load_sic_mapping(TAX), at)
    sync_toss(conn, sic, {}, at, TAX.version, source="sec_sic", enqueue=False)


def test_regression_toss_and_sic_updates_are_atomic(tmp_path, monkeypatch):
    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    seed_toss_and_hidden_sic(conn, NOW - timedelta(days=1))
    seen = []

    def handler(request):
        seen.append(repo.classifications_at(conn, NOW, NOW).get(("stock", "US", "AAA"), {}).get("source"))
        return httpx.Response(503)
    stub = collector_stub(conn, monkeypatch, {("US", "AAA"): {"2", "3"}},
                          SecClient(AGENT, transport=httpx.MockTransport(handler)))
    asyncio.run(stub.refresh_sectors())
    assert seen and set(seen) == {"toss"}
    assert repo.classifications_at(conn, NOW, NOW)[("stock", "US", "AAA")]["source"] == "toss_common"


def test_regression_missing_user_agent_still_drops_stale_sic(tmp_path, monkeypatch):
    monkeypatch.delenv("PEM_SEC_USER_AGENT", raising=False)
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    seed_toss_and_hidden_sic(conn, NOW - timedelta(days=1))
    stub = collector_stub(conn, monkeypatch, {("US", "AAA"): {"2", "3"}}, None)
    asyncio.run(stub.refresh_sectors())
    assert repo.classifications_at(conn, NOW, NOW)[("stock", "US", "AAA")]["source"] == "toss_common"


def test_regression_same_path_with_new_evidence_is_rewritten(tmp_path):
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    mapping = load_sic_mapping(TAX)
    first = sic_rows(TAX, {A: "not_in_toss_sectors"}, {}, {A: "2836"}, mapping, NOW)
    sync_toss(conn, first, {}, NOW, TAX.version, source="sec_sic", enqueue=False)
    later = NOW + timedelta(days=1)
    second = sic_rows(TAX, {A: "conflicting_toss_sectors"}, {A: {"Biotechnology", "Medical Devices"}},
                      {A: "2836"}, mapping, later)
    sync_toss(conn, second, {}, later, TAX.version, source="sec_sic", enqueue=False)
    latest = repo.latest_by_source(conn, "sec_sic")[("stock", "US", "AAA")]
    assert json.loads(latest["evidence"])["toss_problem"] == "conflicting_toss_sectors"


def test_regression_unknown_path_does_not_mask_mapped_conflict(tmp_path, monkeypatch):
    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    toss = toss_rows(TAX, SECTORS3, {("US", "AAA"): {"1"}}, MAPPING3, [A], NOW - timedelta(days=1))
    sync_toss(conn, *toss, NOW - timedelta(days=1), TAX.version)
    companies = {"0": {"cik_str": 1, "ticker": "AAA", "title": "x"}}
    stub = collector_stub(conn, monkeypatch, {("US", "AAA"): {"2", "3", "4"}},
                          SecClient(AGENT, transport=sec_transport([], companies, "2836")))
    asyncio.run(stub.refresh_sectors())
    assert effective(conn)["source"] == "toss_common"
    assert effective(conn)["industry"] == "Semiconductor Devices"


def test_regression_malformed_cik_for_target_is_a_failure_not_absence(tmp_path, monkeypatch):
    companies = {"0": {"cik_str": None, "ticker": "AAA", "title": "x"}, "1": {"cik_str": 2, "ticker": "BBB"}}
    client = SecClient(AGENT, transport=sec_transport([], companies))
    with pytest.raises(SecError):
        asyncio.run(client.cik_for("AAA"))
    assert asyncio.run(client.cik_for("ZZZ")) is None


def test_regression_sic_refresh_runs_when_toss_sector_refresh_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    companies = {"0": {"cik_str": 1, "ticker": "AAA", "title": "x"}}
    stub = collector_stub(conn, monkeypatch, {}, SecClient(AGENT, transport=sec_transport([], companies, "2836")),
                          toss_ok=False, held=[A])
    asyncio.run(stub.refresh_sectors())
    assert repo.classifications_at(conn, NOW, NOW)[("stock", "US", "AAA")]["source"] == "sec_sic"
    stub.toss_market = None
    conn2 = connect(tmp_path / "u.db")
    migrate(conn2)
    stub.conn = conn2
    asyncio.run(stub.refresh_sectors())
    assert repo.classifications_at(conn2, NOW, NOW)[("stock", "US", "AAA")]["source"] == "sec_sic"


SECTORS4 = {**SECTORS3, "5": ("Deep", "4")}


def companies_transport(sic):
    return sec_transport([], {"0": {"cik_str": 1, "ticker": "AAA", "title": "x"}}, sic)


def failing_transport():
    return httpx.MockTransport(lambda request: httpx.Response(503))


def effective(conn):
    return repo.classifications_at(conn, NOW, NOW).get(("stock", "US", "AAA"))


def test_regression_sic_write_keeps_toss_conflict_for_a_later_toss_outage(tmp_path, monkeypatch):
    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    stub = collector_stub(conn, monkeypatch, {("US", "AAA"): {"1", "3"}},
                          SecClient(AGENT, transport=companies_transport("2836")), held=[A])
    asyncio.run(stub.refresh_sectors())
    assert effective(conn)["sub_industry"] == "Biotechnology"
    stub2 = collector_stub(conn, monkeypatch, {}, SecClient(AGENT, transport=companies_transport("3841")),
                           toss_ok=False, held=[A])
    asyncio.run(stub2.refresh_sectors())
    assert effective(conn) is None


def test_regression_deeper_unknown_path_keeps_shallower_mapped_candidates(tmp_path, monkeypatch):
    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    stub = collector_stub(conn, monkeypatch, {("US", "AAA"): {"2", "3", "5"}},
                          SecClient(AGENT, transport=companies_transport("2836")), held=[A], sectors_map=SECTORS4)
    asyncio.run(stub.refresh_sectors())
    assert effective(conn)["source"] == "toss_common"
    assert effective(conn)["industry"] == "Semiconductor Devices"


def test_regression_toss_recovery_during_sec_outage_keeps_valid_sic(tmp_path, monkeypatch):
    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    stub = collector_stub(conn, monkeypatch, {}, SecClient(AGENT, transport=companies_transport("2836")),
                          toss_ok=False, held=[A])
    asyncio.run(stub.refresh_sectors())
    assert effective(conn)["sub_industry"] == "Biotechnology"
    stub2 = collector_stub(conn, monkeypatch, {}, SecClient(AGENT, transport=failing_transport()), held=[A])
    asyncio.run(stub2.refresh_sectors())
    assert effective(conn)["sub_industry"] == "Biotechnology"


@pytest.mark.parametrize("members, sic, expected", [
    ({"1", "3"}, "2836", "Biotechnology"),
    ({"2", "3"}, "2836", ("Semiconductor Devices", None)),
    ({"2", "3", "5"}, "3674", ("Semiconductor Devices", None)),
    ({"4"}, "2836", "Biotechnology"),
    (set(), "3841", ("Medical Devices", None)),
])
def test_regression_classification_is_consistent_across_toss_outage_and_recovery(tmp_path, monkeypatch, members,
                                                                                   sic, expected):
    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "t.db")
    migrate(conn)

    def result():
        row = effective(conn)
        if row is None:
            return None
        return row["sub_industry"] if row["sub_industry"] else (row["industry"], None)
    tossed = {("US", "AAA"): members} if members else {}
    runs = [dict(members=tossed, sec=companies_transport(sic)),
            dict(members={}, sec=companies_transport(sic), toss_ok=False),
            dict(members=tossed, sec=failing_transport()),
            dict(members={}, sec=failing_transport(), toss_ok=False),
            dict(members=tossed, sec=companies_transport(sic))]
    for run in runs:
        stub = collector_stub(conn, monkeypatch, run["members"], SecClient(AGENT, transport=run["sec"]),
                              toss_ok=run.get("toss_ok", True), held=[A], sectors_map=SECTORS4)
        asyncio.run(stub.refresh_sectors())
        assert result() == expected, run


def test_regression_sic_evidence_survives_revocation_during_sec_outage(tmp_path, monkeypatch):
    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    runs = [({}, companies_transport("2836"), "Biotechnology"),
            ({("US", "AAA"): {"2", "3"}}, failing_transport(), None),
            ({}, failing_transport(), "Biotechnology")]
    for members, transport, expected in runs:
        stub = collector_stub(conn, monkeypatch, members, SecClient(AGENT, transport=transport), held=[A])
        asyncio.run(stub.refresh_sectors())
        row = effective(conn)
        assert (row["sub_industry"] if row else None) == expected


def test_regression_malformed_cik_is_isolated_per_stock(tmp_path, monkeypatch):
    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    good = {"0": {"cik_str": 1, "ticker": "AAA", "title": "x"}, "1": {"cik_str": 2, "ticker": "BBB", "title": "y"}}
    stub = collector_stub(conn, monkeypatch, {}, SecClient(AGENT, transport=sec_transport([], good, "2836")),
                          held=[A, B])
    asyncio.run(stub.refresh_sectors())
    bad = {"0": {"cik_str": None, "ticker": "AAA", "title": "x"}, "1": {"cik_str": 2, "ticker": "BBB", "title": "y"}}
    stub = collector_stub(conn, monkeypatch, {}, SecClient(AGENT, transport=sec_transport([], bad, "3841")),
                          held=[A, B])
    asyncio.run(stub.refresh_sectors())
    current = repo.classifications_at(conn, NOW, NOW)
    assert current[("stock", "US", "AAA")]["sub_industry"] == "Biotechnology"
    assert current[("stock", "US", "BBB")]["industry"] == "Medical Devices"


SECTORS5 = {**SECTORS4, "6": ("Pharma", None), "7": ("Sub", "1"), "9": ("Mid", "2"), "8": ("Leaf", "9")}
MAPPING5 = {**MAPPING3, "Pharma": "Branded Pharmaceuticals"}


def run_rule(tmp_path, monkeypatch, members, sic):
    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    tmp_path.mkdir(exist_ok=True)
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    transport = companies_transport(sic) if sic else failing_transport()
    stub = collector_stub(conn, monkeypatch, {("US", "AAA"): members}, SecClient(AGENT, transport=transport),
                          held=[A], sectors_map=SECTORS5, mapping=MAPPING5)
    asyncio.run(stub.refresh_sectors())
    return conn, effective(conn)


def test_regression_rule_walks_up_unmapped_path_and_dedupes_lineage(tmp_path, monkeypatch):
    conn, row = run_rule(tmp_path, monkeypatch, {"1", "7"}, None)
    assert (row["source"], row["sub_industry"]) == ("toss", "Biotechnology")
    conn, row = run_rule(tmp_path / "b", monkeypatch, {"8"}, None)
    assert (row["source"], row["sub_industry"]) == ("toss", "Memory")
    conn, row = run_rule(tmp_path / "c", monkeypatch, {"2", "4"}, "2836")
    assert (row["source"], row["sub_industry"]) == ("toss", "Memory")


def test_regression_rule_keeps_independent_conflict_and_uses_common_level(tmp_path, monkeypatch):
    conn, row = run_rule(tmp_path, monkeypatch, {"2", "3"}, None)
    assert row["source"] == "toss_common" and row["industry"] == "Semiconductor Devices"
    assert row["sub_industry"] is None
    assert set(json.loads(row["evidence"])["toss_candidates"]) == {"Memory", "Logic & Processors"}
    conn, row = run_rule(tmp_path / "b", monkeypatch, {"1", "3"}, None)
    assert row is None


def test_regression_rule_sic_resolves_conflict_only_when_it_singles_out_a_candidate(tmp_path, monkeypatch):
    conn, row = run_rule(tmp_path, monkeypatch, {"1", "6"}, "2836")
    assert (row["source"], row["sub_industry"]) == ("sec_sic", "Biotechnology")
    conn, row = run_rule(tmp_path / "b", monkeypatch, {"1", "6"}, "2834")
    assert row["source"] == "toss_common"
    assert row["industry_group"] == "Pharmaceuticals & Biotechnology" and row["industry"] is None
    conn, row = run_rule(tmp_path / "c", monkeypatch, {"1", "6"}, "3841")
    assert row["source"] == "toss_common" and row["industry_group"] == "Pharmaceuticals & Biotechnology"


def test_regression_missing_cik_field_is_isolated_per_stock(tmp_path, monkeypatch):
    companies = {"0": {"ticker": "AAA", "title": "x"}, "1": {"cik_str": 2, "ticker": "BBB"}}
    client = SecClient(AGENT, transport=sec_transport([], companies))
    with pytest.raises(SecError):
        asyncio.run(client.cik_for("AAA"))
    assert asyncio.run(client.cik_for("BBB")) == "0000000002"


def test_common_classification_remains_in_sic_scope_and_is_revoked_when_toss_recovers(tmp_path, monkeypatch):
    conn, row = run_rule(tmp_path, monkeypatch, {"1", "6"}, "2834")
    assert row["source"] == "toss_common"
    outage = collector_stub(conn, monkeypatch, {}, SecClient(AGENT, transport=companies_transport("2836")),
                            toss_ok=False, held=[A], sectors_map=SECTORS5, mapping=MAPPING5)
    asyncio.run(outage.refresh_sectors())
    assert (effective(conn)["source"], effective(conn)["sub_industry"]) == ("sec_sic", "Biotechnology")
    recovered = collector_stub(conn, monkeypatch, {("US", "AAA"): {"6"}},
                               SecClient(AGENT, transport=failing_transport()), held=[A],
                               sectors_map=SECTORS5, mapping=MAPPING5)
    asyncio.run(recovered.refresh_sectors())
    assert (effective(conn)["source"], effective(conn)["sub_industry"]) == ("toss", "Branded Pharmaceuticals")
    common = repo.latest_by_source(conn, "toss_common")[("stock", "US", "AAA")]
    assert common["asset_class"] == repo.REVOKED


def test_ambiguous_share_class_identity_does_not_replace_existing_evidence_or_block_others(tmp_path, monkeypatch):
    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    good = {"0": {"cik_str": 1, "ticker": "AAA-B"}, "1": {"cik_str": 2, "ticker": "BBB"}}
    share = K("stock", "US", "AAA.B")
    stub = collector_stub(conn, monkeypatch, {}, SecClient(AGENT, transport=sec_transport([], good, "2836")),
                          held=[share, B])
    asyncio.run(stub.refresh_sectors())
    ambiguous = {**good, "2": {"cik_str": 3, "ticker": "AAA.B"}, "3": None}
    stub.sec = SecClient(AGENT, transport=sec_transport([], ambiguous, "3841"))
    asyncio.run(stub.refresh_sectors())
    current = repo.classifications_at(conn, NOW, NOW)
    assert current[("stock", "US", "AAA.B")]["sub_industry"] == "Biotechnology"
    assert current[("stock", "US", "BBB")]["industry"] == "Medical Devices"


def test_missing_sic_evidence_preserves_the_last_code_until_a_new_code_is_observed(tmp_path, monkeypatch):
    conn, row = run_rule(tmp_path, monkeypatch, set(), "2836")
    assert row["sub_industry"] == "Biotechnology"
    for transport in (companies_transport(None), sec_transport([], {"0": {"ticker": "BBB", "cik_str": 2}})):
        stub = collector_stub(conn, monkeypatch, {}, SecClient(AGENT, transport=transport), held=[A])
        asyncio.run(stub.refresh_sectors())
        assert effective(conn)["sub_industry"] == "Biotechnology"
    stub.sec = SecClient(AGENT, transport=companies_transport("9999"))
    asyncio.run(stub.refresh_sectors())
    assert effective(conn) is None
    row = repo.latest_by_source(conn, "sec_sic")[("stock", "US", "AAA")]
    assert json.loads(row["evidence"])["sic"] == "9999"


def test_ambiguous_company_feed_keeps_prior_sic_and_other_companies_refresh(tmp_path, monkeypatch):
    conn, row = run_rule(tmp_path, monkeypatch, set(), "2836")
    assert row["sub_industry"] == "Biotechnology"

    def handler(request):
        if request.url.path == "/files/company_tickers.json":
            return httpx.Response(200, json={"0": {"cik_str": 1, "ticker": "AAA"}, "1": {"cik_str": 2, "ticker": "BBB"}})
        cik = request.url.params["CIK"]
        response = company_feed(cik, "3841")
        if cik == "0000000001":
            response = response.replace(b"</cik>", b"</cik><cik>0000000003</cik>")
        return httpx.Response(200, content=response)

    stub = collector_stub(conn, monkeypatch, {}, SecClient(AGENT, transport=httpx.MockTransport(handler)), held=[A, B])
    asyncio.run(stub.refresh_sectors())
    current = repo.classifications_at(conn, NOW, NOW)
    assert current[("stock", "US", "AAA")]["sub_industry"] == "Biotechnology"
    assert current[("stock", "US", "BBB")]["industry"] == "Medical Devices"


def test_shared_listings_keep_funds_out_of_stock_classification_and_sic_fills_stock_gap(tmp_path, monkeypatch):
    import portfolio_monitor.collector as collector
    from portfolio_monitor.classification.resolver import classifier_at
    from portfolio_monitor.exposure.lookthrough import UNKNOWN, expand

    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "shared.db")
    migrate(conn)
    lookups = []
    transport = sec_transport(lookups, {"1": {"ticker": "BBB", "cik_str": 1}}, "1311")
    members = {("US", "AAA"): {"1"}, ("US", "BBB"): {"4"}, ("US", "CCC"): {"1"}}
    stub = collector_stub(conn, monkeypatch, members, SecClient(AGENT, transport=transport), held=[A, B, C])

    async def listings(_):
        return {}, {A: False, B: False, C: True}, {}

    monkeypatch.setattr(collector, "toss_listings", listings)
    asyncio.run(stub.refresh_sectors())
    rows = repo.classifications_at(conn, NOW, NOW)
    assert rows[("stock", "US", "AAA")]["source"] == "toss"
    oil = rows[("stock", "US", "BBB")]
    assert (oil["source"], oil["industry"], oil["sub_industry"]) == ("sec_sic", "Oil, Gas & Fuels", None)
    assert rows[("stock", "US", "CCC")]["source"] == "toss_listing"
    assert ("stock", "US", "CCC") not in repo.latest_by_source(conn, "toss")
    assert len(lookups) == 2
    classify = classifier_at(conn, NOW, NOW)
    leaf = expand("broker", C, Decimal(100), "exact", classify, lambda k: None).leaves[0]
    assert (leaf.classification.asset_class, leaf.reason, leaf.exposure) == (UNKNOWN, "holdings_missing", 100)

    later = NOW + timedelta(days=1)
    stub.clock = lambda: later

    async def corrected_listings(_):
        return {}, {C: False}, {}

    monkeypatch.setattr(collector, "toss_listings", corrected_listings)
    asyncio.run(stub.refresh_sectors())
    assert repo.classifications_at(conn, later, later)[("stock", "US", "CCC")]["source"] == "toss"
    assert repo.classifications_at(conn, NOW, NOW)[("stock", "US", "CCC")]["fund"]
    conn.close()


def test_listing_evidence_for_unheld_security_survives_outage_after_reacquisition(tmp_path, monkeypatch):
    import portfolio_monitor.collector as collector

    monkeypatch.setenv("PEM_SEC_USER_AGENT", AGENT)
    conn = connect(tmp_path / "sectors.db")
    migrate(conn)
    members = {("US", "AAA"): {"1"}}
    sec = SecClient(AGENT, transport=failing_transport())
    stub = collector_stub(conn, monkeypatch, members, sec, held=[A])
    asyncio.run(stub.refresh_sectors())
    assert effective(conn)["source"] == "toss"

    async def listings(_):
        return {}, {A: True}, {}

    stub.held = lambda _: []
    stub.clock = lambda: NOW + timedelta(days=1)
    monkeypatch.setattr(collector, "toss_listings", listings)
    asyncio.run(stub.refresh_sectors())

    outage = collector_stub(conn, monkeypatch, members, sec, toss_ok=False, held=[A])
    outage.clock = lambda: NOW + timedelta(days=2)
    asyncio.run(outage.refresh_sectors())
    row = repo.classifications_at(conn, outage.clock(), outage.clock())[("stock", "US", "AAA")]
    assert row["source"] == "toss_listing" and row["fund"]
    assert effective(conn)["source"] == "toss"
    conn.close()
