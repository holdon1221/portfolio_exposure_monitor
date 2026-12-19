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


def test_units_separate_credentials_and_egress():
    api = (UNITS / "pem-api.service").read_text()
    collector = (UNITS / "pem-collector.service").read_text()
    proxy = (UNITS / "pem-egress-connect.service").read_text()
    assert "/etc/portfolio-monitor/api.toml" in api
    for hidden in ("secrets.toml", "backup.key", "collector.env", "bridge-shinhansec.toml", "bridge-miraeasset.toml"):
        assert f"-/etc/portfolio-monitor/{hidden}" in api
    for directive in ("-/var/lib/portfolio-monitor/backups", "-/run/pem-shinhansec", "ProtectProc=invisible",
                      "ProcSubset=pid", "SystemCallFilter=~@debug @mount @privileged"):
        assert directive in api
    assert "SupplementaryGroups" not in api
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


def _rule(*exprs):
    return {"rule": {"family": "inet", "table": "pem", "chain": "out", "expr": list(exprs)}}


def _match(key, value):
    left = {"payload": {"protocol": "tcp", "field": "dport"}} if key == "dport" else {"meta": {"key": key}}
    return {"match": {"op": "==", "left": left, "right": value}}


CHAIN = {"chain": {"family": "inet", "table": "pem", "name": "out", "type": "filter", "hook": "output", "prio": 0}}
ACCEPT = _rule(_match("skuid", 998), _match("oif", "lo"), _match("dport", 3128), {"accept": None})
DROP = _rule(_match("skuid", 998), {"drop": None})
API_REPLY = _rule(_match("skuid", 998), _match("oif", "lo"),
                  {"match": {"op": "==", "left": {"payload": {"protocol": "tcp", "field": "sport"}}, "right": 8787}},
                  {"match": {"op": "in", "left": {"ct": {"key": "state"}}, "right": "established"}},
                  {"accept": None})
OPEN_REPLY = _rule(_match("skuid", 998), _match("oif", "lo"),
                   {"match": {"op": "==", "left": {"payload": {"protocol": "tcp", "field": "sport"}}, "right": 8787}},
                   {"accept": None})
BRIDGE = _rule(_match("skuid", 997), _match("oif", "lo"), _match("dport", 8080), {"accept": None})


@pytest.mark.parametrize("items, ok", [
    ([CHAIN, ACCEPT, DROP], True),
    ([CHAIN, BRIDGE, ACCEPT, DROP], True),
    ([CHAIN, ACCEPT, API_REPLY, DROP], False),
    ([CHAIN, ACCEPT, OPEN_REPLY, DROP], False),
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
    assert "UMask=0077" in api


def test_return_before_drop_is_a_bypass():
    from portfolio_monitor.adapters.egress_connect import firewall_ok
    items = [CHAIN, _rule({"return": None}), ACCEPT, DROP]
    assert firewall_ok({"nftables": items}, "pem", 998, 3128) is False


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


def test_bridge_rules_need_no_api_reply_rule():
    from portfolio_monitor.adapters.egress_connect import firewall_ok
    bridge_accept = _rule(_match("skuid", 997), _match("oif", "lo"), _match("dport", 8081), {"accept": None})
    bridge_drop = _rule(_match("skuid", 997), {"drop": None})
    items = [CHAIN, ACCEPT, API_REPLY, DROP, bridge_accept, bridge_drop]
    assert firewall_ok({"nftables": items}, "pem-shinhansec", 997, 8081)
    assert not firewall_ok({"nftables": items}, "pem-shinhansec", 997, 9999)


def test_bridge_check_rejects_api_exception_and_shared_sets():
    from portfolio_monitor.adapters.egress_connect import firewall_ok
    b_accept = _rule(_match("skuid", 997), _match("oif", "lo"), _match("dport", 8081), {"accept": None})
    b_drop = _rule(_match("skuid", 997), {"drop": None})
    b_reply = _rule(_match("skuid", 997), _match("oif", "lo"),
                    {"match": {"op": "==", "left": {"payload": {"protocol": "tcp", "field": "sport"}}, "right": 8787}},
                    {"match": {"op": "in", "left": {"ct": {"key": "state"}}, "right": "established"}},
                    {"accept": None})
    shared = _rule({"match": {"op": "==", "left": {"meta": {"key": "skuid"}}, "right": {"set": [996, 997]}}},
                   {"accept": None})
    assert not firewall_ok({"nftables": [CHAIN, b_accept, b_reply, b_drop]}, "pem-x", 997, 8081)
    assert not firewall_ok({"nftables": [CHAIN, shared, b_accept, b_drop]}, "pem-x", 997, 8081)


def test_named_set_references_are_not_assumed_foreign():
    from portfolio_monitor.adapters.egress_connect import firewall_ok
    b_accept = _rule(_match("skuid", 997), _match("oif", "lo"), _match("dport", 8081), {"accept": None})
    b_drop = _rule(_match("skuid", 997), {"drop": None})
    named = _rule(_match("skuid", "@trusted"), {"accept": None})
    assert not firewall_ok({"nftables": [CHAIN, named, b_accept, b_drop]}, "pem-x", 997, 8081)


def test_firewall_unit_touches_only_our_table():
    unit = (UNITS / "pem-nftables.service").read_text()
    assert "ExecStart=/usr/sbin/nft -f /etc/portfolio-monitor/pem.nft" in unit
    assert "ExecStop=/usr/sbin/nft delete table inet pem" in unit and "flush" not in unit
    ruleset = (Path(__file__).resolve().parents[1] / "deploy/nftables/pem.nft").read_text()
    assert "flush" not in ruleset and ruleset.count("table inet pem") == 3
    docs = (Path(__file__).resolve().parents[1] / "docs/DEPLOY.md").read_text()
    assert "systemctl enable --now nftables" not in docs and ">> /etc/nftables.conf" not in docs
