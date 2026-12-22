import asyncio
import json
from datetime import datetime, timezone

import httpx

from portfolio_monitor.adapters.toss import TossAdapter
from portfolio_monitor.classification.resolver import toss_rows, sync_toss
from portfolio_monitor.classification.taxonomy import load_taxonomy
from portfolio_monitor.market.feeds import sector_path, toss_sectors
from portfolio_monitor.models import InstrumentKey as K, iso
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate

NOW = datetime(2026, 12, 19, tzinfo=timezone.utc)
SECTORS = [{"sectorId": "1", "name": "Tech", "depth": 0, "parentSectorId": None},
           {"sectorId": "2", "name": "Chips", "depth": 1, "parentSectorId": "1"},
           {"sectorId": "3", "name": "Memory", "depth": 2, "parentSectorId": "2"},
           {"sectorId": "4", "name": "Banks", "depth": 0, "parentSectorId": None}]
STOCKS = {("1", "KR"): ["005930", "000660", "012345"], ("1", "US"): ["MU"], ("2", "KR"): ["005930", "000660"],
          ("2", "US"): ["MU"], ("3", "KR"): ["005930", "000660"], ("3", "US"): ["MU"], ("4", "KR"): ["105560", "000660"], ("4", "US"): []}


def transport(calls):
    def handler(request):
        calls.append((request.method, request.url.path, request.url.params.get("marketCountry")))
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "t", "token_type": "Bearer", "expires_in": 86400})
        if request.url.path == "/api/v1/sectors":
            return httpx.Response(200, json={"result": {"sectors": SECTORS}})
        sid = request.url.path.split("/")[4]
        symbols = STOCKS[(sid, request.url.params["marketCountry"])]
        return httpx.Response(200, json={"result": {"stocks": [{"symbol": s, "name": s} for s in symbols]}})
    return httpx.MockTransport(handler)


def adapter(calls):
    return TossAdapter("acct", {"client_id": "synthetic-id", "client_secret": "synthetic-secret"},
                       transport=transport(calls))


def test_sector_fetch_includes_stocks_listed_only_under_a_parent():
    calls = []
    sectors, members = asyncio.run(toss_sectors(adapter(calls)))
    stock_paths = sorted({p for m, p, _ in calls if p.endswith("/stocks")})
    assert stock_paths == [f"/api/v1/sectors/{n}/stocks" for n in (1, 2, 3, 4)]
    assert all(m in ("GET", "POST") for m, _, _ in calls)
    assert members[("KR", "000660")] == {"1", "2", "3", "4"} and members[("KR", "012345")] == {"1"}
    assert sector_path(sectors, "3") == "Tech/Chips/Memory"


def test_mapping_conflicts_and_unknowns(tmp_path):
    taxonomy = load_taxonomy()
    sectors = {s["sectorId"]: (s["name"], s["parentSectorId"]) for s in SECTORS}
    members = {("KR", "005930"): {"3"}, ("KR", "000660"): {"3", "4"}, ("KR", "105560"): {"4"}, ("US", "MU"): {"3"},
               ("US", "XOM"): {"9"}}
    mapping = {"Tech/Chips/Memory": "Memory", "Banks": "Commercial Banks"}
    held = [K("stock", "XKRX", "005930"), K("stock", "XKRX", "000660"), K("stock", "XKRX", "105560"),
            K("stock", "US", "MU"), K("stock", "US", "NOPE"), K("asset", "CRYPTO", "BTC")]
    rows, problems = toss_rows(taxonomy, sectors, members, mapping, held, NOW)
    assert {k.symbol: r["sub_industry"] for k, r in rows.items()} == {"005930": "Memory", "105560": "Commercial Banks",
                                                                       "MU": "Memory"}
    assert problems == {K("stock", "US", "NOPE"): "not_in_toss_sectors",
                        K("stock", "XKRX", "000660"): "conflicting_toss_sectors"}
    rows2, problems2 = toss_rows(taxonomy, sectors, members, {"Tech/Chips/Memory": None}, held[:1], NOW)
    assert rows2 == {} and problems2 == {K("stock", "XKRX", "005930"): "toss_sector_outside_taxonomy"}
    rows3, problems3 = toss_rows(taxonomy, sectors, members, {}, held[:1], NOW)
    assert problems3 == {K("stock", "XKRX", "005930"): "unmapped_toss_sector"}
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    assert sync_toss(conn, rows, problems, NOW, taxonomy.version) == 3
    assert sync_toss(conn, rows, problems, NOW, taxonomy.version) == 0
    queued = {r[0] for r in conn.execute("SELECT reason FROM reclassification_queue")}
    assert queued == {"not_in_toss_sectors", "conflicting_toss_sectors"}
    current = repo.latest_by_source(conn, "toss")
    assert json.loads(current[("stock", "XKRX", "005930")]["evidence"]) == {"toss_sectors": ["Tech/Chips/Memory"]}


