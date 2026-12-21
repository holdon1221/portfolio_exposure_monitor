from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

import httpx

from portfolio_monitor.models import AccountFetch, FetchStatus, utc_now

CODE_RE = re.compile(r"[0-9]{1,8}")
VALUE_RE = re.compile(r"[A-Za-z0-9._:+-]{0,64}")
NUMBER_RE = re.compile(r"-?(0|[1-9][0-9]{0,29})(\.[0-9]{1,30})?([eE][-+]?[0-9]{1,3})?")
DROPPED = "[dropped]"


class ProviderError(Exception):
    status = FetchStatus.FAILED

    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class AuthError(ProviderError):
    status = FetchStatus.AUTH_FAILED


class RateLimitError(ProviderError):
    status = FetchStatus.RATE_LIMITED


class ParseError(ProviderError):
    status = FetchStatus.PARSE_FAILED


class ProviderTimeout(ProviderError):
    status = FetchStatus.TIMEOUT


def provider_code(prefix: str, raw) -> str:
    text = str(raw)
    return f"{prefix}_{text}" if CODE_RE.fullmatch(text) else f"{prefix}_unexpected"


def num(value, field: str = "value") -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ParseError("bad_number", field) from None
    if not result.is_finite():
        raise ParseError("bad_number", field)
    return result


def opt_num(value, field: str = "value") -> Decimal | None:
    if value is None or value == "":
        return None
    return num(value, field)


class Spacing:
    def __init__(self, min_interval: float):
        self.min_interval = min_interval
        self._next = 0.0

    async def wait(self) -> None:
        while True:
            now = time.monotonic()
            if now >= self._next:
                self._next = now + self.min_interval
                return
            await asyncio.sleep(self._next - now)


def raise_for_status(response: httpx.Response) -> None:
    if response.status_code == 429:
        raise RateLimitError("http_429")
    if response.status_code in (401, 403):
        raise AuthError(f"http_{response.status_code}")
    if response.status_code >= 400:
        raise ProviderError(f"http_{response.status_code}")


class ClientState:
    def __init__(self, intervals: dict[str, float]):
        self.token: str | None = None
        self.expires: datetime | None = None
        self.spacing = {group: Spacing(interval) for group, interval in intervals.items()}
        self._lock: asyncio.Lock | None = None
        self._loop = None

    def lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._lock, self._loop = asyncio.Lock(), loop
        return self._lock


_STATES: dict[tuple[str, str, str], ClientState] = {}


def client_state(provider: str, client_id: str, secret: str, intervals: dict[str, float]) -> ClientState:
    digest = hashlib.sha256(secret.encode()).hexdigest()
    return _STATES.setdefault((provider, client_id, digest), ClientState(intervals))


class ReadOnlyClient:
    def __init__(self, base_url: str, allow: Iterable[tuple[str, str, str | None]], origins: Iterable[str],
                 timeout: float = 30.0, transport: httpx.AsyncBaseTransport | None = None):
        parts = urlsplit(base_url)
        self.origin = f"{parts.scheme}://{parts.netloc}"
        if parts.scheme != "https" or self.origin not in set(origins) or parts.path not in ("", "/"):
            raise ValueError(f"base URL is not an allowed HTTPS origin: {base_url}")
        self.allow = frozenset(allow)
        self._client = httpx.AsyncClient(base_url=self.origin, timeout=timeout, transport=transport,
                                         follow_redirects=False)

    def check(self, method: str, path: str, api_id: str | None = None) -> None:
        method = method.upper()
        if (method, path, api_id) in self.allow:
            return
        if not any(isinstance(rule, re.Pattern) and m == method and a == api_id and rule.fullmatch(path)
                   for m, rule, a in self.allow):
            raise PermissionError(f"request not in read-only allowlist: {method.upper()} {path} {api_id or ''}".strip())

    def _build(self, method: str, path: str, params, headers, content, api_id) -> httpx.Request:
        self.check(method, path, api_id)
        if httpx.Headers(headers or {}).get("api-id") != api_id:
            raise PermissionError("api-id header does not match the allowlisted api_id")
        request = self._client.build_request(method.upper(), path, params=params, headers=headers, content=content)
        if f"{request.url.scheme}://{request.url.netloc.decode()}" != self.origin or request.url.path != path:
            raise PermissionError("request URL does not match the allowed origin and path")
        return request

    async def get_limited(self, path: str, max_bytes: int, *, params: dict | None = None,
                          headers: dict | None = None) -> bytes:
        headers = {**(headers or {}), "Accept-Encoding": "identity"}
        response = await self._client.send(self._build("GET", path, params, headers, None, None), stream=True)
        try:
            if response.is_redirect:
                raise ProviderError("redirect", f"unexpected redirect from {path}")
            raise_for_status(response)
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ProviderError("encoding", f"{path} sent a compressed body")
            chunks, size = [], 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise ProviderError("too_large", f"{path} exceeds {max_bytes} bytes")
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            await response.aclose()

    async def request(self, method: str, path: str, *, params: dict | None = None, headers: dict | None = None,
                      content: bytes | None = None, api_id: str | None = None,
                      check_status: bool = True) -> httpx.Response:
        request = self._build(method, path, params, headers, content, api_id)
        response = await self._client.send(request)
        if response.is_redirect:
            raise ProviderError("redirect", f"unexpected redirect from {path}")
        if check_status:
            raise_for_status(response)
        return response

    async def aclose(self) -> None:
        await self._client.aclose()


def prune(value, keep: frozenset[str], numeric: frozenset[str] = frozenset(), key: str | None = None):
    if isinstance(value, dict):
        return {k: prune(v, keep, numeric, k) for k, v in value.items() if k in keep}
    if isinstance(value, list):
        return [prune(v, keep, numeric, key) for v in value]
    if isinstance(value, str):
        pattern = NUMBER_RE if key in numeric else VALUE_RE
        if value and not pattern.fullmatch(value):
            return DROPPED
    return value


async def guarded_fetch(account_id: str, timeout: float, fetch: Callable[[datetime], Awaitable[AccountFetch]],
                        now: Callable[[], datetime] = utc_now) -> AccountFetch:
    requested_at = now()
    try:
        return await asyncio.wait_for(fetch(requested_at), timeout)
    except TimeoutError:
        status, code = FetchStatus.TIMEOUT, "timeout"
    except ProviderError as exc:
        status, code = exc.status, exc.code
    except httpx.TimeoutException:
        status, code = FetchStatus.TIMEOUT, "http_timeout"
    except httpx.TransportError as exc:
        status, code = FetchStatus.FAILED, f"transport_{type(exc).__name__}"
    except PermissionError:
        status, code = FetchStatus.FAILED, "allowlist_violation"
    except (LookupError, ValueError, TypeError, AttributeError, ArithmeticError) as exc:
        status, code = FetchStatus.PARSE_FAILED, f"parse_{type(exc).__name__}"
    return AccountFetch(account_id=account_id, status=status, requested_at=requested_at, error_code=code)


MAX_CONTRACT_VALUE = Decimal(10) ** 12
MIN_CONTRACT_VALUE = Decimal(10) ** -12


def valid_swap_spec(spec: dict | None) -> bool:
    if not spec or spec.get("ctType") not in ("linear", "inverse"):
        return False
    currency = spec.get("settleCcy" if spec["ctType"] == "linear" else "ctValCcy")
    if not (isinstance(currency, str) and currency):
        return False
    try:
        return all(MIN_CONTRACT_VALUE <= num(spec.get(k)) <= MAX_CONTRACT_VALUE for k in ("ctVal", "ctMult"))
    except ParseError:
        return False
