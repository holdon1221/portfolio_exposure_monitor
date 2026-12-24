from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from portfolio_monitor.adapters.common import AuthError, ParseError, ProviderError, RateLimitError, ReadOnlyClient, \
    Spacing, provider_code
from portfolio_monitor.config import ConfigError, read_private

ORIGIN = "https://apis.data.go.kr"
ETF_PRICES = "/1160100/GetSecuritiesProductInfoService_V3/getETFPriceInfo_V3"
KEY_FILE = "data_go_kr_api_key"
KEY_RE = re.compile(r"[0-9A-Za-z+/=_-]{40,200}")
KEY_PARAM_RE = re.compile(r"(serviceKey=)[^&\s\"']+")
SYMBOL_RE = re.compile(r"[0-9][0-9A-Z]{5}")
DATE_RE = re.compile(r"20\d{6}")
AUTH_CODES = frozenset({"20", "30", "31", "32"})
LIMIT_CODES = frozenset({"22", "23"})
MAX_BODY = 8 * 1024 * 1024
MAX_NAME = 100
MIN_LISTED = 1000
MAX_AGE = timedelta(days=14)
PAGE = 1000
MAX_PAGES = 5
MIN_INTERVAL = 0.5
TOTAL_TIMEOUT = 180


def _redact(record: logging.LogRecord) -> bool:
    message = record.getMessage()
    if "serviceKey=" in message:
        record.msg, record.args = KEY_PARAM_RE.sub(r"\1[redacted]", message), None
    return True


def load_key(folder: Path) -> str | None:
    path = folder / KEY_FILE
    if not path.exists() and not path.is_symlink():
        return None
    try:
        key = read_private(path, "data.go.kr key").decode("ascii", "replace").strip()
    except (ConfigError, OSError):
        raise ConfigError("the data.go.kr key file must be a readable regular file of this user with mode 600") from None
    if not KEY_RE.fullmatch(key):
        raise ConfigError("the data.go.kr key file must hold one decoded service key")
    return key


def _check(code) -> None:
    code = str(code)
    if code in LIMIT_CODES:
        raise RateLimitError(f"data_go_kr_{code}")
    if code in AUTH_CODES:
        raise AuthError(f"data_go_kr_{code}")
    if code != "00":
        raise ProviderError(provider_code("data_go_kr", code))


def parse_page(body: bytes) -> tuple[int, list[dict]]:
    try:
        data = json.loads(body)
        if "OpenAPI_ServiceResponse" in data:
            _check(data["OpenAPI_ServiceResponse"]["cmmMsgHeader"]["returnReasonCode"])
        data = data["response"]
        _check(data["header"]["resultCode"])
        total, items = int(data["body"]["totalCount"]), data["body"]["items"]
        items = items["item"] if items else []
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        raise ParseError("etf_index_shape") from None
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise ParseError("etf_index_shape")
    return total, items


class EtfIndexClient:
    def __init__(self, key: str, transport: httpx.AsyncBaseTransport | None = None):
        self._key = key
        self.http = ReadOnlyClient(ORIGIN, {("GET", ETF_PRICES, None)}, (ORIGIN,), timeout=60, transport=transport)
        self.spacing = Spacing(MIN_INTERVAL)
        logging.getLogger("httpx").addFilter(_redact)

    async def _page(self, **params) -> tuple[int, list[dict]]:
        await self.spacing.wait()
        try:
            return parse_page(await self.http.get_limited(ETF_PRICES, MAX_BODY, params={
                "serviceKey": self._key, "resultType": "json", **params}))
        except httpx.HTTPError as exc:
            raise ProviderError(f"transport_{type(exc).__name__}") from None

    async def index_names(self, now: datetime) -> dict[str, tuple[str, str]]:
        try:
            async with asyncio.timeout(TOTAL_TIMEOUT):
                return await self._read(now)
        except TimeoutError:
            raise ProviderError("etf_index_timeout") from None

    async def _read(self, now: datetime) -> dict[str, tuple[str, str]]:
        _, newest = await self._page(numOfRows=1, pageNo=1, beginBasDt=f"{now - MAX_AGE:%Y%m%d}")
        day = newest[0].get("basDt") if newest else None
        if not isinstance(day, str) or not DATE_RE.fullmatch(day) \
                or not f"{now - MAX_AGE:%Y%m%d}" <= day <= f"{now + timedelta(days=1):%Y%m%d}":
            raise ParseError("etf_index_date")
        found: dict[str, tuple[str, str]] = {}
        total, seen = 1, set()
        for page in range(1, MAX_PAGES + 1):
            total, items = await self._page(numOfRows=PAGE, pageNo=page, basDt=day)
            for item in items:
                symbol, texts = item.get("srtnCd"), (item.get("itmsNm"), item.get("bssIdxIdxNm"))
                seen.add(str(symbol))
                if item.get("basDt") == day and isinstance(symbol, str) and SYMBOL_RE.fullmatch(symbol) \
                        and all(isinstance(t, str) and 0 < len(t.strip()) <= MAX_NAME and t.isprintable() for t in texts):
                    found[symbol] = tuple(" ".join(t.split()) for t in texts)
            if not items or len(seen) >= total:
                break
        if len(seen) < total or len(found) < MIN_LISTED:
            raise ParseError("etf_index_short")
        return found

    async def aclose(self) -> None:
        await self.http.aclose()
