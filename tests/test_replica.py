import asyncio
import base64
import os
import stat
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient

from portfolio_monitor.adapters import toss
from portfolio_monitor.adapters.common import ReadOnlyClient
from portfolio_monitor.adapters.egress_connect import ConnectProxy, main as proxy_main
from portfolio_monitor.api import create_app
from portfolio_monitor.auth import hash_password
from portfolio_monitor.models import FetchStatus, AccountFetch, InstrumentKey, Position
from portfolio_monitor.config import AccountConfig
from portfolio_monitor.ohlc import compact_history, eligible_minutes
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.backup import STATUS_FILE
from portfolio_monitor.storage.db import connect, migrate
from portfolio_monitor.storage.replica import publish_replica

TOSS_SPEC = """GET /api/v1/accounts
GET /api/v1/buying-power
GET /api/v1/candles
GET /api/v1/commissions
POST /api/v1/conditional-orders
GET /api/v1/conditional-orders
GET /api/v1/conditional-orders/{conditionalOrderId}
DELETE /api/v1/conditional-orders/{conditionalOrderId}
POST /api/v1/conditional-orders/{conditionalOrderId}/modify
GET /api/v1/exchange-rate
GET /api/v1/holdings
GET /api/v1/market-calendar/KR
GET /api/v1/market-calendar/US
GET /api/v1/market-indicators/prices
GET /api/v1/market-indicators/{symbol}/candles
GET /api/v1/market-indicators/{symbol}/investor-trading
GET /api/v1/orderbook
GET /api/v1/orders
POST /api/v1/orders
GET /api/v1/orders/{orderId}
POST /api/v1/orders/{orderId}/cancel
POST /api/v1/orders/{orderId}/modify
GET /api/v1/price-limits
GET /api/v1/prices
GET /api/v1/rankings
GET /api/v1/rankings/investor-trading
GET /api/v1/sectors
GET /api/v1/sectors/rankings
GET /api/v1/sectors/{sectorId}
GET /api/v1/sectors/{sectorId}/etfs
GET /api/v1/sectors/{sectorId}/stocks
GET /api/v1/sellable-quantity
GET /api/v1/stocks
GET /api/v1/stocks/all
GET /api/v1/stocks/{symbol}/credit-trades
GET /api/v1/stocks/{symbol}/investor-trading
GET /api/v1/stocks/{symbol}/program-trades
GET /api/v1/stocks/{symbol}/securities-lending
GET /api/v1/stocks/{symbol}/short-selling
GET /api/v1/stocks/{symbol}/warnings
GET /api/v1/trades
GET /api/v1/transactions
POST /oauth2/token"""


def test_toss_allowlist_rejects_every_order_endpoint():
    client = ReadOnlyClient(toss.ORIGINS[0], toss.ALLOW, toss.ORIGINS)
    allowed = []
    for line in TOSS_SPEC.splitlines():
        method, path = line.split()
        concrete = path.replace("{orderId}", "1").replace("{conditionalOrderId}", "1").replace("{symbol}", "A") \
            .replace("{sectorId}", "1")
        try:
            client.check(method, concrete)
            allowed.append((method, path))
        except PermissionError:
            pass
    assert all(method in ("GET", "POST") for method, _ in allowed)
    assert [p for m, p in allowed if m == "POST"] == ["/oauth2/token"]
    assert not any("order" in p or "transactions" in p or "sellable" in p for _, p in allowed)
    assert ("GET", "/api/v1/holdings") in allowed and ("GET", "/api/v1/accounts") in allowed


def live_db(tmp_path):
    path = tmp_path / "live" / "monitor.db"
    path.parent.mkdir()
    conn = connect(path)
    migrate(conn)
    conn.execute("INSERT INTO heartbeats (component, at) VALUES ('collector', '2026-12-01T00:00:00.000000Z')")
    return conn, path