def test_revocation_and_queue_reconciliation(tmp_path):
    taxonomy = load_taxonomy()
    conn = connect(tmp_path / "t.db")
    migrate(conn)
    key = K("stock", "XKRX", "005930")
    sectors = {s["sectorId"]: (s["name"], s["parentSectorId"]) for s in SECTORS}
    members = {("KR", "005930"): {"3"}}
    rows, problems = toss_rows(taxonomy, sectors, members, {"Tech/Chips/Memory": "Memory"}, [key], NOW)
    sync_toss(conn, rows, problems, NOW, taxonomy.version)
    rows, problems = toss_rows(taxonomy, sectors, members, {}, [key], NOW)
    sync_toss(conn, rows, problems, NOW, taxonomy.version)
    assert repo.latest_by_source(conn, "toss")[("stock", "XKRX", "005930")]["asset_class"] == repo.REVOKED
    assert conn.execute("SELECT reason FROM reclassification_queue").fetchone()[0] == "unmapped_toss_sector"
    rows, problems = toss_rows(taxonomy, sectors, members, {"Tech/Chips/Memory": None}, [key], NOW)
    sync_toss(conn, rows, problems, NOW, taxonomy.version)
    assert conn.execute("SELECT reason FROM reclassification_queue").fetchone()[0] == "toss_sector_outside_taxonomy"
    rows, problems = toss_rows(taxonomy, sectors, members, {"Tech/Chips/Memory": "Memory"}, [key], NOW)
    sync_toss(conn, rows, problems, NOW, taxonomy.version)
    assert conn.execute("SELECT COUNT(*) FROM reclassification_queue").fetchone()[0] == 0
    assert repo.latest_by_source(conn, "toss")[("stock", "XKRX", "005930")]["sub_industry"] == "Memory"


def test_malformed_sector_data_is_rejected():
    import pytest

    from portfolio_monitor.adapters.common import ParseError
    for bad in ([None], [{"sectorId": "1", "name": "A", "parentSectorId": "9"}],
                [{"sectorId": "1", "name": "A", "parentSectorId": "2"},
                 {"sectorId": "2", "name": "B", "parentSectorId": "1"}]):
        def handler(request, bad=bad):
            if request.url.path == "/oauth2/token":
                return httpx.Response(200, json={"access_token": "t", "token_type": "Bearer", "expires_in": 86400})
            return httpx.Response(200, json={"result": {"sectors": bad}})
        a = TossAdapter("acct", {"client_id": "i", "client_secret": "s"}, transport=httpx.MockTransport(handler))
        with pytest.raises(ParseError):
            asyncio.run(toss_sectors(a))


def test_mapping_file_rejects_duplicates(tmp_path):
    import pytest

    from portfolio_monitor.classification.resolver import load_toss_mapping
    from portfolio_monitor.classification.taxonomy import TaxonomyError
    f = tmp_path / "m.toml"
    f.write_text('[[sector]]\npath = "A"\nsub_industry = "Memory"\n[[sector]]\npath = "A"\n')
    with pytest.raises(TaxonomyError):
        load_toss_mapping(load_taxonomy(), f)


