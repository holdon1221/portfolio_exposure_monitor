from __future__ import annotations

import os
import stat
import tomllib
import uuid
from dataclasses import dataclass, field
from pathlib import Path

PROVIDERS = {"okx", "toss", "kiwoom", "shinhan", "mirae"}
BASE_CURRENCIES = {"KRW", "USD"}


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class SchedulerSettings:
    cutoff_seconds: int = 50
    fetch_timeout_seconds: int = 40
    stale_after_seconds: int = 180
    drop_after_seconds: int = 86400
    late_window_seconds: int = 300


@dataclass(frozen=True)
class AccountConfig:
    id: str
    provider: str
    type: str
    label: str
    secret: str
    poll_seconds: int = 60
    enabled: bool = True
    parent: str | None = None
    nav_confirmed: bool = False
    timeout_seconds: int | None = None


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    secrets_file: Path
    base_currency: str = "KRW"
    scheduler: SchedulerSettings = field(default_factory=SchedulerSettings)
    accounts: tuple[AccountConfig, ...] = ()
    replica_dir: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "monitor.db"


def _account(raw: dict) -> AccountConfig:
    try:
        account = AccountConfig(**raw)
    except TypeError as exc:
        raise ConfigError(f"invalid account entry: {exc}") from None
    try:
        canonical = str(uuid.UUID(account.id))
    except ValueError:
        raise ConfigError(f"account id must be a UUID: {account.label}") from None
    if canonical != account.id:
        raise ConfigError(f"account id must be a lowercase hyphenated UUID: {account.label}")
    if account.provider not in PROVIDERS:
        raise ConfigError(f"unknown provider {account.provider!r} for {account.label}")
    if account.poll_seconds < 60 or account.poll_seconds % 60:
        raise ConfigError(f"poll_seconds must be a positive multiple of 60 for {account.label}")
    if account.timeout_seconds is not None and not 0 < account.timeout_seconds < account.poll_seconds:
        raise ConfigError(f"timeout_seconds must be positive and shorter than poll_seconds for {account.label}")
    return account


def _depth(account_id: str, parents: dict) -> int:
    depth = 0
    while parents[account_id] is not None:
        account_id, depth = parents[account_id], depth + 1
    return depth


def load_settings(path: Path) -> Settings:
    with path.open("rb") as fh:
        raw = tomllib.load(fh)
    service = raw.get("service", {})
    try:
        scheduler = SchedulerSettings(**raw.get("scheduler", {}))
    except TypeError as exc:
        raise ConfigError(f"invalid scheduler section: {exc}") from None
    if not 0 < scheduler.fetch_timeout_seconds <= scheduler.cutoff_seconds < 60:
        raise ConfigError("scheduler requires 0 < fetch_timeout_seconds <= cutoff_seconds < 60")
    accounts = tuple(_account(a) for a in raw.get("accounts", []))
    ids = [a.id for a in accounts]
    if len(ids) != len(set(ids)):
        raise ConfigError("duplicate account id")
    parents = {a.id: a.parent for a in accounts}
    for account in accounts:
        if account.parent is not None and account.parent not in ids:
            raise ConfigError(f"unknown parent account for {account.label}")
        seen, current = {account.id}, account.parent
        while current is not None:
            if current in seen:
                raise ConfigError(f"parent cycle involving {account.label}")
            seen.add(current)
            current = parents[current]
    accounts = tuple(sorted(accounts, key=lambda a: _depth(a.id, parents)))
    base = service.get("base_currency", "KRW")
    if base not in BASE_CURRENCIES:
        raise ConfigError(f"base_currency must be one of {sorted(BASE_CURRENCIES)}")
    if "data_dir" not in service or "secrets_file" not in service:
        raise ConfigError("service.data_dir and service.secrets_file are required")
    replica = service.get("replica_dir")
    live = {os.path.realpath(service["data_dir"]), os.path.realpath(Path(service["data_dir"]) / "monitor.db")}
    if replica and {os.path.realpath(replica), os.path.realpath(Path(replica) / "monitor.db")} & live:
        raise ConfigError("service.replica_dir must not alias service.data_dir or its database")
    return Settings(
        data_dir=Path(service["data_dir"]),
        secrets_file=Path(service["secrets_file"]),
        base_currency=base,
        scheduler=scheduler,
        accounts=accounts,
        replica_dir=Path(service["replica_dir"]) if service.get("replica_dir") else None,
    )


def read_private_toml(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError as exc:
        raise ConfigError(f"cannot open secrets file {path}: {exc.strerror}") from None
    with os.fdopen(fd, "rb") as fh:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError(f"secrets file must be a regular file: {path}")
        if info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ConfigError(f"secrets file must not be accessible by group or others: {path}")
        if info.st_uid != os.getuid():
            raise ConfigError(f"secrets file must be owned by the service user: {path}")
        return tomllib.load(fh)


def load_secrets(path: Path) -> dict:
    secrets = read_private_toml(path)
    if not isinstance(secrets.get("app", {}).get("hash_key"), str) or len(secrets["app"]["hash_key"]) < 32:
        raise ConfigError("secrets [app].hash_key must be a string of at least 32 characters")
    return secrets
