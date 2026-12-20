from __future__ import annotations

import argparse
import json
import os
import secrets
import sqlite3
import stat
import struct
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from portfolio_monitor.config import ConfigError, load_secrets, load_settings
from portfolio_monitor.ohlc import compact_history, eligible_minutes
from portfolio_monitor.storage.db import MIGRATIONS_DIR, connect

MAGIC = b"PEMBK1\n"
CHUNK = 4 * 1024 * 1024
RETENTION = timedelta(days=14)
NAME_FORMAT = "%Y%m%dT%H%M%SZ"
STATUS_FILE = "backup-status.json"


class BackupError(Exception):
    pass


def load_key(path: Path) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise BackupError(f"cannot open backup key {path}: {exc.strerror}") from None
    with os.fdopen(fd, "rb") as fh:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & (stat.S_IRWXG | stat.S_IRWXO) \
                or info.st_uid != os.getuid():
            raise BackupError("backup key must be a regular owner-only file of the service user")
        key = fh.read(64)
    if len(key) != 32:
        raise BackupError("backup key must be exactly 32 bytes")
    return key


def create_key(path: Path) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(secrets.token_bytes(32))


def _nonce(prefix: bytes, index: int) -> bytes:
    return prefix + struct.pack(">I", index)


def encrypt_file(source: Path, target: Path, key: bytes) -> None:
    aead = AESGCM(key)
    prefix = secrets.token_bytes(8)
    size = source.stat().st_size
    with source.open("rb") as src, target.open("wb") as dst:
        dst.write(MAGIC + prefix + struct.pack(">Q", size))
        index = 0
        chunk = src.read(CHUNK)
        while True:
            following = src.read(CHUNK)
            last = not following
            aad = MAGIC + prefix + struct.pack(">QI?", size, index, last)
            sealed = aead.encrypt(_nonce(prefix, index), chunk, aad)
            dst.write(struct.pack(">I", len(sealed)) + sealed)
            if last:
                break
            chunk, index = following, index + 1
            if index >= 2 ** 32 - 1:
                raise BackupError("database too large for one backup stream")


def decrypt_file(source: Path, target, key: bytes) -> None:
    aead = AESGCM(key)
    with source.open("rb") as src:
        header = src.read(len(MAGIC) + 16)
        if len(header) != len(MAGIC) + 16 or not header.startswith(MAGIC):
            raise BackupError("not a backup file")
        prefix = header[len(MAGIC):len(MAGIC) + 8]
        size = struct.unpack(">Q", header[len(MAGIC) + 8:])[0]
        written, index, done = 0, 0, False
        while not done:
            raw_len = src.read(4)
            if len(raw_len) != 4:
                raise BackupError("backup is truncated")
            length = struct.unpack(">I", raw_len)[0]
            if not 16 <= length <= CHUNK + 16:
                raise BackupError("corrupt chunk length")
            sealed = src.read(length)
            if len(sealed) != length:
                raise BackupError("backup is truncated")
            plain = None
            for last in (False, True):
                try:
                    plain = aead.decrypt(_nonce(prefix, index), sealed,
                                         MAGIC + prefix + struct.pack(">QI?", size, index, last))
                    done = last
                    break
                except InvalidTag:
                    continue
            if plain is None:
                raise BackupError("backup authentication failed (wrong key or tampered data)")
            target.write(plain)
            written += len(plain)
            index += 1
        if src.read(1):
            raise BackupError("unexpected data after the final chunk")
    if written != size:
        raise BackupError("backup size mismatch")


def private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise BackupError(f"{path} must be a directory owned by the service user with mode 0700")


def write_status(data_dir: Path, name: str, now: datetime) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".backup-status.", dir=data_dir)
    with os.fdopen(fd, "w") as fh:
        json.dump({"at": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "file": name}, fh)
    os.chmod(tmp, 0o640)
    os.replace(tmp, data_dir / STATUS_FILE)