def test_publish_replica_is_consistent_private_and_journal_free(tmp_path):
    conn, path = live_db(tmp_path)
    (path.parent / STATUS_FILE).write_text('{"at": "2026-12-01T00:00:00.000000Z", "file": "x.enc"}')
    replica = tmp_path / "replica"
    replica.mkdir()
    publish_replica(path, replica)
    target = replica / "monitor.db"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert (replica / STATUS_FILE).read_text().startswith('{"at"')
    os.chmod(replica, 0o550)
    try:
        reader = connect(target, readonly=True)
        assert reader.execute("SELECT component FROM heartbeats").fetchone()[0] == "collector"
        assert reader.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        reader.close()
        assert sorted(p.name for p in replica.iterdir()) == [STATUS_FILE, "monitor.db"]
    finally:
        os.chmod(replica, 0o750)
    conn.execute("INSERT INTO heartbeats (component, at) VALUES ('api', 'x')")
    publish_replica(path, replica)
    reader = connect(target, readonly=True)
    assert reader.execute("SELECT COUNT(*) FROM heartbeats").fetchone()[0] == 2
    reader.close()
    conn.close()


def test_api_serves_from_replica_only(tmp_path):
    conn, path = live_db(tmp_path)
    replica = tmp_path / "replica"
    replica.mkdir()
    publish_replica(path, replica)
    conn.close()
    os.chmod(replica, 0o550)
    try:
        app = create_app(replica / "monitor.db", hash_password("pw pw pw pw"), "k" * 48)
        client = TestClient(app, base_url="https://testserver", client=("127.0.0.1", 50000))
        assert client.post("/v1/login", json={"password": "pw pw pw pw"}).status_code == 200
        assert client.get("/v1/health").status_code == 200
        assert sorted(p.name for p in replica.iterdir()) == ["monitor.db"]
    finally:
        os.chmod(replica, 0o750)


def test_collector_publishes_replica(tmp_path):
    from portfolio_monitor.collector import Collector
    from portfolio_monitor.config import Settings
    from portfolio_monitor.market.book import QuoteBook

    conn, path = live_db(tmp_path)
    replica = tmp_path / "replica"
    replica.mkdir()
    settings = Settings(data_dir=path.parent, secrets_file=tmp_path / "s.toml", accounts=(), replica_dir=replica)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    collector = Collector(settings, conn, {}, None, None, QuoteBook(), clock=lambda: now)
    asyncio.run(collector.publish(now))
    assert (replica / "monitor.db").exists()
    os.chmod(replica, 0o500)
    try:
        asyncio.run(collector.publish(now + timedelta(minutes=2)))
    finally:
        os.chmod(replica, 0o700)
    alert = conn.execute("SELECT resolved_at FROM alerts WHERE alert_key = 'replica'").fetchone()
    assert alert is not None and alert[0] is None


async def _proxy_status(proxy, header: bytes) -> bytes:
    async def connector(host, port):
        reader = asyncio.StreamReader()
        reader.feed_eof()

        class W:
            def write(self, d): pass
            async def drain(self): pass
            def can_write_eof(self): return False
            def close(self): pass
            async def wait_closed(self): pass

        return reader, W()

    proxy.connector = connector
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"CONNECT openapi.tossinvest.com:443 HTTP/1.1\r\n" + header + b"\r\n")
        await writer.drain()
        data = await asyncio.wait_for(reader.read(), 5)
        writer.close()
    return data.split(b" ")[1]


@pytest.mark.parametrize("header, status", [
    (b"", b"407"),
    (b"Proxy-Authorization: Basic " + base64.b64encode(b"pem:wrong-token") + b"\r\n", b"407"),
    (b"Proxy-Authorization: Bearer x\r\n", b"407"),
    (b"Proxy-Authorization: Basic " + base64.b64encode(b"pem:" + b"t" * 40) + b"\r\n", b"200"),
])
def test_proxy_requires_collector_token(header, status):
    proxy = ConnectProxy(["openapi.tossinvest.com"], token="t" * 40)
    assert asyncio.run(_proxy_status(proxy, header)) == status


