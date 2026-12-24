from __future__ import annotations

import os
import sqlite3
import tempfile
from datetime import timedelta
from pathlib import Path

from portfolio_monitor.models import iso, parse_iso
from portfolio_monitor.ohlc import bucket_start
from portfolio_monitor.storage.backup import STATUS_FILE, BackupError

APPENDED = ("portfolio_snapshots", "exposure_snapshots", "collection_runs", "account_snapshots", "position_snapshots",
            "etf_versions", "etf_holdings", "rebalance_observations", "cash_flows", "collection_gaps",
            "risk_estimates")
MIRRORED = ("accounts", "instruments", "etf_metadata", "rebalance_events", "alerts", "heartbeats")
HISTORY = "nav_history"
RISK_DAYS = "risk_days"
OMITTED = {("portfolio_snapshots", "inputs")}


def _columns(conn: sqlite3.Connection, table: str) -> str:
    return ", ".join(f'"{r[1]}"' for r in conn.execute(f"PRAGMA live.table_info({table})")
                     if (table, r[1]) not in OMITTED)


def _copy(conn: sqlite3.Connection, table: str, where: str = "", params: tuple = ()) -> None:
    columns = _columns(conn, table)
    conn.execute(f"INSERT INTO main.{table} ({columns}) SELECT {columns} FROM live.{table} {where}", params)


def _append(conn: sqlite3.Connection) -> None:
    for table in APPENDED:
        columns = _columns(conn, table)
        last = conn.execute(f"SELECT COALESCE(MAX(rowid), 0) FROM main.{table}").fetchone()[0]
        conn.execute(f"INSERT INTO main.{table} (rowid, {columns}) SELECT rowid, {columns} FROM live.{table} "
                     "WHERE rowid > ? ORDER BY rowid", (last,))


def _create(conn: sqlite3.Connection) -> None:
    tables = (*APPENDED, *MIRRORED, HISTORY, RISK_DAYS)
    for (sql,) in conn.execute(f"""SELECT sql FROM live.sqlite_master WHERE type IN ('table', 'index')
                                   AND sql IS NOT NULL AND tbl_name IN ({', '.join('?' * len(tables))})
                                   ORDER BY type DESC""", tables).fetchall():
        conn.execute(sql)
    _append(conn)
    for table in (*MIRRORED, HISTORY, RISK_DAYS):
        _copy(conn, table)


def _refresh_history(conn: sqlite3.Connection, last_snapshot: int) -> None:
    minutes = conn.execute("SELECT DISTINCT minute FROM main.portfolio_snapshots WHERE snapshot_id > ?",
                           (last_snapshot,)).fetchall()
    for start in {bucket_start(parse_iso(m), "5m") for (m,) in minutes}:
        span = (iso(start), iso(start + timedelta(minutes=5)))
        conn.execute(f"DELETE FROM main.{HISTORY} WHERE bucket >= ? AND bucket < ?", span)
        _copy(conn, HISTORY, "WHERE bucket >= ? AND bucket < ?", span)
    shape = "SELECT COUNT(*), SUM(span_minutes) FROM {}." + HISTORY
    if conn.execute(shape.format("main")).fetchone() != conn.execute(shape.format("live")).fetchone():
        conn.execute(f"DELETE FROM main.{HISTORY}")
        _copy(conn, HISTORY)


def _update(conn: sqlite3.Connection) -> None:
    last_snapshot = conn.execute("SELECT COALESCE(MAX(snapshot_id), 0) FROM main.portfolio_snapshots").fetchone()[0]
    _append(conn)
    _refresh_history(conn, last_snapshot)
    last_day = (conn.execute(f"SELECT COALESCE(date(MAX(day), '-1 day'), '') FROM main.{RISK_DAYS}").fetchone()[0],)
    conn.execute(f"DELETE FROM main.{RISK_DAYS} WHERE day >= ?", last_day)
    _copy(conn, RISK_DAYS, "WHERE day >= ?", last_day)
    for table in MIRRORED:
        conn.execute(f"DELETE FROM main.{table}")
        _copy(conn, table)


def _write(target: Path, db_path: Path, change) -> None:
    conn = sqlite3.connect(target, uri=True, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("ATTACH ? AS live", (f"{db_path.absolute().as_uri()}?mode=ro",))
        conn.execute("BEGIN IMMEDIATE")
        try:
            change(conn)
            conn.execute("COMMIT")
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
    finally:
        conn.close()


def _replace(target: Path, fill) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    os.close(fd)
    try:
        fill(Path(tmp))
        os.chmod(tmp, 0o640)
        Path(f"{target}-journal").unlink(missing_ok=True)
        os.replace(tmp, target)
    finally:
        for left in (tmp, f"{tmp}-journal"):
            Path(left).unlink(missing_ok=True)


def publish_replica(db_path: Path, replica_dir: Path, rebuild: bool = True) -> None:
    target = replica_dir / "monitor.db"
    live = {os.path.realpath(db_path.parent), os.path.realpath(db_path)}
    if os.path.realpath(replica_dir) in live or os.path.realpath(target) in live or \
            os.path.dirname(os.path.realpath(db_path)) == os.path.realpath(replica_dir) or (
            target.exists() and os.path.samefile(target, db_path)):
        raise BackupError("replica must not alias the live database or its directory")
    if rebuild or not target.exists():
        _replace(target, lambda tmp: _write(tmp, db_path, _create))
    else:
        _write(target, db_path, _update)
    status = db_path.parent / STATUS_FILE
    if status.exists():
        _replace(replica_dir / STATUS_FILE, lambda tmp: tmp.write_bytes(status.read_bytes()[:4096]))
