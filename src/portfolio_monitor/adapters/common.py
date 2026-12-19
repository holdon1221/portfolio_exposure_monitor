from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime

import httpx

from portfolio_monitor.models import AccountFetch, FetchStatus, utc_now

REDACTED = "[redacted]"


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


class Spacing:
    def __init__(self, min_interval: float):
        self.min_interval = min_interval
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            if self._next > now:
                await asyncio.sleep(self._next - now)
            self._next = max(now, self._next) + self.min_interval


class ReadOnlyClient:
    def __init__(self, base_url: str, allow: Iterable[tuple[str, str, str | None]], timeout: float = 30.0,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.allow = frozenset(allow)
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout, transport=transport,
                                         follow_redirects=False)

    def check(self, method: str, path: str, api_id: str | None = None) -> None:
        if (method.upper(), path, api_id) not in self.allow:
            raise PermissionError(f"request not in read-only allowlist: {method.upper()} {path} {api_id or ''}".strip())

    async def request(self, method: str, path: str, *, params: dict | None = None, headers: dict | None = None,
                      content: bytes | None = None, api_id: str | None = None) -> httpx.Response:
        self.check(method, path, api_id)
        response = await self._client.request(method.upper(), path, params=params, headers=headers, content=content)
        if response.is_redirect:
            raise ProviderError("redirect", f"unexpected redirect from {path}")
        if response.status_code == 429:
            raise RateLimitError("http_429")
        if response.status_code in (401, 403):
            raise AuthError(f"http_{response.status_code}")
        if response.status_code >= 400:
            raise ProviderError(f"http_{response.status_code}")
        return response

    async def aclose(self) -> None:
        await self._client.aclose()


def redact(value, keys: frozenset[str]):
    if isinstance(value, dict):
        return {k: REDACTED if k in keys else redact(v, keys) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, keys) for v in value]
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
    except (KeyError, ValueError, TypeError, ArithmeticError) as exc:
        status, code = FetchStatus.PARSE_FAILED, f"parse_{type(exc).__name__}"
    return AccountFetch(account_id=account_id, status=status, requested_at=requested_at, error_code=code)