def test_proxy_refuses_to_start_without_token(monkeypatch):
    monkeypatch.delenv("PEM_PROXY_TOKEN", raising=False)
    assert proxy_main([]) == 2
    monkeypatch.setenv("PEM_PROXY_TOKEN", "short")
    assert proxy_main([]) == 2


def test_proxy_listens_beyond_loopback_only_in_a_container(monkeypatch):
    import portfolio_monitor.adapters.egress_connect as module
    monkeypatch.setenv("PEM_PROXY_TOKEN", "t" * 40)
    started = []

    async def serve(host, port, hosts, token):
        started.append(host)

    monkeypatch.setattr(module, "serve", serve)
    assert proxy_main(["--listen", "0.0.0.0:3128"]) == 2
    assert proxy_main(["--container", "--listen", "192.168.1.5:3128"]) == 2
    assert proxy_main(["--listen", "127.0.0.1:3128"]) == 0
    assert proxy_main(["--container", "--listen", "0.0.0.0:3128"]) == 0
    assert started == ["127.0.0.1", "0.0.0.0"]


def test_container_api_trusts_forwarded_addresses_only_from_its_gateway(tmp_path, monkeypatch):
    import uvicorn

    import portfolio_monitor.api as api
    conn, path = live_db(tmp_path)
    replica = tmp_path / "replica"
    replica.mkdir()
    publish_replica(path, replica)
    conn.close()
    secrets = tmp_path / "s" / "secrets.toml"
    secrets.parent.mkdir(mode=0o700)
    secrets.write_text(f'[app]\nhash_key = "{"h" * 40}"\npassword_hash = "{hash_password("pw pw pw pw")}"\n'
                       f'session_key = "{"k" * 48}"\n')
    os.chmod(secrets, 0o600)
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[service]\ndata_dir = "{replica}"\nsecrets_file = "{secrets}"\n')
    seen = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(app=app, host=kw["host"]))
    assert api.main(["--config", str(cfg), "--replica"]) == 0 and seen["host"] == "127.0.0.1"
    assert api.main(["--config", str(cfg), "--replica", "--container-gateway", "172.28.78.1"]) == 0
    assert seen["host"] == "0.0.0.0"

    def statuses(peer):
        client = TestClient(seen["app"], base_url="https://testserver", client=(peer, 50000))
        for _ in range(12):
            client.post("/v1/login", json={"password": "x"}, headers={"x-forwarded-for": f"100.64.0.{peer[-1]}"})
        return client.post("/v1/login", json={"password": "pw pw pw pw"},
                           headers={"x-forwarded-for": "100.64.0.99"}).status_code

    assert statuses("172.28.78.1") == 200
    assert statuses("172.28.78.5") == 429

    secrets.write_text(secrets.read_text().replace("password_hash", "unused"))
    assert api.main(["--config", str(cfg), "--replica"]) == 2
    assert api.main(["--config", str(cfg), "--replica", "--container-gateway", "172.28.78.1", "--tailscale-login"]) == 0
    for peer, expected in (("172.28.78.1", 200), ("172.28.78.5", 401), ("127.0.0.1", 401), ("192.168.1.5", 401)):
        client = TestClient(seen["app"], base_url="https://nas.example.ts.net", client=(peer, 50000))
        assert client.get("/v1/health", headers={"x-forwarded-for": "100.64.0.9"}).status_code == expected


def test_replica_must_not_alias_live_directory(tmp_path):
    from portfolio_monitor.config import ConfigError, load_settings
    from portfolio_monitor.storage.backup import BackupError
    conn, path = live_db(tmp_path)
    with pytest.raises(BackupError):
        publish_replica(path, path.parent)
    (tmp_path / "alias").symlink_to(path.parent)
    with pytest.raises(BackupError):
        publish_replica(path, tmp_path / "alias")
    assert sorted(p.name for p in path.parent.iterdir() if not p.name.startswith("monitor.db")) == []
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[service]\ndata_dir = "{path.parent}"\nsecrets_file = "{tmp_path}/s.toml"\n'
                   f'replica_dir = "{tmp_path / "alias"}"\n')
    with pytest.raises(ConfigError):
        load_settings(cfg)
    conn.close()