def test_market_symbols_empty_catalog_and_mapping_shape(tmp_path):
    import pytest

    from portfolio_monitor.adapters.common import ParseError
    from portfolio_monitor.classification.resolver import load_toss_mapping
    from portfolio_monitor.classification.taxonomy import TaxonomyError

    def run(sectors, stocks):
        def handler(request):
            if request.url.path == "/oauth2/token":
                return httpx.Response(200, json={"access_token": "t", "token_type": "Bearer", "expires_in": 86400})
            if request.url.path == "/api/v1/sectors":
                return httpx.Response(200, json={"result": {"sectors": sectors}})
            return httpx.Response(200, json={"result": {"stocks": stocks.get(request.url.params["marketCountry"], [])}})
        a = TossAdapter("acct", {"client_id": "i", "client_secret": "s"}, transport=httpx.MockTransport(handler))
        return asyncio.run(toss_sectors(a))

    one = [{"sectorId": "1", "name": "A", "depth": 0, "parentSectorId": None}]
    for symbol in ("ABC", "ABCDEF"):
        with pytest.raises(ParseError):
            run(one, {"KR": [{"symbol": symbol}]})
    assert run(one, {"KR": [{"symbol": "0101N0"}], "US": [{"symbol": "MU"}]})[1] == {("KR", "0101N0"): {"1"},
                                                                                ("US", "MU"): {"1"}}
    with pytest.raises(ParseError):
        run(one, {"KR": [{"symbol": "005930"}]})
    for bad in ([{"sectorId": "1", "name": "A"}], [{"sectorId": "1", "name": "  ", "parentSectorId": None}]):
        with pytest.raises(ParseError):
            run(bad, {"KR": [{"symbol": "005930"}], "US": [{"symbol": "MU"}]})
    with pytest.raises(ParseError):
        run([], {})
    with pytest.raises(ParseError):
        run(one, {})
    for text in ("sector = {}\n", "sector = [1]\n"):
        f = tmp_path / "m.toml"
        f.write_text(text)
        with pytest.raises(TaxonomyError):
            load_toss_mapping(load_taxonomy(), f)


def test_shipped_mapping_targets_exist_in_taxonomy():
    from portfolio_monitor.classification.resolver import load_toss_mapping
    mapping = load_toss_mapping(load_taxonomy())
    assert len(mapping) >= 20
    taxonomy = load_taxonomy()
    assert taxonomy.path(mapping["반도체/종합반도체"]) == ("Information Technology", "Semiconductors & Equipment",
                                                        "Semiconductor Devices", None)
    assert mapping["지주사"] is None and mapping["IT/인공지능"] is None and mapping["기계/로봇"] is None


def test_listings_build_isin_map_and_constituents_resolve(tmp_path):
    from portfolio_monitor.etf.versions import Composer, component_keys
    from portfolio_monitor.exposure.valuation import Market
    from portfolio_monitor.market.feeds import toss_listings
    from datetime import date
    from decimal import Decimal as D
    from portfolio_monitor.etf.versions import Holding, Parsed, store_version
    rows = {"NYSE": [{"symbol": "ABC", "isinCode": "US0000000AB1", "securityType": "FOREIGN_STOCK"}],
            "NASDAQ": [{"symbol": "MU", "isinCode": "US5951121038", "securityType": "FOREIGN_STOCK"}],
            "AMEX": [{"symbol": "ZZZ", "isinCode": None, "securityType": "FOREIGN_ETF"},
                     {"symbol": "ABC", "isinCode": None, "securityType": "FOREIGN_ETF"}],
            "KOSPI": [{"symbol": "005930", "isinCode": "KR7005930003", "securityType": "STOCK"},
                      {"symbol": "012345", "isinCode": None, "securityType": "ETF"}],
            "KOSDAQ": [{"symbol": "091990", "isinCode": "KR7091990002"}]}

    def handler(request):
        if request.url.path == "/oauth2/token":
            return httpx.Response(200, json={"access_token": "t", "token_type": "Bearer", "expires_in": 86400})
        return httpx.Response(200, json={"result": rows[request.url.params["market"]]})

    a = TossAdapter("acct", {"client_id": "i", "client_secret": "s"}, transport=httpx.MockTransport(handler))
    listing, funds, _ = asyncio.run(toss_listings(a))
    assert listing["US5951121038"] == ("US", "MU") and listing["KR7005930003"] == ("XKRX", "005930")
    assert funds == {K("stock", "US", "ABC"): None, K("stock", "US", "MU"): False, K("stock", "US", "ZZZ"): True,
                     K("stock", "XKRX", "005930"): False, K("stock", "XKRX", "012345"): True}
    conn = connect(tmp_path / "i.db")
    migrate(conn)
    repo.save_isin_map(conn, listing, NOW)
    fund = K("stock", "US", "FUND")
    parsed = Parsed(date(2026, 12, 1), "issuer_full", [Holding("US5951121038", "security", None, weight=D("0.7")),
                                                       Holding("XX0000000001", "security", None, weight=D("0.3"))],
                    effective_at=NOW)
    store_version(conn, fund, parsed, None, NOW, [], NOW)
    assert component_keys(conn, {fund}, NOW, NOW) == {K("stock", "US", "MU")}
    comp = Composer(conn, Market({}, {"KRW": D(1)}), NOW, NOW)(fund)
    assert sorted(c.key.symbol for c in comp.components) == ["MU", "XX0000000001"]


