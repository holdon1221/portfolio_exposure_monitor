from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import zlib
from collections import Counter
from collections.abc import Iterator
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from portfolio_monitor.adapters.common import ProviderError
from portfolio_monitor.adapters.okx import OkxAdapter
from portfolio_monitor.classification.products import ProductLookup
from portfolio_monitor.config import AccountConfig, ConfigError, Settings, load_secrets, load_settings
from portfolio_monitor.market.book import QuoteBook, from_payload
from portfolio_monitor.market.feeds import Batch, Session
from portfolio_monitor.models import AccountFetch, NavQuality, iso, parse_iso, utc_now
from portfolio_monitor.snapshot import CALCULATION_VERSION, Snapshot, compute_snapshot
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.backup import BackupError, create_backup, load_key
from portfolio_monitor.storage.db import connect

SETTLED = timedelta(minutes=15)
ROW_CHECK = "currency_rows_cash_upl_liab_eq"
OFFLINE = {"api_key": "", "secret_key": "", "passphrase": ""}


def rebuilt_fetch(conn: sqlite3.Connection, run_id: str) -> AccountFetch | None:
    stored = repo.load_fetch(conn, run_id)
    failed = [k for k, passed in stored.detail.get("reconciliation", {}).items() if not passed]
    if failed != [ROW_CHECK] or not stored.detail.get("nav_rule_confirmed"):
        return None
    specs = {p.instrument.symbol: p.extra["spec"] for p in stored.positions if p.extra.get("spec")}
    try:
        fetch = OkxAdapter(stored.account_id, OFFLINE, nav_confirmed=True).rebuild(
            repo.raw_payloads(conn, run_id), specs, stored.requested_at, stored.received_at)
    except (ProviderError, ArithmeticError, LookupError, TypeError):
        return None
    same = fetch.nav_quality is NavQuality.EXACT and fetch.equity_reported == stored.equity_reported
    return fetch if same else None


def quotes_used(conn: sqlite3.Connection, inputs: list) -> QuoteBook:
    book, wanted = QuoteBook(), {}
    for kind, ref in inputs:
        if kind in ("price", "fx"):
            batch_id, _, key = ref.partition("#")
            wanted.setdefault(int(batch_id), set()).add(key)
        elif kind == "calendar":
            version = repo.calendar_version(conn, int(ref))
            sessions = [Session(parse_iso(s), parse_iso(e)) for s, e in version["sessions"]]
            book.set_calendar(version["market"], sessions, version["recorded_at"], version["version_id"])
    for batch_id, keys in wanted.items():
        row = repo.price_batch(conn, batch_id)
        entries = {k: v for k, v in from_payload(row["payload"]).items() if k in keys}
        book.add(Batch(row["kind"], row["source"], row["received_at"], entries), row["recorded_at"], batch_id)
    return book


def account_values(states: dict) -> dict:
    return {a: None if s.get("nav_krw") is None else Decimal(s["nav_krw"]) for a, s in states.items()}


def restated(conn: sqlite3.Connection, accounts: list[AccountConfig], settings: Settings,
             row: sqlite3.Row) -> Snapshot | str:
    inputs = repo.unpack(row["inputs"])
    corrected = {ref: fetch for kind, ref in inputs if kind == "run"
                 and (fetch := rebuilt_fetch(conn, ref)) is not None}
    if not corrected:
        return "not_repairable"
    payload = conn.execute("SELECT payload FROM exposure_snapshots WHERE snapshot_id = ? AND account_key = '*'",
                           (row["snapshot_id"],)).fetchone()["payload"]
    original = repo.unpack(payload)["accounts"]
    s = settings.scheduler
    snap = compute_snapshot(conn, [a for a in accounts if a.id in original], quotes_used(conn, inputs),
                            parse_iso(row["minute"]), parse_iso(row["valuation_at"]), parse_iso(row["knowledge_at"]),
                            None, timedelta(seconds=s.stale_after_seconds), timedelta(seconds=s.drop_after_seconds),
                            lambda knowledge: ProductLookup(conn, knowledge), corrected)
    if account_values(snap.accounts) != account_values(original):
        return "values_differ"
    return snap


def affected(conn: sqlite3.Connection, now: datetime) -> Iterator[sqlite3.Row]:
    ids = [r["snapshot_id"] for r in conn.execute(
        """SELECT snapshot_id FROM portfolio_snapshots p WHERE missing_accounts != '[]' AND inputs IS NOT NULL
             AND minute < ? AND revision = (SELECT MAX(revision) FROM portfolio_snapshots q WHERE q.minute = p.minute)
           ORDER BY minute""", (iso(now - SETTLED),))]
    for snapshot_id in ids:
        yield conn.execute("SELECT * FROM portfolio_snapshots WHERE snapshot_id = ?", (snapshot_id,)).fetchone()


def restate(conn: sqlite3.Connection, settings: Settings, now: datetime, apply: bool) -> dict:
    accounts = [a for a in settings.accounts if a.enabled]
    counts: Counter = Counter()
    minutes = []
    for row in affected(conn, now):
        try:
            snap = restated(conn, accounts, settings, row)
        except (ArithmeticError, LookupError, TypeError, ValueError, zlib.error):
            snap = "unreadable"
        if isinstance(snap, str):
            counts[snap] += 1
            continue
        if apply:
            written = repo.write_portfolio_revision(
                conn, snap.minute, "restatement", parse_iso(row["valuation_at"]), parse_iso(row["knowledge_at"]),
                utc_now(), snap.totals, snap.inputs, snap.exposures, CALCULATION_VERSION, snap.identity,
                replaces=row["revision"])
            if written is None:
                counts["changed_meanwhile"] += 1
                continue
        counts["restated" if apply else "repairable"] += 1
        minutes.append(row["minute"][:16])
    return {**counts, **({"first": minutes[0], "last": minutes[-1]} if minutes else {})}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pem-restate")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="back up, then write; without it nothing is written")
    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.config)
        now = utc_now()
        backup = {}
        if args.apply:
            key = load_key(Path(load_secrets(settings.secrets_file)["app"]["backup_key_file"]))
            backup = {"backup": create_backup(settings.db_path, settings.data_dir / "backups", key, now).name}
        conn = connect(settings.db_path, readonly=not args.apply)
        try:
            print(json.dumps({"applied": args.apply, **backup, **restate(conn, settings, now, args.apply)}))
        finally:
            conn.close()
    except (BackupError, ConfigError, KeyError, OSError, ValueError, sqlite3.Error) as exc:
        print(f"restate error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