def test_api_cli_replica_flag_rejects_live_database(tmp_path, monkeypatch):
    import portfolio_monitor.api as api
    conn, path = live_db(tmp_path)
    secrets = tmp_path / "s" / "secrets.toml"
    secrets.parent.mkdir(mode=0o700)
    secrets.write_text('[app]\nhash_key = "' + "h" * 40 + '"\npassword_hash = "x"\nsession_key = "' + "k" * 48 + '"\n')
    os.chmod(secrets, 0o600)
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[service]\ndata_dir = "{path.parent}"\nsecrets_file = "{secrets}"\n')
    seen = {}
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.setdefault("app", app))
    assert api.main(["--config", str(cfg), "--replica"]) == 2
    assert "app" not in seen
    conn.close()


def test_collector_publishes_at_most_once_a_minute(tmp_path):
    from portfolio_monitor.collector import Collector
    from portfolio_monitor.config import Settings
    from portfolio_monitor.market.book import QuoteBook

    conn, path = live_db(tmp_path)
    replica = tmp_path / "replica"
    replica.mkdir()
    settings = Settings(data_dir=path.parent, secrets_file=tmp_path / "s.toml", accounts=(), replica_dir=replica)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    collector = Collector(settings, conn, {}, None, None, QuoteBook(), clock=lambda: now)
    asyncio.run(collector.publish(now))
    first = (replica / "monitor.db").stat().st_ino

    def beats():
        reader = connect(replica / "monitor.db", readonly=True)
        try:
            return reader.execute("SELECT COUNT(*) FROM heartbeats").fetchone()[0]
        finally:
            reader.close()

    conn.execute("INSERT INTO heartbeats (component, at) VALUES ('api', 'x')")
    asyncio.run(collector.publish(now + timedelta(seconds=30)))
    assert beats() == 1
    asyncio.run(collector.publish(now + timedelta(seconds=61)))
    assert beats() == 2 and (replica / "monitor.db").stat().st_ino == first


def test_symlinked_live_database_into_replica_is_rejected(tmp_path):
    from portfolio_monitor.config import ConfigError, load_settings
    from portfolio_monitor.storage.backup import BackupError
    replica = tmp_path / "replica"
    replica.mkdir()
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    real = replica / "monitor.db"
    conn = connect(real)
    migrate(conn)
    (live_dir / "monitor.db").symlink_to(real)
    with pytest.raises(BackupError):
        publish_replica(live_dir / "monitor.db", replica)
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[service]\ndata_dir = "{live_dir}"\nsecrets_file = "{tmp_path}/s.toml"\n'
                   f'replica_dir = "{replica}"\n')
    with pytest.raises(ConfigError):
        load_settings(cfg)
    conn.close()


def test_live_database_resolving_inside_replica_dir_is_rejected(tmp_path):
    from portfolio_monitor.config import ConfigError, load_settings
    from portfolio_monitor.storage.backup import BackupError
    replica = tmp_path / "replica"
    replica.mkdir()
    live_dir = tmp_path / "live"
    live_dir.mkdir()
    conn = connect(replica / "other.db")
    migrate(conn)
    (live_dir / "monitor.db").symlink_to(replica / "other.db")
    with pytest.raises(BackupError):
        publish_replica(live_dir / "monitor.db", replica)
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[service]\ndata_dir = "{live_dir}"\nsecrets_file = "{tmp_path}/s.toml"\n'
                   f'replica_dir = "{replica}"\n')
    with pytest.raises(ConfigError):
        load_settings(cfg)
    conn.close()


ACCOUNT = AccountConfig(id="00000000-0000-4000-8000-000000000001", provider="toss", type="brokerage", label="T",
                        secret="synthetic")
START = datetime(2026, 9, 1, tzinfo=timezone.utc)


