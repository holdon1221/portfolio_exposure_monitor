from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import signal
import sys
from pathlib import Path

from portfolio_monitor.adapters.common import AuthError, ParseError, ProviderError, ProviderTimeout
from portfolio_monitor.config import ConfigError, read_private_toml

PROTOCOL_VERSION = "2025-06-18"
LINE_LIMIT = 16 * 1024 * 1024
REQUEST_LIMIT = 64 * 1024
BROKERS = {"shinhansec": "SHINHANSEC", "miraeasset": "MIRAEASSET"}
TOOLS = {"get_normalized_accounts": frozenset(), "get_normalized_holdings": frozenset({"accountNumber"})}
ACCOUNT_RE = re.compile(r"[0-9-]{6,24}")
PASSTHROUGH_ENV = ("PATH", "LANG", "PLAYWRIGHT_BROWSERS_PATH")
ERROR_CODES = {"bad_request", "tool_not_allowed", "mcp_error", "tool_error", "timeout", "unavailable", "bad_result",
               "auth_failed"}
AUTH_HINTS = ("인증", "로그인", "비밀번호", "보안", "본인", "세션", "login", "log in", "sign in", "signin", "auth",
              "credential", "password", "captcha", "otp", "mfa", "2fa", "factor", "challenge", "verif", "session")
SAFE_STDERR_RE = re.compile(r"\[request-policy\] denied ([A-Z]{3,7}) (https://[A-Za-z0-9.-]{1,253}(?::[0-9]{1,5})?)"
                            r"(/[A-Za-z0-9._~/-]{0,300}) ([a-z-]{1,30})")
DIGITS_RE = re.compile(r"[0-9]{4,}")
ACCOUNT_FIELDS = ("brokerId", "accountNumber", "accountType", "totalAssetRaw")
HOLDING_FIELDS = ("brokerId", "accountNumber", "category", "productCode", "productName", "currency", "quantityRaw",
                  "currentPriceRaw", "evaluationAmountRaw", "nativeEvaluationAmountRaw", "fxRateRaw")
PROJECTIONS = {"get_normalized_accounts": ("accounts", ACCOUNT_FIELDS),
               "get_normalized_holdings": ("holdings", HOLDING_FIELDS)}
log = logging.getLogger(__name__)


