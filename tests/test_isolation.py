import asyncio
import os
import stat
from pathlib import Path

import pytest

from portfolio_monitor.adapters.egress_connect import ConnectProxy, main
from portfolio_monitor.storage.db import connect, migrate

UNITS = Path(__file__).resolve().parents[1] / "deploy/systemd"


class Upstream:
    def __init__(self):
        self.sent = bytearray()
        self.closed = False

    def write(self, data):
        self.sent.extend(data)

    async def drain(self):
        return None

    def can_write_eof(self):
        return True

    def write_eof(self):
        return None

    def close(self):
        self.closed = True


async def exchange(proxy, request: bytes, upstream_reply: bytes = b"pong"):
    calls = []
    up_writer = Upstream()

    async def connector(host, port):
        calls.append((host, port))
        reader = asyncio.StreamReader()
        reader.feed_data(upstream_reply)
        reader.feed_eof()
        return reader, up_writer

    proxy.connector = connector
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(request)
        await writer.drain()
        writer.write_eof()
        data = await asyncio.wait_for(reader.read(), 5)
        writer.close()
    return data, calls, bytes(up_writer.sent)


def test_allowed_host_is_tunnelled_without_interception():
    proxy = ConnectProxy(["openapi.tossinvest.com"])
    data, calls, sent = asyncio.run(exchange(
        proxy, b"CONNECT openapi.tossinvest.com:443 HTTP/1.1\r\nHost: openapi.tossinvest.com:443\r\n\r\nping"))
    assert data.startswith(b"HTTP/1.1 200 Connection Established\r\n\r\n") and data.endswith(b"pong")
    assert calls == [("openapi.tossinvest.com", 443)] and sent == b"ping"


@pytest.mark.parametrize("request_line, status", [
    (b"CONNECT evil.example.com:443 HTTP/1.1", b"403"),
    (b"CONNECT openapi.tossinvest.com:80 HTTP/1.1", b"403"),
    (b"CONNECT 10.0.0.1:443 HTTP/1.1", b"403"),
    (b"GET http://openapi.tossinvest.com/ HTTP/1.1", b"405"),
    (b"CONNECT OPENAPI.TOSSINVEST.COM:443 HTTP/1.1", b"405"),
])
def test_other_requests_are_refused(request_line, status):
    proxy = ConnectProxy(["openapi.tossinvest.com"])
    data, calls, _ = asyncio.run(exchange(proxy, request_line + b"\r\n\r\n"))
    assert data.split(b" ")[1] == status and calls == []


def test_oversized_or_incomplete_heads_are_rejected():
    proxy = ConnectProxy(["openapi.tossinvest.com"])
    data, calls, _ = asyncio.run(exchange(proxy, b"CONNECT openapi.tossinvest.com:443 HTTP/1.1\r\nX: "
                                          + b"a" * 70000))
    assert data.split(b" ")[1] == b"400" and calls == []


def test_allowlist_validation_and_cli():
    with pytest.raises(ValueError):
        ConnectProxy(["Bad_Host"])
    with pytest.raises(ValueError):
        ConnectProxy([])
    assert main(["--listen", "0.0.0.0:3128"]) == 2
    assert main(["--allow", "*.example.com"]) == 2


def test_database_files_are_group_shared(tmp_path):
    old = os.umask(0o077)
    try:
        conn = connect(tmp_path / "m.db")
        migrate(conn)
        conn.execute("INSERT INTO heartbeats (component, at) VALUES ('x', 'y')")
        for name, mode in (("m.db", 0o640), ("m.db-wal", 0o640), ("m.db-shm", 0o660)):
            assert stat.S_IMODE((tmp_path / name).stat().st_mode) == mode, name
        conn.close()
        os.chmod(tmp_path / "m.db", 0o600)
        connect(tmp_path / "m.db").close()
        assert stat.S_IMODE((tmp_path / "m.db").stat().st_mode) == 0o640
    finally:
        os.umask(old)


def test_units_separate_credentials_and_egress():
    api = (UNITS / "pem-api.service").read_text()
    collector = (UNITS / "pem-collector.service").read_text()
    proxy = (UNITS / "pem-egress-connect.service").read_text()
    assert "User=pem-api" in api and "/etc/portfolio-monitor/api.toml" in api
    assert "-/etc/portfolio-monitor/secrets.toml" in api and "-/etc/portfolio-monitor/backup.key" in api
    assert "IPAddressDeny=any" in collector and "IPAddressAllow=localhost" in collector
    assert "Requires=pem-egress-connect.service" in collector
    assert "User=pem-egress" in proxy and "--listen 127.0.0.1:3128" in proxy
    for directive in ("NoNewPrivileges=yes", "ProtectSystem=strict", "CapabilityBoundingSet=", "PrivateTmp=yes"):
        assert directive in proxy


def test_admission_limit_and_numeric_hosts(monkeypatch):
    import portfolio_monitor.adapters.egress_connect as module
    with pytest.raises(ValueError):
        ConnectProxy(["10.0.0.1"])
    proxy = ConnectProxy(["openapi.tossinvest.com"])
    proxy.active = module.MAX_CLIENTS

    async def run():
        server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            data = await asyncio.wait_for(reader.read(), 5)
            writer.close()
        return data

    assert asyncio.run(run()).split(b" ")[1] == b"503" and proxy.active == module.MAX_CLIENTS