def record_minute(conn, minute, kind="timely", nav="1000", quality="exact"):
    fetch = AccountFetch(account_id=ACCOUNT.id, status=FetchStatus.OK, requested_at=minute, received_at=minute,
                         cash={"KRW": D(nav)}, positions=[
                             Position("p", InstrumentKey("stock", "US", f"S{minute.minute}"), D(1), "USD", D(2))])
    repo.record_fetch(conn, fetch, minute, repo.next_attempt(conn, ACCOUNT.id, minute), minute)
    totals = {"nav_krw": D(nav), "usd_krw": D(1400), "cash": D(nav), "stablecoins": D(0), "long": D(0), "short": D(0),
              "net": D(0), "gross": D(0), "nav_quality": quality,
              "completeness": "complete" if quality == "exact" else "partial"}
    payload = {"totals": {"gross": nav, "net": "0", "gross_pct": None, "net_pct": None}, "nav": nav, "coverage": {},
               "ratios_defined": True, "accounts": {}, "dimensions": {"asset_class": {}, "sector": {"Tech": {
                   "long": nav, "short": "0", "net": nav, "gross": nav}}}}
    later = minute + timedelta(seconds=50 if kind == "timely" else 90)
    assert repo.write_portfolio_revision(conn, minute, kind, minute, later, later, totals, [("run", f"{kind}{nav}")],
                                         {"*": payload, ACCOUNT.id: payload}, "v1")


def answers(db):
    client = TestClient(create_app(db, hash_password("pw pw pw pw"), "k" * 48), base_url="https://testserver",
                        client=("127.0.0.1", 50000))
    assert client.post("/v1/login", json={"password": "pw pw pw pw"}).status_code == 200
    span = {"from": "2026-09-01T00:00:00Z", "to": "2026-09-01T02:00:00Z"}
    out = {}
    for path, params in [("portfolio/latest", {}), ("portfolio/latest", {"revision": "timely"}),
                         ("portfolio/history", span), ("portfolio/history", {**span, "revision": "timely"}),
                         ("portfolio/ohlc", {**span, "interval": "1m"}), ("portfolio/ohlc", {**span, "interval": "5m"}),
                         ("exposures", {}), ("exposures", {"account": ACCOUNT.id, "at": "2026-09-01T00:03:00Z"}),
                         ("exposures/history", {**span, "entity": "Tech", "resolution": "1m"}), ("accounts", {}),
                         (f"accounts/{ACCOUNT.id}/positions", {}), ("etfs", {}), ("etfs/1/holdings", {}),
                         ("rebalance-events", {}), ("health", {})]:
        response = client.get(f"/v1/{path}", params=params)
        body = response.json()
        for volatile in ("now", "heartbeat_age_seconds", "db_bytes", "disk_free_bytes"):
            body.pop(volatile, None)
        out[path, tuple(params.items())] = response.status_code, body
    return out


def test_incremental_replica_answers_like_the_live_database(tmp_path):
    conn, path = live_db(tmp_path)
    replica = tmp_path / "replica"
    replica.mkdir()
    target = replica / "monitor.db"
    repo.register_account(conn, ACCOUNT, START)

    def same(rebuild=False):
        inode = target.stat().st_ino if target.exists() else None
        publish_replica(path, replica, rebuild)
        assert rebuild or inode in (None, target.stat().st_ino)
        live, copy = answers(path), answers(target)
        assert live == copy
        return copy

    same()
    for m in range(12):
        record_minute(conn, START + timedelta(minutes=m), nav=str(1000 + m))
    repo.raise_alert(conn, "a", "warning", "synthetic", START)
    first = same()
    assert len(first["portfolio/ohlc", (("from", "2026-09-01T00:00:00Z"), ("to", "2026-09-01T02:00:00Z"),
                                        ("interval", "1m"))][1]["bars"]) == 12
    record_minute(conn, START + timedelta(minutes=10), "late", "2000")
    record_minute(conn, START + timedelta(minutes=11), "late", "3000", "partial")
    repo.resolve_alert(conn, "a", START)
    repo.record_gap_range(conn, START + timedelta(minutes=20), START + timedelta(minutes=30), "skipped", START)
    conn.execute("""INSERT INTO etf_versions (etf_id, as_of_date, effective_at, effective_basis, retrieved_at,
                    recorded_at, source_kind, sha256, completeness) VALUES (1, '2026-08-01', '2026-08-01', 'rule',
                    '2026-08-01', '2026-08-01', 'issuer_full', 'x', 'complete')""")
    conn.execute("INSERT INTO etf_holdings (version_id, component_key, kind) VALUES (1, 'c', 'security')")
    second = same()
    assert second["health", ()][1]["open_alerts"] == [] and second["etfs/1/holdings", ()][0] == 200
    now = START + timedelta(days=100)
    compacted = compact_history(conn, now, eligible_minutes(conn, now))
    assert compacted["minutes"] == 11
    third = same()
    record_minute(conn, START + timedelta(minutes=3), "late", "9000")
    assert same() != third
    same(rebuild=True)
    conn.close()


