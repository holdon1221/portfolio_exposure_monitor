from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
DB_MODES = {"": 0o640, "-wal": 0o640, "-shm": 0o660}


def drop_foreign_sidecars(path: Path) -> None:
    for suffix in ("-shm", "-wal"):
        file = Path(f"{path}{suffix}")
        try:
            info = os.lstat(file)
        except FileNotFoundError:
            continue
        if info.st_uid == os.getuid():
            continue
        if not stat.S_ISREG(info.st_mode) or (suffix == "-wal" and info.st_size):
            raise PermissionError(f"{file} belongs to another user and is not an empty sidecar")
        os.unlink(file)


def require_own_sidecars(path: Path) -> None:
    for suffix in ("-shm", "-wal"):
        try:
            info = os.lstat(Path(f"{path}{suffix}"))
        except FileNotFoundError:
            continue
        if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode):
            raise PermissionError(f"{path}{suffix} is not owned by the database writer")


def share_with_group(path: Path) -> None:
    if not path.exists():
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.fchmod(fd, DB_MODES[""])
        os.close(fd)
    for suffix, mode in DB_MODES.items():
        file = Path(f"{path}{suffix}")
        try:
            fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise PermissionError(f"{file} is not a regular single-link file")
            if info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) != mode:
                os.fchmod(fd, mode)
        finally:
            os.close(fd)


def connect(path: Path | str, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None, check_same_thread=False)
    else:
        drop_foreign_sidecars(Path(path))
        share_with_group(Path(path))
        conn = sqlite3.connect(path, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        try:
            require_own_sidecars(Path(path))
        except PermissionError:
            conn.close()
            raise
        share_with_group(Path(path))
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA recursive_triggers=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def write_tx(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _statements(script: str):
    buffer = ""
    for line in script.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            yield buffer.strip()
            buffer = ""
    if buffer.strip():
        raise ValueError("incomplete SQL statement in migration")


def migrate(conn: sqlite3.Connection) -> int:
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        number = int(path.name.split("_", 1)[0])
        if number <= current:
            continue
        with write_tx(conn):
            for statement in _statements(path.read_text(encoding="utf-8")):
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {number}")
        current = number
    return current