class BridgeError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class McpStdio:
    def __init__(self, command: list[str], env: dict[str, str], cwd: str, timeout: float):
        self.command, self.env, self.cwd, self.timeout = command, env, cwd, timeout
        self.proc: asyncio.subprocess.Process | None = None
        self._next_id = 0
        self._stderr_task: asyncio.Task | None = None

    async def _start(self) -> None:
        self.proc = await asyncio.create_subprocess_exec(
            *self.command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=self.env, cwd=self.cwd, limit=LINE_LIMIT, start_new_session=True)
        self._stderr_task = asyncio.create_task(self._drain_stderr(self.proc.stderr))
        result = await self._rpc("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                                "clientInfo": {"name": "portfolio-monitor", "version": "0.1.0"}})
        if result.get("protocolVersion") != PROTOCOL_VERSION:
            raise BridgeError("mcp_error")
        await self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    @staticmethod
    async def _drain_stderr(stream: asyncio.StreamReader) -> None:
        while True:
            try:
                line = await stream.readline()
            except (ValueError, asyncio.LimitOverrunError):
                continue
            if not line:
                return
            match = SAFE_STDERR_RE.fullmatch(line.decode("utf-8", "replace").strip())
            if match:
                method, origin, path, kind = match.groups()
                log.warning("[request-policy] denied %s %s%s %s", method, origin, DIGITS_RE.sub("####", path), kind)

    async def _send(self, message: dict) -> None:
        self.proc.stdin.write(json.dumps(message).encode() + b"\n")
        await self.proc.stdin.drain()

    async def _rpc(self, method: str, params: dict) -> dict:
        self._next_id += 1
        request_id = self._next_id
        await self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                raise BridgeError("unavailable")
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict) or type(message.get("id")) is not int or message["id"] != request_id:
                continue
            if "error" in message or not isinstance(message.get("result"), dict):
                raise BridgeError("mcp_error")
            return message["result"]

    async def call_tool(self, name: str, arguments: dict) -> dict:
        try:
            if self.proc is None or self.proc.returncode is not None:
                await asyncio.wait_for(self._start(), self.timeout)
            result = await asyncio.wait_for(self._rpc("tools/call", {"name": name, "arguments": arguments}),
                                            self.timeout)
        except (TimeoutError, BridgeError, OSError, ValueError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError) as exc:
            await self.close()
            raise BridgeError(exc.code if isinstance(exc, BridgeError) else
                              "timeout" if isinstance(exc, TimeoutError) else "unavailable") from None
        if result.get("isError"):
            raise BridgeError("auth_failed" if _mentions_auth(result) else "tool_error")
        content = result.get("structuredContent")
        if not isinstance(content, dict):
            raise BridgeError("bad_result")
        return project(name, content)

    async def close(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        if proc.stdin is not None:
            proc.stdin.close()
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except TimeoutError:
            log.error("MCP process did not exit after SIGKILL")
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            self._stderr_task = None


def _mentions_auth(result: dict) -> bool:
    content = result.get("content")
    texts = [c.get("text", "") for c in content if isinstance(c, dict)] if isinstance(content, list) else []
    lowered = " ".join(t for t in texts if isinstance(t, str)).lower()
    return any(hint in lowered for hint in AUTH_HINTS)


def project(tool: str, content: dict) -> dict:
    key, fields = PROJECTIONS[tool]
    rows = content.get(key)
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise BridgeError("bad_result")
    scalar = (str, int, float, bool, type(None))
    broker = content.get("brokerId")
    return {"brokerId": broker if isinstance(broker, str) else None,
            key: [{f: r[f] for f in fields if f in r and isinstance(r[f], scalar)} for r in rows]}


def validate_request(broker: str, request) -> tuple[str, dict]:
    if not isinstance(request, dict) or set(request) != {"tool", "args"} or not isinstance(request["args"], dict):
        raise BridgeError("bad_request")
    tool, args = request["tool"], request["args"]
    if tool not in TOOLS:
        raise BridgeError("tool_not_allowed")
    if not set(args) <= TOOLS[tool]:
        raise BridgeError("bad_request")
    if "accountNumber" in args:
        account = args["accountNumber"]
        if not isinstance(account, str) or not ACCOUNT_RE.fullmatch(account) or \
                sum(c.isdigit() for c in account) < 6:
            raise BridgeError("bad_request")
    return tool, {"brokerId": broker, **args}


class Bridge:
    def __init__(self, broker: str, mcp: McpStdio):
        if broker not in BROKERS:
            raise ValueError(f"unsupported broker {broker}")
        self.broker, self.mcp = broker, mcp
        self._lock = asyncio.Lock()

    async def respond(self, line: bytes) -> dict:
        try:
            tool, args = validate_request(self.broker, json.loads(line))
            async with self._lock:
                return {"ok": True, "result": await self.mcp.call_tool(tool, args)}
        except BridgeError as exc:
            return {"ok": False, "error": exc.code}
        except ValueError:
            return {"ok": False, "error": "bad_request"}

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await reader.readuntil(b"\n")
            response = await self.respond(line)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            response = {"ok": False, "error": "bad_request"}
        writer.write(json.dumps(response).encode() + b"\n")
        try:
            await writer.drain()
        finally:
            writer.close()


async def bridge_call(socket_path: str, tool: str, args: dict, timeout: float) -> dict:
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(socket_path, limit=LINE_LIMIT), timeout)
    except (OSError, TimeoutError):
        raise ProviderError("bridge_unavailable") from None
    try:
        writer.write(json.dumps({"tool": tool, "args": args}).encode() + b"\n")
        await writer.drain()
        line = await asyncio.wait_for(reader.readuntil(b"\n"), timeout)
    except TimeoutError:
        raise ProviderTimeout("bridge_timeout") from None
    except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        raise ProviderError("bridge_unavailable") from None
    finally:
        writer.close()
    try:
        response = json.loads(line)
    except ValueError:
        raise ParseError("bridge_bad_response") from None
    if not isinstance(response, dict):
        raise ParseError("bridge_bad_response")
    if response.get("ok") is not True:
        error = response.get("error")
        code = error if error in ERROR_CODES else "unexpected"
        if code == "timeout":
            raise ProviderTimeout("bridge_timeout")
        if code == "auth_failed":
            raise AuthError("bridge_auth_failed")
        raise ProviderError(f"bridge_{code}")
    if not isinstance(response.get("result"), dict):
        raise ParseError("bridge_bad_response")
    return response["result"]


