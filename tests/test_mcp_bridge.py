import asyncio
import json
import logging
import os
import sys
import tempfile
import textwrap

import pytest

from portfolio_monitor.adapters.common import ProviderError, ProviderTimeout
from portfolio_monitor.adapters.mcp_bridge import (
    Bridge,
    BridgeError,
    McpStdio,
    bridge_call,
    mcp_environment,
    validate_request,
)
from portfolio_monitor.config import ConfigError

FAKE_SERVER = textwrap.dedent("""
    import json, os, subprocess, sys, time
    mode = sys.argv[1]
    print("password=hunter2 secret", file=sys.stderr, flush=True)
    print("[request-policy] denied POST https://broker.example/acct/12345678/order.do fetch", file=sys.stderr,
          flush=True)
    print("[request-policy] denied GET https://broker.example/x?acct=55556666 document", file=sys.stderr, flush=True)
    if mode == "child":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        open(sys.argv[2], "w").write(str(child.pid))
    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        if msg["method"] == "initialize":
            out = {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {"name": "fake"}}
        elif mode == "crash":
            sys.exit(1)
        elif mode == "slow":
            time.sleep(5)
            out = {}
        elif mode == "error":
            out = {"isError": True, "content": [{"type": "text", "text": "boom"}]}
        elif mode == "auth":
            out = {"isError": True, "content": [{"type": "text", "text": "미래에셋증권 인증에 실패했습니다."}]}
        elif mode == "expired":
            out = {"isError": True, "content": [{"type": "text", "text": "저장된 신한투자증권 세션이 만료되었습니다."}]}
        elif mode == "mfa":
            out = {"isError": True, "content": [{"type": "text", "text": "Multi-factor challenge required"}]}
        else:
            args = msg["params"]["arguments"]
            row = {"brokerId": args["brokerId"], "accountNumber": args.get("accountNumber", "1234567"),
                   "ownerName": "Hong", "raw": {"secret": "x"}, "totalAssetRaw": "1,000",
                   "accountType": {"nested": "secret"}}
            key = "accounts" if msg["params"]["name"] == "get_normalized_accounts" else "holdings"
            broker = {"nested": 1} if mode == "nestedbroker" else args["brokerId"]
            out = {"content": [], "structuredContent": {"brokerId": broker, key: [row],
                                                        "debugPaths": ["/tmp/x"]}}
        print(json.dumps({"jsonrpc": "2.0", "method": "notifications/message", "params": {}}), flush=True)
        print("not json", flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": out}), flush=True)
""")


def stdio(tmp_path, mode="ok", timeout=5.0, extra=()):
    script = tmp_path / "fake_mcp.py"
    script.write_text(FAKE_SERVER)
    return McpStdio([sys.executable, str(script), mode, *extra], {"PATH": os.environ.get("PATH", "")},
                    str(tmp_path), timeout)


def sock(name):
    return os.path.join(tempfile.mkdtemp(prefix="pem"), name)


@pytest.mark.parametrize("request_,error", [
    ({"tool": "get_normalized_accounts", "args": {}}, None),
    ({"tool": "get_normalized_holdings", "args": {"accountNumber": "123-45-678901"}}, None),
    ({"tool": "setup_miraeasset_session", "args": {}}, "tool_not_allowed"),
    ({"tool": "get_all_accounts", "args": {}}, "tool_not_allowed"),
    ({"tool": "get_normalized_accounts", "args": {"brokerId": "kiwoom"}}, "bad_request"),
    ({"tool": "get_normalized_holdings", "args": {"accountNumber": "12;rm"}}, "bad_request"),
    ({"tool": "get_normalized_holdings", "args": {"accountNumber": 12345678}}, "bad_request"),
    ({"tool": "get_normalized_holdings", "args": {"allAccounts": True}}, "bad_request"),
    ({"tool": "get_normalized_holdings", "args": {"accountNumber": None}}, "bad_request"),
    ({"tool": "get_normalized_holdings", "args": {"accountNumber": "--------"}}, "bad_request"),
    ({"tool": "get_normalized_accounts", "args": {}, "extra": 1}, "bad_request"),
    (["get_normalized_accounts"], "bad_request"),
])
def test_request_validation(request_, error):
    if error:
        with pytest.raises(BridgeError) as exc:
            validate_request("miraeasset", request_)
        assert exc.value.code == error
    else:
        tool, args = validate_request("miraeasset", request_)
        assert args["brokerId"] == "miraeasset"


