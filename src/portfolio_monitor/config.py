from __future__ import annotations

import argparse
import fcntl
import os
import re
import secrets
import stat
import sys
import tomllib
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from portfolio_monitor.models import DEFAULT_FIAT, configure_currencies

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
    fiat_currencies: tuple[str, ...] = DEFAULT_FIAT
    currency_aliases: dict = field(default_factory=dict)
    products: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "monitor.db"


def _account(raw: dict) -> AccountConfig:
    if isinstance(raw, dict) and raw.get("provider") == "mirae":
        raw = {"poll_seconds": 300, **raw}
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
    live_db = os.path.realpath(Path(service["data_dir"]) / "monitor.db")
    live = {os.path.realpath(service["data_dir"]), live_db}
    if replica and ({os.path.realpath(replica), os.path.realpath(Path(replica) / "monitor.db")} & live
                    or os.path.dirname(live_db) == os.path.realpath(replica)):
        raise ConfigError("service.replica_dir must not alias service.data_dir or its database")
    currencies = raw.get("currencies", {})
    if not isinstance(currencies, dict):
        raise ConfigError("currencies must be a table")
    fiat = currencies.get("fiat", DEFAULT_FIAT)
    aliases = currencies.get("aliases", {})
    if not isinstance(fiat, (list, tuple)) or not all(isinstance(c, str) and re.fullmatch(r"[A-Z]{3}", c) for c in fiat) \
            or not isinstance(aliases, dict) \
            or not all(isinstance(k, str) and re.fullmatch(r"[A-Z0-9]{2,10}", k) and isinstance(v, str) and v in fiat
                       for k, v in aliases.items()):
        raise ConfigError("currencies.fiat must list ISO codes and aliases must map to listed fiat codes")
    configure_currencies(tuple(fiat), aliases)
    return Settings(
        fiat_currencies=tuple(fiat),
        currency_aliases=dict(aliases),
        data_dir=Path(service["data_dir"]),
        secrets_file=Path(service["secrets_file"]),
        base_currency=base,
        scheduler=scheduler,
        accounts=accounts,
        replica_dir=Path(service["replica_dir"]) if service.get("replica_dir") else None,
        products=Path(service["products"]).expanduser() if service.get("products") else None,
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


ENV_FIELDS = ("api_key", "secret_key", "passphrase", "client_id", "client_secret", "app_key", "app_secret")
ENV_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
SECTION_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
BARE_KEY_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
SECRETS_NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def parse_env(path: Path) -> dict[str, str]:
    values: dict[str, tuple[int, str]] = {}
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError(f"{path} is not valid UTF-8") from None
    for number, raw in enumerate(text.split("\n"), 1):
        line = raw.removesuffix("\r").strip(" \t")
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.removeprefix("export ").partition("=")
        name, value = name.strip(" \t"), value.strip(" \t")
        if not sep or not ENV_NAME_RE.fullmatch(name):
            raise ConfigError(f"{path}:{number}: expected NAME=value")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if not value or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ConfigError(f"{path}:{number}: {name} is empty or contains control characters")
        if name in values:
            raise ConfigError(f"{path}: {name} is assigned on lines {values[name][0]} and {number}")
        values[name] = (number, value)
    return {name: value for name, (_, value) in values.items()}


def env_sections(values: dict[str, str]) -> dict[str, dict[str, str]]:
    sections: dict[str, dict[str, str]] = {}
    for name, value in values.items():
        lowered = name.lower()
        field_name = next((f for f in ENV_FIELDS if lowered.endswith("_" + f)), None)
        section = lowered[:-len(field_name) - 1] if field_name else ""
        if not field_name or not SECTION_RE.fullmatch(section) or section == "app":
            raise ConfigError(f"cannot map {name} to a secrets section; expected PREFIX_{{{', '.join(ENV_FIELDS)}}}")
        sections.setdefault(section, {})[field_name] = value
    return sections


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return {"inf": "inf", "-inf": "-inf", "nan": "nan"}.get(repr(value), repr(value))
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if not isinstance(value, str):
        raise ConfigError("secrets values must be strings, numbers, booleans or arrays of them")
    out = []
    for ch in value:
        code = ord(ch)
        if ch in "\\\"":
            out.append("\\" + ch)
        elif code < 32 or code == 127:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _comparable(value):
    if isinstance(value, dict):
        return {k: _comparable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_comparable(v) for v in value]
    if isinstance(value, float) and value != value:
        return ("nan",)
    return value


def _toml_document(data: dict) -> str:
    lines = []
    for section in sorted(data):
        if not BARE_KEY_RE.fullmatch(section) or not isinstance(data[section], dict):
            raise ConfigError(f"section [{section}] must be a simple table")
        lines.append(f"[{section}]")
        for key in sorted(data[section]):
            if not BARE_KEY_RE.fullmatch(key):
                raise ConfigError(f"key {key!r} in [{section}] is not a simple name")
            lines.append(f"{key} = {_toml_value(data[section][key])}")
        lines.append("")
    text = "\n".join(lines)
    if _comparable(tomllib.loads(text)) != _comparable(data):
        raise ConfigError("generated secrets document does not round-trip")
    return text


def _private_dir(path: Path) -> int:
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        parts = Path(path).absolute().parts[1:]
        if any(part in (".", "..") for part in parts):
            raise OSError("relative path components")
        for part in parts:
            try:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                os.mkdir(part, 0o700, dir_fd=fd)
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except OSError:
        os.close(fd)
        raise ConfigError(f"{path} must be reachable without symbolic links") from None
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(fd)
        raise ConfigError(f"{path} must be a directory owned by this user with mode 0700")
    return fd


def _read_existing(dir_fd: int, name: str) -> dict:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as fh:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise ConfigError("existing secrets file must be a regular owner-only file")
        try:
            return tomllib.loads(fh.read().decode("utf-8"))
        except UnicodeDecodeError:
            raise ConfigError("existing secrets file is not valid UTF-8") from None


def import_env(env_path: Path, secrets_path: Path) -> dict[str, list[str]]:
    incoming = env_sections(parse_env(env_path))
    name = secrets_path.name
    if not SECRETS_NAME_RE.fullmatch(name):
        raise ConfigError("secrets file name must be simple")
    dir_fd = _private_dir(secrets_path.parent)
    tmp = None
    try:
        fcntl.flock(dir_fd, fcntl.LOCK_EX)
        current = _read_existing(dir_fd, name)
        app = dict(current.get("app", {}))
        app.setdefault("hash_key", secrets.token_urlsafe(48))
        app.setdefault("session_key", secrets.token_urlsafe(48))
        merged = {**current, "app": app}
        for section, values in incoming.items():
            merged[section] = {**merged.get(section, {}), **values}
        document = _toml_document(merged)
        tmp = f".{name}.{secrets.token_hex(8)}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(document)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        tmp = None
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
        os.close(dir_fd)
    return {section: sorted(values) for section, values in incoming.items()}


def secrets_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pem-secrets")
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import-env")
    imp.add_argument("--env", type=Path, required=True)
    imp.add_argument("--secrets", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        imported = import_env(args.env, args.secrets)
    except (ConfigError, OSError, tomllib.TOMLDecodeError) as exc:
        message = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        print(f"import error: {message}", file=sys.stderr)
        return 2
    for section, fields in sorted(imported.items()):
        print(f"[{section}] {', '.join(fields)}")
    return 0