def test_history_of_single_minute_buckets_is_refreshed_after_compaction(tmp_path):
    conn, path = live_db(tmp_path)
    replica = tmp_path / "replica"
    replica.mkdir()
    repo.register_account(conn, ACCOUNT, START)
    record_minute(conn, START)
    publish_replica(path, replica)
    now = START + timedelta(days=100)
    assert compact_history(conn, now, eligible_minutes(conn, now)) == {
        "cutoff": "2026-09-11T00:00:00.000000Z", "minutes": 1, "buckets": 1}
    publish_replica(path, replica, False)
    reader = connect(replica / "monitor.db", readonly=True)
    assert [r["span_minutes"] for r in reader.execute("SELECT * FROM nav_history")] == [5]
    reader.close()
    conn.close()


def test_replica_leaves_out_what_the_api_does_not_read(tmp_path):
    conn, path = live_db(tmp_path)
    replica = tmp_path / "replica"
    replica.mkdir()
    repo.register_account(conn, ACCOUNT, START)
    record_minute(conn, START)
    publish_replica(path, replica)
    record_minute(conn, START + timedelta(minutes=1))
    publish_replica(path, replica, False)
    reader = connect(replica / "monitor.db", readonly=True)
    names = {r[0] for r in reader.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert names.isdisjoint({"raw_responses", "price_batches", "snapshot_inputs"})
    assert reader.execute("SELECT COUNT(*), COUNT(inputs) FROM portfolio_snapshots").fetchone()[:] == (2, 0)
    reader.close()
    conn.close()


def test_failed_update_is_followed_by_a_rebuild(tmp_path):
    from portfolio_monitor.collector import Collector
    from portfolio_monitor.config import Settings
    from portfolio_monitor.market.book import QuoteBook

    conn, path = live_db(tmp_path)
    replica = tmp_path / "replica"
    replica.mkdir()
    settings = Settings(data_dir=path.parent, secrets_file=tmp_path / "s.toml", accounts=(), replica_dir=replica)
    now = datetime(2026, 12, 1, tzinfo=timezone.utc)
    collector = Collector(settings, conn, {}, None, None, QuoteBook(), clock=lambda: now)
    asyncio.run(collector.publish(now))
    (replica / "monitor.db").write_bytes(b"damaged" * 1000)
    (replica / "monitor.db-journal").write_bytes(b"left over")
    asyncio.run(collector.publish(now + timedelta(minutes=2)))
    alert = "SELECT resolved_at FROM alerts WHERE alert_key = 'replica'"
    assert conn.execute(alert).fetchone()[0] is None
    asyncio.run(collector.publish(now + timedelta(minutes=4)))
    assert conn.execute(alert).fetchone()[0] is not None
    assert sorted(p.name for p in replica.iterdir()) == ["monitor.db"]
    reader = connect(replica / "monitor.db", readonly=True)
    assert reader.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    reader.close()
    conn.close()
