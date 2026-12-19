from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from mitmproxy import ctx, http

METHODS = frozenset({"GET", "POST", "HEAD"})
log = logging.getLogger(__name__)


class PolicyError(ValueError):
    pass


@dataclass(frozen=True)
class Rule:
    host: str
    port: int
    methods: frozenset[str]
    paths: frozenset[str]
    prefixes: tuple[str, ...]


def _clean_path(path: str) -> bool:
    lowered = path.lower()
    return (path.startswith("/") and "%2e" not in lowered and "%2f" not in lowered and "%5c" not in lowered
            and "\\" not in path and not any(seg in (".", "..") for seg in path.split("/")))


def parse_policy(text: str) -> tuple[Rule, ...]:
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("rules"), list) or not data["rules"]:
        raise PolicyError("rules must be a non-empty array")
    rules = []
    for raw in data["rules"]:
        if not isinstance(raw, dict):
            raise PolicyError("rule must be an object")
        origin = raw.get("origin")
        parts = urlsplit(origin) if isinstance(origin, str) else None
        if (parts is None or parts.scheme != "https" or not parts.hostname or parts.username or parts.password
                or parts.path or parts.query or parts.fragment or f"https://{parts.netloc}" != origin):
            raise PolicyError(f"origin must be an https origin: {origin!r}")
        methods, paths, prefixes = raw.get("methods"), raw.get("paths", []), raw.get("prefixes", [])
        if not isinstance(methods, list) or not methods or not set(methods) <= METHODS:
            raise PolicyError("methods must be a non-empty subset of GET, POST, HEAD")
        if not isinstance(paths, list) or not isinstance(prefixes, list) or not paths + prefixes:
            raise PolicyError("paths and prefixes must be arrays and not both empty")
        if not all(isinstance(p, str) and _clean_path(p) for p in paths + prefixes):
            raise PolicyError("paths and prefixes must be clean absolute paths")
        if not all(p.endswith("/") for p in prefixes):
            raise PolicyError("prefixes must end with /")
        rules.append(Rule(parts.hostname, parts.port or 443, frozenset(methods), frozenset(paths), tuple(prefixes)))
    return tuple(rules)


def host_allowed(rules: tuple[Rule, ...] | None, host: str, port: int) -> bool:
    return bool(rules) and any(r.host == host and r.port == port for r in rules)


def request_allowed(rules: tuple[Rule, ...] | None, method: str, scheme: str, host: str, port: int,
                    path: str) -> bool:
    if not rules or scheme != "https" or not _clean_path(path):
        return False
    return any(
        r.host == host and r.port == port and method.upper() in r.methods
        and (path in r.paths or any(path.startswith(p) for p in r.prefixes))
        for r in rules
    )


class EgressPolicy:
    def __init__(self, rules: tuple[Rule, ...] | None = None):
        self.rules = rules

    def load(self, loader) -> None:
        loader.add_option("egress_policy", str, "", "Path to the request policy JSON file.")

    def configure(self, updated) -> None:
        if "egress_policy" in updated:
            path = ctx.options.egress_policy
            if not path:
                raise PolicyError("egress_policy option is required")
            self.rules = parse_policy(Path(path).read_text(encoding="utf-8"))

    def _deny(self, flow: http.HTTPFlow, what: str) -> None:
        try:
            what = f"{what} {flow.request.method} {flow.request.scheme}://{flow.request.host}:{flow.request.port}" \
                   f"{urlsplit(flow.request.path).path}"
        except Exception:
            what = f"{what} unparsable"
        log.warning("egress denied %s", what)
        flow.response = http.Response.make(403, b"blocked by egress policy", {"content-type": "text/plain"})

    def http_connect(self, flow: http.HTTPFlow) -> None:
        try:
            ok = host_allowed(self.rules, flow.request.host, flow.request.port)
        except Exception:
            ok = False
        if not ok:
            self._deny(flow, "CONNECT")

    def requestheaders(self, flow: http.HTTPFlow) -> None:
        try:
            req = flow.request
            ok = "upgrade" not in req.headers and request_allowed(
                self.rules, req.method, req.scheme, req.host, req.port, urlsplit(req.path).path)
        except Exception:
            ok = False
        if not ok:
            self._deny(flow, "request")

    def websocket_start(self, flow: http.HTTPFlow) -> None:
        flow.kill()

    def tcp_start(self, flow) -> None:
        flow.kill()

    def udp_start(self, flow) -> None:
        flow.kill()


addons = [EgressPolicy()]