def test_independent_toss_paths_conflict_and_lineages_walk_up():
    taxonomy = load_taxonomy()
    sectors = {"1": ("IT", None), "2": ("AI", "1"), "3": ("Chips", None), "4": ("Fabless", "3"), "5": ("Design", "4"),
               "6": ("Memory", "3"), "7": ("DRAM", "6")}
    mapping = {"IT/AI": "Enterprise Applications", "Chips/Fabless/Design": "Logic & Processors",
               "Chips/Memory/DRAM": "Memory"}
    key = K("stock", "US", "NVDA")
    rows, problems = toss_rows(taxonomy, sectors, {("US", "NVDA"): {"2", "5"}}, mapping, [key], NOW)
    assert rows == {} and problems == {key: "conflicting_toss_sectors"}
    rows, problems = toss_rows(taxonomy, sectors, {("US", "NVDA"): {"4", "5"}},
                               {"Chips/Fabless": "Logic & Processors"}, [key], NOW)
    assert rows[key]["sub_industry"] == "Logic & Processors" and problems == {}
    rows, problems = toss_rows(taxonomy, sectors, {("US", "NVDA"): {"5", "7"}}, mapping, [key], NOW)
    assert rows == {} and problems == {key: "conflicting_toss_sectors"}
    rows, problems = toss_rows(taxonomy, sectors, {("US", "NVDA"): {"2", "5"}}, {"IT/AI": "Enterprise Applications"},
                               [key], NOW)
    assert rows[key]["sub_industry"] == "Enterprise Applications" and problems == {}


def test_isin_map_is_point_in_time_and_ambiguity_deactivates(tmp_path):
    from datetime import timedelta
    conn = connect(tmp_path / "m.db")
    migrate(conn)
    later = NOW + timedelta(days=1)
    assert repo.save_isin_map(conn, {"US5951121038": ("US", "MU")}, NOW) == 1
    assert repo.save_isin_map(conn, {"US5951121038": ("US", "MU")}, NOW + timedelta(hours=1)) == 0
    repo.save_isin_map(conn, {"US5951121038": None}, later)
    assert repo.isin_keys(conn, NOW - timedelta(seconds=1)) == {}
    assert repo.isin_keys(conn, NOW) == {"US5951121038": K("stock", "US", "MU")}
    assert repo.isin_keys(conn, later) == {}


def test_cash_rows_never_resolve_through_isin_map(tmp_path):
    from datetime import date
    from decimal import Decimal as D

    from portfolio_monitor.etf.versions import Composer, Holding, Parsed, store_version
    from portfolio_monitor.exposure.valuation import Market
    conn = connect(tmp_path / "c.db")
    migrate(conn)
    repo.save_isin_map(conn, {"US5951121038": ("US", "MU")}, NOW)
    fund = K("stock", "US", "FUND")
    parsed = Parsed(date(2026, 12, 1), "issuer_full", [Holding("US5951121038", "cash", None, weight=D(1))],
                    effective_at=NOW)
    store_version(conn, fund, parsed, None, NOW, [], NOW)
    comp = Composer(conn, Market({}, {"KRW": D(1)}), NOW, NOW)(fund)
    assert [c.key.kind for c in comp.components] == ["unresolved"]


def test_inactive_isin_rows_enter_provenance_and_knowledge(tmp_path):
    from datetime import date, timedelta
    from decimal import Decimal as D

    from portfolio_monitor.etf.versions import Composer, Holding, Parsed, store_version
    from portfolio_monitor.exposure.valuation import Market
    conn = connect(tmp_path / "p.db")
    migrate(conn)
    fund = K("stock", "US", "FUND")
    store_version(conn, fund, Parsed(date(2026, 12, 1), "issuer_full",
                                     [Holding("US5951121038", "security", None, weight=D(1))], effective_at=NOW),
                  None, NOW, [], NOW)
    repo.save_isin_map(conn, {"US5951121038": ("US", "MU")}, NOW)
    later = NOW + timedelta(minutes=5)
    repo.save_isin_map(conn, {"US5951121038": None}, later)
    comp = Composer(conn, Market({}, {"KRW": D(1)}), later, later)
    assert comp(fund).components[0].key.kind == "unresolved"
    assert comp.recorded == later and comp.isins_used == {f"US5951121038@{iso(later)}"}
