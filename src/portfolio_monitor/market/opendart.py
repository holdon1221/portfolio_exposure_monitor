from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import httpx

from portfolio_monitor.adapters.common import AuthError, ParseError, ProviderError, RateLimitError, ReadOnlyClient, \
    Spacing, provider_code
from portfolio_monitor.config import ConfigError, read_private
from portfolio_monitor.etf.sec import SecError, _safe_xml

ORIGIN = "https://opendart.fss.or.kr"
CORP_CODES = "/api/corpCode.xml"
COMPANY = "/api/company.json"
KEY_RE = re.compile(r"[0-9A-Za-z]{40}")
KEY_PARAM_RE = re.compile(r"(crtfc_key=)[^&\s\"']+")
CORP_RE = re.compile(r"\d{8}")
SYMBOL_RE = re.compile(r"[0-9A-Z]{6}")
INDUSTRY_RE = re.compile(r"\d{2,5}")
AUTH_CODES = frozenset({"010", "011", "012", "901"})
MAX_ARCHIVE = 32 * 1024 * 1024
MAX_XML = 128 * 1024 * 1024
MAX_COMPANY = 64 * 1024
MIN_LISTED = 1000
MIN_INTERVAL = 0.3
CORP_CODES_TIMEOUT = 1200


def _redact(record: logging.LogRecord) -> bool:
    message = record.getMessage()
    if "crtfc_key=" in message:
        record.msg, record.args = KEY_PARAM_RE.sub(r"\1[redacted]", message), None
    return True


def load_key(secrets: dict) -> str | None:
    section = secrets.get("opendart")
    if section is None:
        return None
    path = section.get("api_key_file") if isinstance(section, dict) else None
    if not isinstance(path, str) or not path:
        raise ConfigError("secrets [opendart] needs api_key_file")
    try:
        key = read_private(Path(path).expanduser(), "OpenDART key").decode("ascii", "replace").strip()
    except (ConfigError, OSError, RuntimeError, ValueError):
        raise ConfigError("the OpenDART key file must be a readable regular file of this user with mode 600") from None
    if not KEY_RE.fullmatch(key):
        raise ConfigError("the OpenDART key file must hold one 40-character key")
    return key


def _check(status) -> None:
    if status == "020":
        raise RateLimitError("opendart_020")
    if status in AUTH_CODES:
        raise AuthError(f"opendart_{status}")
    if status != "000":
        raise ProviderError(provider_code("opendart", status))


def parse_corp_codes(body: bytes) -> dict[str, str]:
    found: dict[str, str | None] = {}
    try:
        if not body.startswith(b"PK"):
            _check(_safe_xml(body).findtext("status"))
            raise ParseError("corp_codes_shape")
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            members = archive.infolist()
            if len(members) != 1 or members[0].file_size > MAX_XML:
                raise ParseError("corp_codes_shape")
            document = archive.read(members[0])
        if b"<!DOCTYPE" in document:
            raise ParseError("corp_codes_shape")
        for _, row in ET.iterparse(io.BytesIO(document)):
            if row.tag != "list":
                continue
            symbol, corp = ((row.findtext(field) or "").strip() for field in ("stock_code", "corp_code"))
            if SYMBOL_RE.fullmatch(symbol) and CORP_RE.fullmatch(corp):
                found[symbol] = corp if found.setdefault(symbol, corp) == corp else None
            row.clear()
    except (SecError, ET.ParseError, zipfile.BadZipFile):
        raise ParseError("corp_codes_shape") from None
    if len(found) < MIN_LISTED:
        raise ParseError("corp_codes_short")
    return {symbol: corp for symbol, corp in found.items() if corp}


class OpenDartClient:
    def __init__(self, key: str, transport: httpx.AsyncBaseTransport | None = None):
        self._key = key
        self.http = ReadOnlyClient(ORIGIN, {("GET", CORP_CODES, None), ("GET", COMPANY, None)}, (ORIGIN,),
                                   timeout=60, transport=transport)
        self.spacing = Spacing(MIN_INTERVAL)
        logging.getLogger("httpx").addFilter(_redact)

    async def _get(self, path: str, max_bytes: int, **params) -> bytes:
        await self.spacing.wait()
        try:
            return await self.http.get_limited(path, max_bytes, params={"crtfc_key": self._key, **params})
        except httpx.HTTPError as exc:
            raise ProviderError(f"transport_{type(exc).__name__}") from None

    async def corp_codes(self) -> dict[str, str]:
        try:
            async with asyncio.timeout(CORP_CODES_TIMEOUT):
                body = await self._get(CORP_CODES, MAX_ARCHIVE)
        except TimeoutError:
            raise ProviderError("corp_codes_timeout") from None
        return await asyncio.to_thread(parse_corp_codes, body)

    async def industry(self, corp_code: str, symbol: str) -> str | None:
        try:
            data = json.loads(await self._get(COMPANY, MAX_COMPANY, corp_code=corp_code))
        except ValueError:
            raise ParseError("invalid_json") from None
        if not isinstance(data, dict):
            raise ParseError("company_shape")
        if data.get("status") == "013":
            return None
        _check(data.get("status"))
        if data.get("corp_code") != corp_code or data.get("stock_code") != symbol:
            return None
        code = data.get("induty_code")
        return code if isinstance(code, str) and INDUSTRY_RE.fullmatch(code) else None

    async def aclose(self) -> None:
        await self.http.aclose()