def mcp_environment(broker: str, settings: dict) -> dict[str, str]:
    bridge = settings.get("bridge")
    if not isinstance(bridge, dict):
        raise ConfigError("bridge config needs [bridge]")
    for key in ("mcp_dir", "data_dir", "policy", "proxy", "proxy_ca"):
        if not isinstance(bridge.get(key), str) or not bridge[key]:
            raise ConfigError(f"[bridge].{key} is required")
    mode = bridge.get("auth_mode", "credentials")
    if mode != "credentials" and (broker != "shinhansec" or mode != "manual_session"):
        raise ConfigError("unsupported [bridge].auth_mode for this broker")
    prefix = BROKERS[broker]
    env = {k: os.environ[k] for k in PASSTHROUGH_ENV if k in os.environ}
    env.update({
        "HOME": bridge["data_dir"],
        "STOCK_MCP_DATA_DIR": bridge["data_dir"],
        "BROWSER_HEADLESS": "true",
        "STOCK_MCP_REQUEST_POLICY": bridge["policy"],
        "STOCK_MCP_EGRESS_PROXY": bridge["proxy"],
        "STOCK_MCP_PROXY_CA": bridge["proxy_ca"],
        f"{prefix}_AUTH_MODE": mode,
    })
    if mode == "manual_session":
        env["DOTENV_CONFIG_PATH"] = os.devnull
        return env
    creds = settings.get("credentials")
    if not isinstance(creds, dict) or not creds.get("user_id") or not creds.get("password"):
        raise ConfigError("[credentials] user_id and password are required")
    env.update({f"{prefix}_USER_ID": str(creds["user_id"]), f"{prefix}_USER_PASSWORD": str(creds["password"])})
    if broker == "shinhansec" and creds.get("account_password"):
        env["SHINHANSEC_ACCOUNT_PASSWORD"] = str(creds["account_password"])
    return env


async def serve(broker: str, socket_path: Path, config: Path, timeout: float) -> None:
    settings = read_private_toml(config)
    env = mcp_environment(broker, settings)
    mcp_dir = settings["bridge"]["mcp_dir"]
    mcp = McpStdio(["node", str(Path(mcp_dir) / "dist" / "index.js")], env, settings["bridge"]["data_dir"], timeout)
    bridge = Bridge(broker, mcp)
    if socket_path.exists() or socket_path.is_symlink():
        socket_path.unlink()
    old_umask = os.umask(0o117)
    try:
        server = await asyncio.start_unix_server(bridge.handle, path=str(socket_path), limit=REQUEST_LIMIT)
    finally:
        os.umask(old_umask)
    log.info("bridge for %s listening", broker)
    async with server:
        try:
            await server.serve_forever()
        finally:
            await mcp.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pem-mcp-bridge")
    parser.add_argument("--broker", choices=sorted(BROKERS), required=True)
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=120.0)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(serve(args.broker, args.socket, args.config, args.timeout))
    except ConfigError as exc:
        print(f"bridge config error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