def test_stdio_round_trip_and_brokerid_injection(tmp_path):
    async def scenario():
        mcp = stdio(tmp_path)
        bridge = Bridge("shinhansec", mcp)
        out = await bridge.respond(b'{"tool": "get_normalized_holdings", "args": {"accountNumber": "1234567890"}}\n')
        again = await bridge.respond(b'{"tool": "get_normalized_accounts", "args": {}}\n')
        await mcp.close()
        return out, again

    out, again = asyncio.run(scenario())
    assert out == {"ok": True, "result": {"brokerId": "shinhansec", "holdings": [
        {"brokerId": "shinhansec", "accountNumber": "1234567890"}]}}
    assert again["result"] == {"brokerId": "shinhansec", "accounts": [
        {"brokerId": "shinhansec", "accountNumber": "1234567", "totalAssetRaw": "1,000"}]}


@pytest.mark.parametrize("mode,code", [("crash", "unavailable"), ("error", "tool_error"), ("slow", "timeout"),
                                       ("auth", "auth_failed"), ("mfa", "auth_failed"), ("expired", "auth_failed")])
def test_stdio_failures(tmp_path, mode, code):
    async def scenario():
        mcp = stdio(tmp_path, mode, timeout=1.0)
        broker = "shinhansec" if mode == "expired" else "miraeasset"
        result = await Bridge(broker, mcp).respond(b'{"tool": "get_normalized_accounts", "args": {}}\n')
        await mcp.close()
        return result

    assert asyncio.run(scenario()) == {"ok": False, "error": code}


def test_restart_after_crash(tmp_path):
    async def scenario():
        mcp = stdio(tmp_path, "crash", timeout=2.0)
        bridge = Bridge("miraeasset", mcp)
        first = await bridge.respond(b'{"tool": "get_normalized_accounts", "args": {}}\n')
        mcp.command[-1] = "ok"
        second = await bridge.respond(b'{"tool": "get_normalized_accounts", "args": {}}\n')
        await mcp.close()
        return first, second

    first, second = asyncio.run(scenario())
    assert first["ok"] is False and second["ok"] is True


def test_unix_socket_end_to_end(tmp_path):
    async def scenario():
        mcp = stdio(tmp_path)
        bridge = Bridge("miraeasset", mcp)
        path = sock("b.sock")
        server = await asyncio.start_unix_server(bridge.handle, path=path)
        async with server:
            good = await bridge_call(path, "get_normalized_accounts", {}, 5)
            with pytest.raises(ProviderError) as exc:
                await bridge_call(path, "setup_miraeasset_session", {}, 5)
            await mcp.close()
        return good, exc.value.code

    good, code = asyncio.run(scenario())
    assert good["accounts"][0]["accountNumber"] == "1234567"
    assert code == "bridge_tool_not_allowed"


def test_bridge_call_errors(tmp_path):
    async def responder(payload):
        path = sock("r.sock")

        async def handle(reader, writer):
            await reader.readline()
            writer.write(payload)
            await writer.drain()
            writer.close()

        server = await asyncio.start_unix_server(handle, path=path)
        async with server:
            try:
                await bridge_call(path, "get_normalized_accounts", {}, 2)
            except Exception as exc:
                return exc
        return None

    assert asyncio.run(responder(b'{"ok": false, "error": "timeout"}\n')).__class__ is ProviderTimeout
    assert asyncio.run(responder(b'{"ok": false, "error": "secret 123"}\n')).code == "bridge_unexpected"
    assert asyncio.run(responder(b'{"ok": false, "error": "auth_failed"}\n')).status.value == "auth_failed"
    assert asyncio.run(responder(b'not json\n')).code == "bridge_bad_response"
    assert asyncio.run(responder(b'{"ok": true, "result": []}\n')).code == "bridge_bad_response"
    with pytest.raises(ProviderError):
        asyncio.run(bridge_call(sock("missing.sock"), "get_normalized_accounts", {}, 1))


