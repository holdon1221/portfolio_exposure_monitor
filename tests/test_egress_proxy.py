import json
from pathlib import Path

import pytest
from mitmproxy.test import taddons, tflow, tutils

from portfolio_monitor.adapters.egress_proxy import EgressPolicy, PolicyError, parse_policy

ROOT = Path(__file__).resolve().parents[1]
POLICY = {"rules": [
    {"origin": "https://broker.example", "methods": ["GET"], "types": ["document"], "paths": ["/view.do"]},
    {"origin": "https://broker.example", "methods": ["POST"], "types": ["fetch"], "paths": ["/data.do"]},
    {"origin": "https://broker.example", "methods": ["GET"], "types": ["script"], "prefixes": ["/js/"]},
    {"origin": "https://alt.example:8443", "methods": ["GET"], "types": ["document"], "paths": ["/x"]},
]}


def flow(method="GET", scheme="https", host="broker.example", port=443, path="/view.do", headers=()):
    req = tutils.treq(method=method.encode(), scheme=scheme.encode(), host=host, port=port, path=path.encode(),
                      headers=list(headers))
    return tflow.tflow(req=req)


def addon():
    return EgressPolicy(parse_policy(json.dumps(POLICY)))


@pytest.mark.parametrize("args,allowed", [
    ({}, True),
    ({"path": "/view.do?q=1"}, True),
    ({"method": "POST", "path": "/data.do"}, True),
    ({"path": "/js/app.js"}, True),
    ({"host": "alt.example", "port": 8443, "path": "/x"}, True),
    ({"method": "POST"}, False),
    ({"path": "/order.do"}, False),
    ({"host": "other.example"}, False),
    ({"port": 8443}, False),
    ({"scheme": "http", "port": 80}, False),
    ({"path": "/js/../order.do"}, False),
    ({"path": "/js/%2e%2e/order.do"}, False),
    ({"path": "/js/%2E%2E/order.do"}, False),
    ({"path": "/js/x%2forder.do"}, False),
    ({"path": "/jsx/app.js"}, False),
    ({"method": "PUT", "path": "/data.do"}, False),
    ({"headers": [(b"upgrade", b"websocket")]}, False),
])
def test_request_policy(args, allowed):
    f = flow(**args)
    addon().requestheaders(f)
    assert (f.response is None) is allowed
    if not allowed:
        assert f.response.status_code == 403


def test_connect_only_to_listed_hosts():
    a = addon()
    ok = flow(method="CONNECT", path="")
    a.http_connect(ok)
    assert ok.response is None
    for host, port in (("evil.example", 443), ("broker.example", 8443), ("alt.example", 443)):
        f = flow(method="CONNECT", host=host, port=port, path="")
        a.http_connect(f)
        assert f.response.status_code == 403


def test_no_policy_denies_everything():
    a = EgressPolicy()
    f = flow()
    a.requestheaders(f)
    c = flow(method="CONNECT", path="")
    a.http_connect(c)
    assert f.response.status_code == 403 and c.response.status_code == 403


def test_websockets_are_killed():
    f = tflow.twebsocketflow()
    EgressPolicy().websocket_start(f)
    assert f.error is not None


def test_option_loads_policy_file(tmp_path):
    path = tmp_path / "p.json"
    path.write_text(json.dumps(POLICY))
    a = EgressPolicy()
    with taddons.context(a) as tctx:
        tctx.configure(a, egress_policy=str(path))
        f = flow()
        a.requestheaders(f)
        assert f.response is None


@pytest.mark.parametrize("bad", [
    {},
    {"rules": []},
    {"rules": [{"origin": "http://a.example", "methods": ["GET"], "paths": ["/x"]}]},
    {"rules": [{"origin": "https://a.example/x", "methods": ["GET"], "paths": ["/x"]}]},
    {"rules": [{"origin": "https://u@a.example", "methods": ["GET"], "paths": ["/x"]}]},
    {"rules": [{"origin": "https://a.example", "methods": ["DELETE"], "paths": ["/x"]}]},
    {"rules": [{"origin": "https://a.example", "methods": ["GET"], "paths": "/x"}]},
    {"rules": [{"origin": "https://a.example", "methods": ["GET"]}]},
    {"rules": [{"origin": "https://a.example", "methods": ["GET"], "paths": ["/a/../b"]}]},
    {"rules": [{"origin": "https://a.example", "methods": ["GET"], "prefixes": ["/js"]}]},
])
def test_invalid_policies_rejected(bad):
    with pytest.raises(PolicyError):
        parse_policy(json.dumps(bad))


@pytest.mark.parametrize("name", ["miraeasset", "shinhansec"])
def test_shipped_policies_parse(name):
    rules = parse_policy((ROOT / "deploy/oh-my-stock-mcp/policy" / f"{name}.json").read_text())
    assert rules and all(r.port == 443 for r in rules)


def test_exceptions_fail_closed(monkeypatch):
    import portfolio_monitor.adapters.egress_proxy as mod

    def boom(*args, **kwargs):
        raise ValueError("bad target")

    monkeypatch.setattr(mod, "request_allowed", boom)
    monkeypatch.setattr(mod, "host_allowed", boom)
    a = addon()
    f = flow()
    a.requestheaders(f)
    c = flow(method="CONNECT", path="")
    a.http_connect(c)
    assert f.response.status_code == 403 and c.response.status_code == 403


def test_raw_tcp_and_udp_are_killed():
    for make in (tflow.ttcpflow, tflow.tudpflow):
        f = make()
        hook = EgressPolicy().tcp_start if make is tflow.ttcpflow else EgressPolicy().udp_start
        hook(f)
        assert f.error is not None


def test_addon_loads_as_mitmproxy_script():
    from mitmproxy.addons.script import load_script

    module = load_script(str(ROOT / "src/portfolio_monitor/adapters/egress_proxy.py"))
    assert module is not None and isinstance(module.addons[0], module.EgressPolicy)
