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
        for name in ("m.db", "m.db-wal", "m.db-shm"):
            assert stat.S_IMODE((tmp_path / name).stat().st_mode) == 0o660, name
        conn.close()
        os.chmod(tmp_path / "m.db", 0o600)
        connect(tmp_path / "m.db").close()
        assert stat.S_IMODE((tmp_path / "m.db").stat().st_mode) == 0o660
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


def test_collector_start_check_matches_name_or_uid():
    import re
    line = next(l for l in (UNITS / "pem-collector.service").read_text().splitlines()
                if l.startswith("ExecStartPre="))
    script = line.split("-c '", 1)[1].rsplit("'", 1)[0].replace("$$", "$")
    pattern = re.search(r'grep -Eq "(.*)"', script).group(1).replace('\\"', '"').replace("$u", "998")
    for listing in ('meta skuid "pem" drop', "meta skuid pem drop", "meta skuid 998 drop"):
        assert re.search(pattern, listing)
    for listing in ('meta skuid "pem-api" drop', "meta skuid 99 drop"):
        assert not re.search(pattern, listing)
    api = (UNITS / "pem-api.service").read_text()
    assert "UMask=0007" in api