def test_environment_contains_only_this_broker(monkeypatch):
    monkeypatch.setenv("OKX_SECRET", "leak")
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.delenv("LANG", raising=False)
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    settings = {"bridge": {"mcp_dir": "/opt/m", "data_dir": "/var/lib/m", "policy": "/p.json",
                           "proxy": "http://127.0.0.1:8899", "proxy_ca": "/ca.pem"},
                "credentials": {"user_id": "u", "password": "p", "account_password": "1234"}}
    env = mcp_environment("miraeasset", settings)
    assert env["MIRAEASSET_USER_ID"] == "u" and env["MIRAEASSET_AUTH_MODE"] == "credentials"
    assert "OKX_SECRET" not in env and "SHINHANSEC_ACCOUNT_PASSWORD" not in env
    assert set(env) == {"PATH", "HOME", "STOCK_MCP_DATA_DIR", "BROWSER_HEADLESS", "STOCK_MCP_REQUEST_POLICY",
                        "STOCK_MCP_EGRESS_PROXY", "STOCK_MCP_PROXY_CA", "MIRAEASSET_AUTH_MODE",
                        "MIRAEASSET_USER_ID", "MIRAEASSET_USER_PASSWORD"}
    assert mcp_environment("shinhansec", settings)["SHINHANSEC_ACCOUNT_PASSWORD"] == "1234"
    with pytest.raises(ConfigError):
        mcp_environment("miraeasset", {"bridge": settings["bridge"], "credentials": {"user_id": "u"}})
    with pytest.raises(ConfigError):
        mcp_environment("miraeasset", {"bridge": {**settings["bridge"], "proxy": ""}, "credentials": {}})


def test_shinhan_manual_session_does_not_load_login_credentials(monkeypatch):
    monkeypatch.setenv("SHINHANSEC_USER_PASSWORD", "inherited")
    monkeypatch.setenv("DOTENV_CONFIG_PATH", "/other.env")
    bridge = {"mcp_dir": "/opt/m", "data_dir": "/var/lib/m", "policy": "/p.json", "auth_mode": "manual_session",
              "proxy": "http://127.0.0.1:8899", "proxy_ca": "/ca.pem"}
    env = mcp_environment("shinhansec", {"bridge": bridge})
    assert env["SHINHANSEC_AUTH_MODE"] == "manual_session" and env["DOTENV_CONFIG_PATH"] == os.devnull
    assert not {"SHINHANSEC_USER_ID", "SHINHANSEC_USER_PASSWORD", "SHINHANSEC_ACCOUNT_PASSWORD"} & env.keys()
    with pytest.raises(ConfigError, match="auth_mode"):
        mcp_environment("miraeasset", {"bridge": bridge})


def test_oversized_request_rejected(tmp_path):
    async def scenario():
        mcp = stdio(tmp_path)
        bridge = Bridge("miraeasset", mcp)
        path = sock("o.sock")
        server = await asyncio.start_unix_server(bridge.handle, path=path, limit=1024)
        async with server:
            reader, writer = await asyncio.open_unix_connection(path)
            writer.write(b'{"tool": "' + b"x" * 5000 + b'"}\n')
            await writer.drain()
            line = await reader.readline()
            writer.close()
        await mcp.close()
        return json.loads(line)

    assert asyncio.run(scenario()) == {"ok": False, "error": "bad_request"}


def test_stderr_is_filtered(tmp_path, caplog):
    async def scenario():
        mcp = stdio(tmp_path)
        await Bridge("miraeasset", mcp).respond(b'{"tool": "get_normalized_accounts", "args": {}}\n')
        await asyncio.sleep(0.2)
        await mcp.close()

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert "hunter2" not in caplog.text
    assert "[request-policy] denied POST https://broker.example/acct/####/order.do fetch" in caplog.text
    assert "12345678" not in caplog.text and "55556666" not in caplog.text and "acct=" not in caplog.text


def test_close_kills_process_group(tmp_path):
    pid_file = tmp_path / "child.pid"

    async def scenario():
        mcp = stdio(tmp_path, "child", extra=(str(pid_file),))
        await Bridge("miraeasset", mcp).respond(b'{"tool": "get_normalized_accounts", "args": {}}\n')
        child = int(pid_file.read_text())
        await asyncio.wait_for(mcp.close(), 10)
        await asyncio.sleep(0.2)
        return child

    child = asyncio.run(scenario())
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)


def test_group_killed_even_after_parent_exit(tmp_path, monkeypatch):
    import signal

    import portfolio_monitor.adapters.mcp_bridge as mod

    calls = []

    class Proc:
        pid = 4242
        returncode = 0
        stdin = None

        async def wait(self):
            return 0

    monkeypatch.setattr(mod.os, "killpg", lambda pid, sig: calls.append((pid, sig)))
    mcp = stdio(tmp_path)
    mcp.proc = Proc()
    asyncio.run(mcp.close())
    assert calls == [(4242, signal.SIGKILL)]


def test_non_string_broker_id_is_dropped(tmp_path):
    async def scenario():
        mcp = stdio(tmp_path, "nestedbroker")
        out = await Bridge("miraeasset", mcp).respond(b'{"tool": "get_normalized_accounts", "args": {}}\n')
        await mcp.close()
        return out

    assert asyncio.run(scenario())["result"]["brokerId"] is None