def publish_replica(db_path: Path, replica_dir: Path) -> None:
    target = replica_dir / "monitor.db"
    live = {os.path.realpath(db_path.parent), os.path.realpath(db_path)}
    if os.path.realpath(replica_dir) in live or os.path.realpath(target) in live or \
            os.path.dirname(os.path.realpath(db_path)) == os.path.realpath(replica_dir) or (
            target.exists() and os.path.samefile(target, db_path)):
        raise BackupError("replica must not alias the live database or its directory")
    fd, tmp = tempfile.mkstemp(prefix=".monitor.", suffix=".db", dir=replica_dir)
    os.close(fd)
    try:
        src = connect(db_path, readonly=True)
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
            src.close()
        os.chmod(tmp, 0o640)
        os.replace(tmp, replica_dir / "monitor.db")
        status = db_path.parent / STATUS_FILE
        if status.exists():
            fd, copy = tempfile.mkstemp(prefix=".status.", dir=replica_dir)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(status.read_bytes()[:4096])
                os.chmod(copy, 0o640)
                os.replace(copy, replica_dir / STATUS_FILE)
            finally:
                if os.path.exists(copy):
                    os.unlink(copy)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def create_backup(db_path: Path, backup_dir: Path, key: bytes, now: datetime) -> Path:
    private_dir(backup_dir)
    target = backup_dir / f"{now.astimezone(timezone.utc).strftime(NAME_FORMAT)}.enc"
    with tempfile.TemporaryDirectory(dir=backup_dir) as tmp:
        plain = Path(tmp) / "snapshot.db"
        src = connect(db_path, readonly=True)
        dst = sqlite3.connect(plain)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        partial = Path(tmp) / "backup.enc"
        encrypt_file(plain, partial, key)
        os.chmod(partial, 0o600)
        try:
            os.link(partial, target)
        except FileExistsError:
            raise BackupError(f"backup already exists: {target.name}") from None
    return target


def prune_backups(backup_dir: Path, now: datetime) -> list[Path]:
    dated = []
    for path in backup_dir.glob("*.enc"):
        try:
            dated.append((datetime.strptime(path.stem, NAME_FORMAT).replace(tzinfo=timezone.utc), path))
        except ValueError:
            continue
    dated.sort()
    keep = {dated[-1][1]} if dated else set()
    daily: dict = {}
    for when, path in dated:
        if now - when <= timedelta(days=1):
            keep.add(path)
        elif now - when <= RETENTION:
            daily[when.date()] = path
    keep.update(daily.values())
    removed = []
    for _, path in dated:
        if path not in keep:
            path.unlink()
            removed.append(path)
    return removed


def restore_backup(backup: Path, target: Path, key: bytes) -> None:
    if target.exists() or Path(f"{target}-wal").exists():
        raise BackupError(f"restore target already exists: {target}")
    fd, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".restoring", dir=target.parent)
    partial = Path(name)
    try:
        with os.fdopen(fd, "wb") as out:
            decrypt_file(backup, out, key)
        conn = sqlite3.connect(partial)
        try:
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise BackupError("restored database failed integrity_check")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            latest = len(list(MIGRATIONS_DIR.glob("*.sql")))
            if not 1 <= version <= latest:
                raise BackupError(f"restored schema version {version} is not supported (latest {latest})")
        finally:
            conn.close()
        try:
            os.link(partial, target)
        except FileExistsError:
            raise BackupError(f"restore target appeared during restore: {target}") from None
    finally:
        partial.unlink(missing_ok=True)


def compact_with_backup(db_path: Path, backup_dir: Path, key: bytes, now: datetime) -> dict:
    conn = connect(db_path)
    try:
        if not eligible_minutes(conn, now):
            return compact_history(conn, now)
    finally:
        conn.close()
    path = create_backup(db_path, backup_dir, key, now)
    with tempfile.TemporaryDirectory(dir=backup_dir) as tmp:
        restored = Path(tmp) / "restore-test.db"
        restore_backup(path, restored, key)
        check = sqlite3.connect(restored)
        try:
            backed_up = eligible_minutes(check, now)
        finally:
            check.close()
    conn = connect(db_path)
    try:
        result = compact_history(conn, now, backed_up=backed_up)
    finally:
        conn.close()
    return {"backup": path.name, **result}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pem-backup")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create")
    create.add_argument("--config", type=Path, required=True)
    restore = sub.add_parser("restore")
    restore.add_argument("--config", type=Path, required=True)
    restore.add_argument("--file", type=Path, required=True)
    restore.add_argument("--target", type=Path, required=True)
    compact = sub.add_parser("compact-history")
    compact.add_argument("--config", type=Path, required=True)
    keygen = sub.add_parser("keygen")
    keygen.add_argument("--key", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "keygen":
            create_key(args.key)
            return 0
        settings = load_settings(args.config)
        key = load_key(Path(load_secrets(settings.secrets_file)["app"]["backup_key_file"]))
        backup_dir = settings.data_dir / "backups"
        if args.command == "create":
            now = datetime.now(timezone.utc)
            path = create_backup(settings.db_path, backup_dir, key, now)
            prune_backups(backup_dir, now)
            write_status(settings.data_dir, path.name, now)
            print(path.name)
        elif args.command == "compact-history":
            result = compact_with_backup(settings.db_path, backup_dir, key, datetime.now(timezone.utc))
            print(json.dumps(result))
        else:
            restore_backup(args.file, args.target, key)
            print("restored")
    except (BackupError, ConfigError, KeyError, OSError, ValueError, sqlite3.Error) as exc:
        print(f"backup error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
