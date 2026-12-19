from __future__ import annotations

import argparse
import asyncio
import logging
import re
import signal
import sys

log = logging.getLogger("portfolio_monitor.egress_connect")

DEFAULT_HOSTS = ("www.okx.com", "my.okx.com", "app.okx.com", "openapi.tossinvest.com", "api.kiwoom.com",
                 "api.upbit.com", "www.sec.gov")
HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+")
REQUEST_RE = re.compile(rb"CONNECT ([a-z0-9.-]{1,253}):(\d{1,5}) HTTP/1\.[01]")
MAX_HEAD = 8192
CONNECT_TIMEOUT = 10.0
IDLE_TIMEOUT = 300.0
MAX_CLIENTS = 64


class ConnectProxy:
    def __init__(self, hosts, port: int = 443, connector=asyncio.open_connection):
        hosts = tuple(hosts)
        if not hosts or any(not HOST_RE.fullmatch(h) or h.rsplit(".", 1)[-1].isdigit() for h in hosts):
            raise ValueError("allowed hosts must be lowercase DNS names")
        self.allowed = frozenset((h, port) for h in hosts)
        self.connector = connector
        self.active = 0

    async def _reply(self, writer: asyncio.StreamWriter, status: str) -> None:
        writer.write(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
        await asyncio.wait_for(writer.drain(), CONNECT_TIMEOUT)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream = None
        if self.active >= MAX_CLIENTS:
            try:
                await self._reply(writer, "503 Service Unavailable")
            except (OSError, TimeoutError):
                pass
            writer.close()
            return
        self.active += 1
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
            self.active -= 1
            for w in ([writer] + ([upstream[1]] if upstream else [])):
                w.close()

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


async def serve(host: str, port: int, hosts) -> None:
    proxy = ConnectProxy(hosts)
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
    args = parser.parse_args(argv)
    host, _, port = args.listen.rpartition(":")
    if host not in ("127.0.0.1", "::1") or not port.isdigit():
        print("--listen must be a loopback address with a port", file=sys.stderr)
        return 2
    hosts = [h.strip() for h in args.allow.split(",") if h.strip()]
    try:
        ConnectProxy(hosts)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(serve(host, int(port), hosts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
