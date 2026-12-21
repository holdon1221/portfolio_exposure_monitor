from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum


class FetchStatus(StrEnum):
    OK = "ok"
    FAILED = "failed"
    AUTH_FAILED = "auth_failed"
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    PARSE_FAILED = "parse_failed"
    SKIPPED_INFLIGHT = "skipped_inflight"


class NavQuality(StrEnum):
    EXACT = "exact"
    PROXY = "proxy"
    INDETERMINATE = "indeterminate"


class CashQuality(StrEnum):
    EXACT = "exact"
    PROXY = "proxy"
    MISSING = "missing"


@dataclass(frozen=True)
class InstrumentKey:
    kind: str
    venue: str
    symbol: str

    def legacy_scraped_fund(self) -> InstrumentKey | None:
        if self.kind == "fund" and self.venue == "SCRAPED":
            return InstrumentKey("fund", "KR", self.symbol)
        return None


@dataclass(frozen=True)
class Position:
    position_key: str
    instrument: InstrumentKey
    quantity: Decimal
    currency: str | None = None
    price: Decimal | None = None
    market_value: Decimal | None = None
    notional: Decimal | None = None
    margin: Decimal | None = None
    upnl: Decimal | None = None
    extra: dict = field(default_factory=dict)


@dataclass(frozen=True)
class RawResponse:
    endpoint: str
    payload: object


@dataclass
class AccountFetch:
    account_id: str
    status: FetchStatus
    requested_at: datetime
    received_at: datetime | None = None
    source_at: datetime | None = None
    cash: dict[str, Decimal] = field(default_factory=dict)
    cash_quality: CashQuality = CashQuality.MISSING
    unsettled: dict[str, Decimal] | None = None
    liabilities: dict[str, Decimal] = field(default_factory=dict)
    equity_reported: dict[str, Decimal] | None = None
    nav_quality: NavQuality = NavQuality.INDETERMINATE
    positions: list[Position] = field(default_factory=list)
    raw: list[RawResponse] = field(default_factory=list)
    detail: dict = field(default_factory=dict)
    error_code: str | None = None

    @property
    def observed_at(self) -> datetime | None:
        return self.source_at or self.received_at


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("naive datetime is not allowed")
    return value


def iso(value: datetime) -> str:
    _aware(value)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_iso(value: str) -> datetime:
    return _aware(datetime.fromisoformat(value.replace("Z", "+00:00"))).astimezone(timezone.utc)


def minute_floor(value: datetime) -> datetime:
    return _aware(value).astimezone(timezone.utc).replace(second=0, microsecond=0)


def next_minute(value: datetime) -> datetime:
    return minute_floor(value) + timedelta(minutes=1)


def _encode(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return iso(value)
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


def dumps(value) -> str:
    return json.dumps(value, default=_encode, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def decimal_map(value: str | None) -> dict[str, Decimal] | None:
    if value is None:
        return None
    return {k: Decimal(v) for k, v in json.loads(value).items()}


DEFAULT_FIAT = ("KRW", "USD", "EUR", "JPY", "GBP", "CHF", "CNY", "HKD", "AUD", "CAD", "SGD", "NZD", "BRL", "TRY", "AED",
                "PLN", "ZAR", "MXN", "ARS", "IDR", "VND", "PHP", "THB", "INR", "CZK", "RON", "HUF", "SEK", "NOK", "DKK",
                "UAH")
CURRENCIES: dict = {"fiat": frozenset(DEFAULT_FIAT), "aliases": {}}


def configure_currencies(fiat: tuple[str, ...], aliases: dict[str, str]) -> None:
    CURRENCIES["fiat"] = frozenset(fiat)
    CURRENCIES["aliases"] = dict(aliases)


def currency_config_digest() -> str:
    config = [sorted(CURRENCIES["fiat"]), sorted(CURRENCIES["aliases"].items())]
    return hashlib.sha256(json.dumps(config).encode()).hexdigest()


def fiat_code(code: str | None) -> str | None:
    if not code:
        return None
    iso = CURRENCIES["aliases"].get(code, code)
    return iso if iso in CURRENCIES["fiat"] else None