def test_complete_header_over_production_limit_is_rejected():
    import portfolio_monitor.adapters.egress_connect as module

    async def run():
        proxy = ConnectProxy(["openapi.tossinvest.com"])
        server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0, limit=module.MAX_HEAD)
        port = server.sockets[0].getsockname()[1]
        async with server:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"CONNECT openapi.tossinvest.com:443 HTTP/1.1\r\nX: " + b"a" * (module.MAX_HEAD + 10)
                         + b"\r\n\r\n")
            await writer.drain()
            data = await asyncio.wait_for(reader.read(), 5)
            writer.close()
        return data

    assert asyncio.run(run()).split(b" ")[1] == b"400"


def test_permission_repair_refuses_links(tmp_path):
    target = tmp_path / "secret"
    target.write_text("x")
    os.chmod(target, 0o600)
    (tmp_path / "m.db").symlink_to(target)
    with pytest.raises(OSError):
        connect(tmp_path / "m.db")
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    other = tmp_path / "n.db"
    connect(other).close()
    os.link(other, tmp_path / "hard")
    with pytest.raises(PermissionError):
        connect(other)


def _rule(*exprs):
    return {"rule": {"family": "inet", "table": "pem", "chain": "out", "expr": list(exprs)}}


def _match(key, value):
    left = {"payload": {"protocol": "tcp", "field": "dport"}} if key == "dport" else {"meta": {"key": key}}
    return {"match": {"op": "==", "left": left, "right": value}}


CHAIN = {"chain": {"family": "inet", "table": "pem", "name": "out", "type": "filter", "hook": "output", "prio": 0}}
ACCEPT = _rule(_match("skuid", 998), _match("oif", "lo"), _match("dport", 3128), {"accept": None})
DROP = _rule(_match("skuid", 998), {"drop": None})
BRIDGE = _rule(_match("skuid", 997), _match("oif", "lo"), _match("dport", 8080), {"accept": None})


@pytest.mark.parametrize("items, ok", [
    ([CHAIN, ACCEPT, DROP], True),
    ([CHAIN, BRIDGE, ACCEPT, DROP], True),
    ([CHAIN, DROP], False),
    ([CHAIN, _rule({"accept": None}), ACCEPT, DROP], False),
    ([CHAIN, _rule(_match("skuid", 998), {"accept": None}), DROP], False),
    ([CHAIN, _rule({"jump": {"target": "x"}}), ACCEPT, DROP], False),
    ([CHAIN, ACCEPT], False),
    ([{"chain": {**CHAIN["chain"], "hook": "input"}}, ACCEPT, DROP], False),
    ([CHAIN, DROP, ACCEPT], False),
    ([], False),
])
def test_firewall_check_requires_hooked_chain_and_order(items, ok):
    from portfolio_monitor.adapters.egress_connect import firewall_ok
    result = firewall_ok({"nftables": items}, "pem", 998, 3128)
    assert result is ok


def test_collector_unit_runs_firewall_check():
    collector = (UNITS / "pem-collector.service").read_text()
    assert "ExecStartPre=+/opt/pem/app/.venv/bin/pem-egress-connect --check-firewall pem" in collector
    api = (UNITS / "pem-api.service").read_text()
    assert "UMask=0007" in api


def test_return_before_drop_is_a_bypass():
    from portfolio_monitor.adapters.egress_connect import firewall_ok
    items = [CHAIN, _rule({"return": None}), ACCEPT, DROP]
    assert firewall_ok({"nftables": items}, "pem", 998, 3128) is False


def test_foreign_sidecars_are_removed_or_refused(tmp_path, monkeypatch):
    import portfolio_monitor.storage.db as db
    path = tmp_path / "m.db"
    connect(path).close()
    (tmp_path / "m.db-shm").write_bytes(b"x")
    (tmp_path / "m.db-wal").write_bytes(b"")
    real_uid = os.getuid()
    monkeypatch.setattr(db.os, "getuid", lambda: real_uid + 1)
    db.drop_foreign_sidecars(path)
    assert not (tmp_path / "m.db-shm").exists() and not (tmp_path / "m.db-wal").exists()
    (tmp_path / "m.db-wal").write_bytes(b"frames")
    with pytest.raises(PermissionError):
        db.drop_foreign_sidecars(path)


def test_slot_released_after_cancellation():
    proxy = ConnectProxy(["openapi.tossinvest.com"])

    async def run():
        server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            await asyncio.sleep(0.05)
            assert proxy.active == 1
            writer.close()
            for _ in range(100):
                if proxy.active == 0:
                    break
                await asyncio.sleep(0.02)
        return proxy.active

    assert asyncio.run(run()) == 0


def test_nftables_file_replaces_table_atomically():
    text = (Path(__file__).resolve().parents[1] / "deploy/nftables/pem.nft").read_text()
    assert text.startswith("table inet pem\ndelete table inet pem\ntable inet pem {")


def test_writer_refuses_foreign_sidecars_after_open(tmp_path, monkeypatch):
    import portfolio_monitor.storage.db as db
    path = tmp_path / "m.db"
    connect(path).close()
    monkeypatch.setattr(db, "drop_foreign_sidecars", lambda p: None)
    real_uid = os.getuid()
    monkeypatch.setattr(db, "share_with_group", lambda p: None)
    monkeypatch.setattr(db.os, "getuid", lambda: real_uid + 1)
    with pytest.raises(PermissionError, match="not owned"):
        db.connect(path)
