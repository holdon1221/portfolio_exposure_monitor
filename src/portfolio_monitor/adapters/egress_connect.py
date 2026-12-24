from __future__ import annotations

import argparse
import asyncio
import base64
import hmac
import logging
import os
import re
import signal
import sys

log = logging.getLogger("portfolio_monitor.egress_connect")

DEFAULT_HOSTS = ("www.okx.com", "my.okx.com", "app.okx.com", "openapi.tossinvest.com", "api.kiwoom.com",
                 "api.upbit.com", "www.sec.gov", "opendart.fss.or.kr", "apis.data.go.kr",
                 "www.federalreserve.gov")
HOST_RE = re.compile(r"([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
REQUEST_RE = re.compile(rb"CONNECT ([a-z0-9.-]{1,253}):(\d{1,5}) HTTP/1\.[01]")
MAX_HEAD = 8192
CONNECT_TIMEOUT = 10.0
IDLE_TIMEOUT = 300.0
MAX_CLIENTS = 64
TOKEN_ENV = "PEM_PROXY_TOKEN"
MIN_TOKEN = 32


class ConnectProxy:
    def __init__(self, hosts, port: int = 443, connector=asyncio.open_connection, token: str | None = None):
        hosts = tuple(hosts)
        if not hosts or any(not HOST_RE.fullmatch(h) for h in hosts):
            raise ValueError("allowed hosts must be lowercase DNS names")
        self.allowed = frozenset((h, port) for h in hosts)
        self.connector = connector
        self.token = token
        self.active = 0

    async def _reply(self, writer: asyncio.StreamWriter, status: str) -> None:
        writer.write(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
        await asyncio.wait_for(writer.drain(), CONNECT_TIMEOUT)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.active >= MAX_CLIENTS:
            try:
                await self._reply(writer, "503 Service Unavailable")
            except (OSError, TimeoutError):
                pass
            writer.close()
            return
        self.active += 1
        try:
            await self._serve(reader, writer)
        finally:
            self.active -= 1

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream = None
        try:
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), CONNECT_TIMEOUT)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
                await self._reply(writer, "400 Bad Request")
                return
            match = REQUEST_RE.fullmatch(head.split(b"\r\n", 1)[0])
            if match is None:
                await self._reply(writer, "405 Method Not Allowed")
                return
            if self.token is not None and not self._authorized(head):
                await self._reply(writer, "407 Proxy Authentication Required\r\nProxy-Authenticate: Basic")
                return
            target = (match.group(1).decode(), int(match.group(2)))
            if target not in self.allowed:
                log.warning("egress denied: %s:%s", *target)
                await self._reply(writer, "403 Forbidden")
                return
            try:
                upstream = await asyncio.wait_for(self.connector(*target), CONNECT_TIMEOUT)
            except (OSError, TimeoutError):
                await self._reply(writer, "502 Bad Gateway")
                return
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await asyncio.wait_for(writer.drain(), CONNECT_TIMEOUT)
            await asyncio.gather(self._pipe(reader, upstream[1]), self._pipe(upstream[0], writer))
        except (OSError, TimeoutError):
            pass
        finally:
            writers = [writer] + ([upstream[1]] if upstream else [])
            for w in writers:
                w.close()
            for w in writers:
                try:
                    await asyncio.wait_for(w.wait_closed(), CONNECT_TIMEOUT)
                except (OSError, TimeoutError, AttributeError, asyncio.CancelledError):
                    if getattr(w, "transport", None) is not None:
                        w.transport.abort()

    def _authorized(self, head: bytes) -> bool:
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.strip().lower() != b"proxy-authorization":
                continue
            scheme, _, encoded = value.strip().partition(b" ")
            if scheme.lower() != b"basic":
                return False
            try:
                credential = base64.b64decode(encoded.strip(), validate=True)
            except ValueError:
                return False
            supplied = credential.partition(b":")[2]
            return hmac.compare_digest(supplied, self.token.encode())
        return False

    async def _pipe(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                chunk = await asyncio.wait_for(reader.read(65536), IDLE_TIMEOUT)
                if not chunk:
                    break
                writer.write(chunk)
                await asyncio.wait_for(writer.drain(), IDLE_TIMEOUT)
        except (OSError, TimeoutError):
            pass
        finally:
            if writer.can_write_eof():
                try:
                    writer.write_eof()
                except OSError:
                    pass


def firewall_ok(ruleset: dict, user: str, uid: int, port: int) -> bool:
    items = ruleset.get("nftables", [])
    chain = next((i["chain"] for i in items if "chain" in i and i["chain"].get("table") == "pem"
                  and i["chain"].get("name") == "out"), None)
    if chain is None or chain.get("type") != "filter" or chain.get("hook") != "output":
        return False
    allowed = False
    for item in items:
        rule = item.get("rule")
        if not rule or rule.get("chain") != "out" or rule.get("table") != "pem":
            continue
        matches, verdicts = {}, []
        for expr in rule.get("expr", []):
            if "match" in expr and expr["match"].get("op") in ("==", "in"):
                left = expr["match"]["left"]
                ct = "ct/" + left["ct"]["key"] if "ct" in left else None
                key = left.get("meta", {}).get("key") or ct or "/".join(
                    str(v) for v in (left.get("payload", {}).get("protocol"), left.get("payload", {}).get("field")))
                matches[key] = expr["match"]["right"]
            elif any(k in expr for k in ("accept", "drop", "jump", "goto", "return", "reject")):
                verdicts.append(next(iter(expr)))
            else:
                matches["?"] = expr
        target = matches.get("skuid")
        listed = target.get("set") if isinstance(target, dict) else target if isinstance(target, list) else None
        ours = target is not None and (target in (user, uid) or (listed is not None and any(
            v in (user, uid) for v in listed)))
        other = target is not None and not ours and (isinstance(target, int) or (
            isinstance(target, str) and not target.startswith("@")))
        if ours and matches == {"skuid": matches["skuid"], "oif": "lo", "tcp/dport": port} \
                and verdicts == ["accept"] and not allowed:
            allowed = True
            continue
        if ours and matches == {"skuid": matches["skuid"]} and verdicts == ["drop"]:
            return allowed
        if any(v in ("accept", "jump", "goto", "return") for v in verdicts) and not other:
            return False
    return False


def check_firewall(user: str, port: int) -> int:
    import json
    import pwd
    import subprocess
    try:
        uid = pwd.getpwnam(user).pw_uid
        output = subprocess.run(["nft", "-j", "list", "chain", "inet", "pem", "out"], check=True,
                                capture_output=True, timeout=10).stdout
        ok = firewall_ok(json.loads(output), user, uid, port)
    except (KeyError, OSError, subprocess.SubprocessError, ValueError):
        ok = False
    if not ok:
        print(f"nftables chain inet pem out does not restrict {user} to 127.0.0.1:{port}", file=sys.stderr)
    return 0 if ok else 1


async def serve(host: str, port: int, hosts, token: str) -> None:
    proxy = ConnectProxy(hosts, token=token)
    server = await asyncio.start_server(proxy.handle, host, port, limit=MAX_HEAD)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    log.info("egress proxy on %s:%s for %d hosts", host, port, len(proxy.allowed))
    async with server:
        await stop.wait()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pem-egress-connect")
    parser.add_argument("--listen", default="127.0.0.1:3128")
    parser.add_argument("--allow", default=",".join(DEFAULT_HOSTS))
    parser.add_argument("--check-firewall", metavar="USER")
    parser.add_argument("--container", action="store_true")
    args = parser.parse_args(argv)
    if args.check_firewall:
        return check_firewall(args.check_firewall, int(args.listen.rpartition(":")[2]))
    host, _, port = args.listen.rpartition(":")
    if host not in (("0.0.0.0",) if args.container else ("127.0.0.1", "::1")) or not port.isdigit():
        print("--listen must be a loopback address with a port (0.0.0.0 with --container)", file=sys.stderr)
        return 2
    hosts = [h.strip() for h in args.allow.split(",") if h.strip()]
    token = os.environ.get(TOKEN_ENV, "")
    if len(token) < MIN_TOKEN or not token.isascii() or not token.isprintable() or ":" in token:
        print(f"{TOKEN_ENV} must hold a printable ASCII token of at least {MIN_TOKEN} characters", file=sys.stderr)
        return 2
    try:
        ConnectProxy(hosts, token=token)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(serve(host, int(port), hosts, token))
    return 0


if __name__ == "__main__":
    sys.exit(main())
