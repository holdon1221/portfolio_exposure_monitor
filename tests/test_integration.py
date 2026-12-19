import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

from fastapi.testclient import TestClient

from portfolio_monitor.api import create_app
from portfolio_monitor.auth import hash_password
from portfolio_monitor.collector import Collector
from portfolio_monitor.config import AccountConfig, Settings
from portfolio_monitor.etf.versions import Holding, Parsed, store_version
from portfolio_monitor.market.book import QuoteBook
from portfolio_monitor.market.feeds import Batch, Entry
from portfolio_monitor.models import AccountFetch, CashQuality, FetchStatus, InstrumentKey as K, NavQuality, Position
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate

M = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
KIWOOM = AccountConfig(id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", provider="kiwoom", type="general", label="K",
                       secret="k")
OKX = AccountConfig(id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", provider="okx", type="main", label="O", secret="o")
SEMI, SW, NET, HC = (K("basket", "TEST", s) for s in ("SEMI", "SW", "NET", "HC"))
QQQ, SMH, USD_ETF, RXL = (K("stock", "US", s) for s in ("QQQ", "SMH", "USD", "RXL"))
CLASSES = {SEMI: ("Information Technology", "Semiconductors"), SW: ("Information Technology", "Application Software"),
           NET: ("Communication Services", "Interactive Media"), HC: ("Health Care", "Pharmaceuticals")}
PASSWORD = "integration pass"


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


class FakeAdapter:
    def __init__(self, fetch):
        self.fetch_value = fetch

    async def fetch(self, requested_at):
        return self.fetch_value

    async def aclose(self):
        return None


def eth_swap():
    spec = {"ctVal": "0.1", "ctMult": "1", "ctValCcy": "ETH", "ctType": "linear", "settleCcy": "USDT",
            "instFamily": "ETH-USDT"}
    return Position("pos:eth", K("swap", "OKX", "ETH-USDT-SWAP"), D(-5), "USDT", D(4000),
                    extra={"instType": "SWAP", "spec": spec, "notionalUsd": "2142.86"})


def seed(conn):
    before = M - timedelta(days=3)
    for key, (sector, sub) in CLASSES.items():
        row = {"taxonomy_version": "pem-2026.1", "asset_class": "Equity", "sector": sector, "industry_group": sector,
               "industry": sub, "sub_industry": sub, "source": "override", "confidence": D(1), "valid_from": before,
               "entity": key.symbol}
        repo.insert_classification(conn, repo.instrument_id(conn, key, before), row, before)
    eth = {"taxonomy_version": "pem-2026.1", "asset_class": "Crypto", "source": "override", "confidence": D(1),
           "valid_from": before, "entity": "ETH"}
    repo.insert_classification(conn, repo.instrument_id(conn, K("asset", "CRYPTO", "ETH"), before), eth, before)
    effective = M - timedelta(days=1)

    def put(etf, kind, parts, **kw):
        holdings = [Holding(k.symbol, "security", k, weight=D(w), price=D(1), currency="USD") for k, w in parts]
        parsed = Parsed(date(2026, 11, 29), kind, holdings, fund_close=D(1000), currency="USD",
                        effective_at=effective, **kw)
        assert store_version(conn, etf, parsed, None, before, [], before)[1] == "new"

    put(QQQ, "partial", [(SEMI, "0.25"), (SW, "0.30"), (NET, "0.20")])
    put(SMH, "issuer_full", [(SEMI, "1")])
    put(USD_ETF, "index_proxy", [(SEMI, "1")], multiple=D(2))
    put(RXL, "index_proxy", [(HC, "1")], multiple=D(2))


def book_for(conn, at):
    book = QuoteBook()
    prices = {f"stock:US:{s}": Entry(D(1000), "USD", at) for s in ("QQQ", "SMH", "USD", "RXL")}
    book.record(conn, Batch("price", "toss", at, prices), at)
    book.record(conn, Batch("fx", "toss", at, {"USD": Entry(D(1000), "KRW", at)}), at)
    book.record(conn, Batch("fx", "upbit", at, {"USDT": Entry(D(1500), "KRW", at)}), at)
    return book


def fetches(clock):
    kiwoom = AccountFetch(account_id=KIWOOM.id, status=FetchStatus.OK, requested_at=clock(), received_at=clock(),
                          cash={"KRW": D(35_000_000)}, cash_quality=CashQuality.EXACT, nav_quality=NavQuality.EXACT,
                          positions=[Position("QQQ", QQQ, D(10)), Position("SMH", SMH, D(5)),
                                     Position("USD", USD_ETF, D(5)), Position("RXL", RXL, D(5))])
    okx = AccountFetch(account_id=OKX.id, status=FetchStatus.OK, requested_at=clock(), received_at=clock(),
                       cash={"USDT": D(0)}, cash_quality=CashQuality.EXACT, nav_quality=NavQuality.EXACT,
                       positions=[eth_swap()])
    return kiwoom, okx


def by_label(buckets):
    return {b["label"]: b for b in buckets}


def test_prd_example_through_collector_snapshot_and_api(tmp_path):
    db = tmp_path / "monitor.db"
    conn = connect(db)
    migrate(conn)
    for account in (KIWOOM, OKX):
        repo.register_account(conn, account, M - timedelta(days=3))
    seed(conn)
    clock = Clock(M + timedelta(seconds=5))
    book = book_for(conn, M + timedelta(seconds=2))
    kiwoom, okx = fetches(clock)
    settings = Settings(data_dir=tmp_path, secrets_file=tmp_path / "s.toml", accounts=(KIWOOM, OKX))
    collector = Collector(settings, conn, {KIWOOM.id: FakeAdapter(kiwoom), OKX.id: FakeAdapter(okx)}, None, None,
                          book, clock=clock)
    for account in (KIWOOM, OKX):
        asyncio.run(collector.collect_account(account, M))
    clock.now = M + timedelta(seconds=50)
    assert collector.snapshot(M, "timely", M + timedelta(seconds=50))
    conn.close()

    client = TestClient(create_app(db, hash_password(PASSWORD), "i" * 48), base_url="https://testserver",
                        client=("127.0.0.1", 50000))
    assert client.post("/v1/login", json={"password": PASSWORD}).status_code == 200
    latest = client.get("/v1/portfolio/latest").json()
    totals = latest["totals"]
    assert D(totals["nav_krw"]) == D(60_000_000)
    assert (D(totals["long"]), D(totals["short"]), D(totals["gross"]), D(totals["net"])) == \
        (D(35_000_000), D(3_000_000), D(38_000_000), D(32_000_000))
    assert round(D(str(latest["totals_pct"]["gross"])), 3) == D("63.333")
    assert round(D(str(latest["totals_pct"]["net"])), 3) == D("53.333")
    assert latest["revision_kind"] == "timely" and latest["completeness"] == "complete"
    sub = by_label(client.get("/v1/exposures", params={"level": "sub_industry", "measure": "long"}).json()["buckets"])
    assert D(sub["Semiconductors"]["long"]) == D(17_500_000)
    assert D(sub["Pharmaceuticals"]["long"]) == D(10_000_000)
    assert D(sub["Application Software"]["long"]) == D(3_000_000)
    assert D(sub["Interactive Media"]["long"]) == D(2_000_000)
    assert D(sub["Unknown data"]["long"]) == D(2_500_000)
    sectors = by_label(client.get("/v1/exposures", params={"level": "sector"}).json()["buckets"])
    assert D(sectors["Information Technology"]["gross"]) == D(20_500_000)
    assert D(sectors["Health Care"]["gross"]) == D(10_000_000)

    conn = connect(db)
    later = M + timedelta(minutes=3)
    collector = Collector(settings, conn, {}, None, None, book_for(conn, M + timedelta(seconds=2)),
                          clock=Clock(later))
    collector.accounts = [KIWOOM, OKX]
    assert collector.snapshot(M, "late", later)
    rows = conn.execute("SELECT kind, gross, net, inputs_sha256 FROM portfolio_snapshots WHERE minute = ? "
                        "ORDER BY revision", (latest["as_of"],)).fetchall()
    assert [r["kind"] for r in rows] == ["timely"]
    assert (D(rows[0]["gross"]), D(rows[0]["net"])) == (D(38_000_000), D(32_000_000))
