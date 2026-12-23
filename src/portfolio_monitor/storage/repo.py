from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import uuid
import zlib
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

from portfolio_monitor.config import AccountConfig
from portfolio_monitor.models import (
    AccountFetch,
    CashQuality,
    FetchStatus,
    InstrumentKey,
    NavQuality,
    Position,
    decimal_map,
    dumps,
    iso,
    minute_floor,
    parse_iso,
)
from portfolio_monitor.ohlc import HISTORY_QUALITY, bucket_start, refresh_compacted
from portfolio_monitor.storage.db import write_tx

SNAPSHOT_KINDS = {"timely", "late", "restatement"}
TOTAL_FIELDS = ("nav_krw", "usd_krw", "cash", "stablecoins", "long", "short", "net", "gross")


def pack(value) -> bytes:
    return zlib.compress(dumps(value).encode("utf-8"))


def unpack(blob: bytes):
    return json.loads(zlib.decompress(blob).decode("utf-8"))


def ref_hash(hash_key: str, ref: str) -> str:
    return hmac.new(hash_key.encode(), ref.encode(), hashlib.sha256).hexdigest()


def register_account(conn: sqlite3.Connection, account: AccountConfig, now: datetime,
                     ref: str | None = None, hash_key: str | None = None) -> None:
    mask = digest = None
    if ref is not None:
        if not hash_key:
            raise ValueError("hash_key is required to store an account reference")
        mask = "*" * max(len(ref) - 4, 0) + ref[-4:]
        digest = ref_hash(hash_key, ref)
    with write_tx(conn):
        conn.execute(
            """INSERT INTO accounts (account_id, provider, account_type, label, parent_id, ref_mask, ref_hash, enabled, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (account_id) DO UPDATE SET
                 account_type = excluded.account_type, label = excluded.label, parent_id = excluded.parent_id,
                 enabled = excluded.enabled,
                 ref_mask = COALESCE(excluded.ref_mask, accounts.ref_mask),
                 ref_hash = COALESCE(excluded.ref_hash, accounts.ref_hash)
               WHERE accounts.provider = excluded.provider""",
            (account.id, account.provider, account.type, account.label, account.parent, mask, digest,
             int(account.enabled), iso(now)),
        )
        row = conn.execute("SELECT provider FROM accounts WHERE account_id = ?", (account.id,)).fetchone()
        if row["provider"] != account.provider:
            raise ValueError(f"account {account.id} is already registered for provider {row['provider']}")


def instrument_id(conn: sqlite3.Connection, key: InstrumentKey, now: datetime, **attrs) -> int:
    conn.execute(
        """INSERT INTO instruments (kind, venue, symbol, isin, name, currency, contract_spec, resolution, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (kind, venue, symbol) DO NOTHING""",
        (key.kind, key.venue, key.symbol, attrs.get("isin"), attrs.get("name"), attrs.get("currency"),
         dumps(attrs["contract_spec"]) if attrs.get("contract_spec") is not None else None,
         attrs.get("resolution", "resolved"), iso(now)),
    )
    row = conn.execute(
        "SELECT instrument_id FROM instruments WHERE kind = ? AND venue = ? AND symbol = ?",
        (key.kind, key.venue, key.symbol),
    ).fetchone()
    return row["instrument_id"]


def _check_fetch(fetch: AccountFetch) -> None:
    if fetch.status is FetchStatus.OK:
        if fetch.received_at is None:
            raise ValueError("successful fetch requires received_at")
        return
    if fetch.positions or fetch.cash or fetch.liabilities or fetch.equity_reported or fetch.unsettled:
        raise ValueError("a failed fetch must not carry balances or positions")


def record_fetch(conn: sqlite3.Connection, fetch: AccountFetch, scheduled_minute: datetime,
                 attempt: int, now: datetime) -> str:
    _check_fetch(fetch)
    run_id = str(uuid.uuid4())
    observed = fetch.observed_at
    with write_tx(conn):
        conn.execute(
            """INSERT INTO collection_runs (run_id, account_id, scheduled_minute, attempt, requested_at, source_at,
                 received_at, observed_at, recorded_at, status, error_code)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_id, fetch.account_id, iso(minute_floor(scheduled_minute)), attempt, iso(fetch.requested_at),
             iso(fetch.source_at) if fetch.source_at else None,
             iso(fetch.received_at) if fetch.received_at else None,
             iso(observed) if observed else None, iso(now), fetch.status.value, fetch.error_code),
        )
        for raw in fetch.raw:
            blob = pack(raw.payload)
            conn.execute(
                """INSERT INTO raw_responses (run_id, endpoint, redacted_payload, sha256, recorded_at)
                   VALUES (?, ?, ?, ?, ?) ON CONFLICT (run_id, endpoint, sha256) DO NOTHING""",
                (run_id, raw.endpoint, blob, hashlib.sha256(blob).hexdigest(), iso(now)),
            )
        if fetch.status is not FetchStatus.OK:
            return run_id
        conn.execute(
            """INSERT INTO account_snapshots (run_id, account_id, observed_at, recorded_at, equity_reported, cash,
                 cash_quality, unsettled, liabilities, nav_quality, detail)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_id, fetch.account_id, iso(observed), iso(now),
             dumps(fetch.equity_reported) if fetch.equity_reported is not None else None,
             dumps(fetch.cash), fetch.cash_quality.value,
             dumps(fetch.unsettled) if fetch.unsettled is not None else None,
             dumps(fetch.liabilities), fetch.nav_quality.value, dumps(fetch.detail)),
        )
        for p in fetch.positions:
            conn.execute(
                """INSERT INTO position_snapshots (run_id, account_id, position_key, instrument_id, quantity, currency,
                     price, market_value, notional, margin, upnl, extra)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (run_id, fetch.account_id, p.position_key, instrument_id(conn, p.instrument, now), str(p.quantity),
                 p.currency, *(None if v is None else str(v) for v in (p.price, p.market_value, p.notional,
                                                                       p.margin, p.upnl)),
                 dumps(p.extra)),
            )
    return run_id


def latest_committed_minute(conn: sqlite3.Connection) -> datetime | None:
    row = conn.execute("SELECT MAX(minute) AS m FROM portfolio_snapshots").fetchone()
    return parse_iso(row["m"]) if row["m"] else None


def record_gap(conn: sqlite3.Connection, first_minute: datetime, reason: str, now: datetime) -> tuple[str, str] | None:
    end = minute_floor(first_minute) - timedelta(minutes=1)
    with write_tx(conn):
        last = latest_committed_minute(conn)
        if last is None:
            return None
        start = last + timedelta(minutes=1)
        covered = conn.execute("SELECT MAX(to_minute) AS m FROM collection_gaps").fetchone()["m"]
        if covered is not None:
            start = max(start, parse_iso(covered) + timedelta(minutes=1))
        if start > end:
            return None
        conn.execute(
            "INSERT INTO collection_gaps (from_minute, to_minute, reason, recorded_at) VALUES (?, ?, ?, ?)",
            (iso(start), iso(end), reason, iso(now)),
        )
    return iso(start), iso(end)


def _account_key_ok(key: str) -> bool:
    if key == "*":
        return True
    try:
        return str(uuid.UUID(key)) == key
    except ValueError:
        return False


def write_portfolio_revision(conn: sqlite3.Connection, minute: datetime, kind: str, valuation_at: datetime,
                             knowledge_at: datetime, computed_at: datetime, totals: dict,
                             inputs: list[tuple[str, str]], exposures: dict[str, dict],
                             calculation_version: str,
                             identity: list[tuple[str, str]] | None = None,
                             replaces: int | None = None) -> tuple[int, int] | None:
    if kind not in SNAPSHOT_KINDS:
        raise ValueError(f"unknown snapshot kind {kind}")
    if "*" not in exposures or not all(_account_key_ok(k) for k in exposures):
        raise ValueError("exposures need a '*' portfolio row and UUID account keys")
    for f in TOTAL_FIELDS:
        value = totals.get(f)
        if value is not None and not (isinstance(value, Decimal) and value.is_finite()):
            raise ValueError(f"total {f} must be a finite Decimal")
    valuation_s, knowledge_s, computed_s = iso(valuation_at), iso(knowledge_at), iso(computed_at)
    unique_inputs = sorted(set(inputs))
    compared = unique_inputs if identity is None else sorted(set(identity))
    inputs_sha = hashlib.sha256(dumps([calculation_version, compared]).encode()).hexdigest()
    minute_s = iso(minute_floor(minute))
    with write_tx(conn):
        last = conn.execute(
            """SELECT revision, inputs_sha256, knowledge_at FROM portfolio_snapshots WHERE minute = ?
               ORDER BY revision DESC LIMIT 1""",
            (minute_s,),
        ).fetchone()
        if last is None and kind != "timely":
            raise ValueError("the first revision of a minute must be timely")
        if last is not None and kind == "timely":
            raise ValueError("a timely revision can only be the first revision of a minute")
        if last is not None and (last["inputs_sha256"] == inputs_sha or knowledge_s < last["knowledge_at"]):
            return None
        if replaces is not None and (last is None or last["revision"] != replaces):
            return None
        revision = 0 if last is None else last["revision"] + 1
        values = [None if totals.get(f) is None else str(totals[f]) for f in TOTAL_FIELDS]
        cur = conn.execute(
            f"""INSERT INTO portfolio_snapshots (minute, revision, kind, valuation_at, knowledge_at, computed_at,
                  inputs_sha256, {", ".join(TOTAL_FIELDS)}, nav_quality, completeness, missing_accounts,
                  stale_sources, calculation_version, inputs)
                VALUES ({", ".join("?" * (len(TOTAL_FIELDS) + 13))})""",
            (minute_s, revision, kind, valuation_s, knowledge_s, computed_s, inputs_sha, *values,
             totals["nav_quality"], totals["completeness"], dumps(totals.get("missing_accounts", [])),
             dumps(totals.get("stale_sources", [])), calculation_version, pack(unique_inputs)),
        )
        snapshot_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO exposure_snapshots (snapshot_id, account_key, payload) VALUES (?, ?, ?)",
            [(snapshot_id, key, pack(payload)) for key, payload in exposures.items()],
        )
        nav = totals.get("nav_krw")
        compacted = bucket_start(minute_floor(minute), "5m")
        if conn.execute("SELECT 1 FROM nav_history WHERE span_minutes = 5 AND bucket = ?", (iso(compacted),)).fetchone():
            refresh_compacted(conn, compacted, computed_at)
        elif nav is not None and nav != 0 and totals["nav_quality"] in HISTORY_QUALITY:
            rate = totals.get("usd_krw")
            conn.execute(
                """INSERT INTO nav_history (bucket, span_minutes, open, high, low, close, first_at, last_at, samples,
                       quality, usd_krw) VALUES (?, 1, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                   ON CONFLICT (bucket, span_minutes) DO UPDATE SET open = excluded.open, high = excluded.high,
                       low = excluded.low, close = excluded.close, first_at = excluded.first_at,
                       last_at = excluded.last_at, quality = excluded.quality, usd_krw = excluded.usd_krw""",
                (minute_s, *[str(nav)] * 4, valuation_s, valuation_s, totals["nav_quality"],
                 None if rate is None else str(rate)))
        else:
            conn.execute("DELETE FROM nav_history WHERE bucket = ? AND span_minutes = 1", (minute_s,))
    return snapshot_id, revision


def insert_price_batch(conn: sqlite3.Connection, kind: str, source: str, received_at: datetime, payload: dict,
                       now: datetime) -> tuple[int, datetime]:
    blob = pack(payload)
    digest = hashlib.sha256(blob).hexdigest()
    with write_tx(conn):
        conn.execute(
            """INSERT INTO price_batches (kind, source, received_at, recorded_at, payload, sha256)
               VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (kind, source, received_at, sha256) DO NOTHING""",
            (kind, source, iso(received_at), iso(now), blob, digest),
        )
        row = conn.execute(
            """SELECT batch_id, recorded_at FROM price_batches
               WHERE kind = ? AND source = ? AND received_at = ? AND sha256 = ?""",
            (kind, source, iso(received_at), digest),
        ).fetchone()
    return row["batch_id"], parse_iso(row["recorded_at"])


def _batch(r: sqlite3.Row) -> dict:
    return {"batch_id": r["batch_id"], "kind": r["kind"], "source": r["source"],
            "received_at": parse_iso(r["received_at"]), "recorded_at": parse_iso(r["recorded_at"]),
            "payload": unpack(r["payload"])}


def price_batch(conn: sqlite3.Connection, batch_id: int) -> dict:
    return _batch(conn.execute("SELECT * FROM price_batches WHERE batch_id = ?", (batch_id,)).fetchone())


def raw_payloads(conn: sqlite3.Connection, run_id: str) -> dict[str, dict]:
    return {r["endpoint"]: unpack(r["redacted_payload"]) for r in conn.execute(
        "SELECT endpoint, redacted_payload FROM raw_responses WHERE run_id = ?", (run_id,))}


def recent_price_batches(conn: sqlite3.Connection, since: datetime) -> Iterator[dict]:
    for kind in ("price", "fx"):
        for r in conn.execute(
                """SELECT batch_id, kind, source, received_at, recorded_at, payload FROM price_batches
                   WHERE kind = ? AND received_at >= ? ORDER BY received_at, batch_id""", (kind, iso(since))):
            yield _batch(r)


CLASSIFICATION_PRECEDENCE = {"override": 0, "sec": 1, "krx": 1, "toss_listing": 1, "share_class": 1,
                             "issuer": 2, "toss": 2, "sec_sic": 3, "krx_industry": 3, "opendart": 3,
                             "toss_common": 4}
REVOKED = "Revoked"
CLASSIFICATION_FIELDS = ("taxonomy_version", "asset_class", "sector", "industry_group", "industry", "sub_industry",
                         "entity")


def insert_classification_row(conn: sqlite3.Connection, instrument: int, row: dict, now: datetime) -> int:
    if row["source"] not in CLASSIFICATION_PRECEDENCE:
        raise ValueError(f"unknown classification source {row['source']}")
    cur = conn.execute(
        """INSERT INTO classifications (instrument_id, taxonomy_version, asset_class, sector, industry_group,
             industry, sub_industry, themes, source, evidence, confidence, valid_from, recorded_at, entity, fund)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (instrument, row["taxonomy_version"], row["asset_class"], row.get("sector"), row.get("industry_group"),
         row.get("industry"), row.get("sub_industry"), dumps(list(row.get("themes", ()))), row["source"],
         dumps(row.get("evidence", {})), str(row["confidence"]), iso(row["valid_from"]), iso(now),
         row.get("entity"), int(bool(row.get("fund")))),
    )
    return cur.lastrowid


def insert_classification(conn: sqlite3.Connection, instrument: int, row: dict, now: datetime) -> int:
    with write_tx(conn):
        return insert_classification_row(conn, instrument, row, now)


def latest_by_source(conn: sqlite3.Connection, source: str) -> dict[tuple, dict]:
    rows = conn.execute(
        """SELECT c.*, i.kind, i.venue, i.symbol FROM classifications c JOIN instruments i USING (instrument_id)
           WHERE c.source = ? ORDER BY c.recorded_at, c.classification_id""",
        (source,),
    ).fetchall()
    return {(r["kind"], r["venue"], r["symbol"]): dict(r) for r in rows}


def classifications_at(conn: sqlite3.Connection, boundary: datetime, knowledge: datetime) -> dict[tuple, dict]:
    rows = conn.execute(
        """SELECT c.*, i.kind, i.venue, i.symbol FROM classifications c JOIN instruments i USING (instrument_id)
           WHERE c.valid_from <= ? AND c.recorded_at <= ?""",
        (iso(boundary), iso(knowledge)),
    ).fetchall()
    latest: dict[tuple, dict] = {}
    for row in rows:
        slot = ((row["kind"], row["venue"], row["symbol"]), row["source"])
        rank = (row["valid_from"], row["recorded_at"], row["classification_id"])
        if slot not in latest or rank > latest[slot][0]:
            latest[slot] = (rank, dict(row))
    best: dict[tuple, tuple] = {}
    for (key, source), (rank, row) in latest.items():
        if row["asset_class"] == REVOKED:
            continue
        ordered = (-CLASSIFICATION_PRECEDENCE[source], rank)
        if key not in best or ordered > best[key][0]:
            best[key] = (ordered, row)
    return {key: value[1] for key, value in best.items()}


def enqueue_unclassified(conn: sqlite3.Connection, instrument: int, reason: str, now: datetime) -> None:
    with write_tx(conn):
        conn.execute(
            """INSERT INTO reclassification_queue (instrument_id, reason, first_at, last_attempt_at, attempts)
               VALUES (?, ?, ?, NULL, 0) ON CONFLICT (instrument_id) DO NOTHING""",
            (instrument, reason, iso(now)),
        )


def dequeue_resolved(conn: sqlite3.Connection, instruments: list[int]) -> None:
    with write_tx(conn):
        conn.executemany("DELETE FROM reclassification_queue WHERE instrument_id = ?", [(i,) for i in instruments])


def record_reclassification_attempt(conn: sqlite3.Connection, instrument: int, now: datetime) -> None:
    with write_tx(conn):
        conn.execute(
            """UPDATE reclassification_queue SET attempts = attempts + 1, last_attempt_at = ?
               WHERE instrument_id = ?""",
            (iso(now), instrument),
        )


def due_reclassifications(conn: sqlite3.Connection, now: datetime, interval: timedelta) -> list[tuple]:
    rows = conn.execute(
        """SELECT i.kind, i.venue, i.symbol, q.instrument_id FROM reclassification_queue q
           JOIN instruments i USING (instrument_id)
           WHERE q.last_attempt_at IS NULL OR q.last_attempt_at <= ? ORDER BY q.first_at""",
        (iso(now - interval),),
    ).fetchall()
    return [((r["kind"], r["venue"], r["symbol"]), r["instrument_id"]) for r in rows]


def latest_successful_run(conn: sqlite3.Connection, account_id: str, boundary: datetime,
                          knowledge: datetime) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT * FROM collection_runs WHERE account_id = ? AND status = 'ok' AND observed_at <= ?
             AND recorded_at <= ? ORDER BY observed_at DESC, recorded_at DESC, run_id DESC LIMIT 1""",
        (account_id, iso(boundary), iso(knowledge)),
    ).fetchone()


def _dec(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


def load_fetch(conn: sqlite3.Connection, run_id: str) -> AccountFetch:
    run = conn.execute("SELECT * FROM collection_runs WHERE run_id = ?", (run_id,)).fetchone()
    snap = conn.execute("SELECT * FROM account_snapshots WHERE run_id = ?", (run_id,)).fetchone()
    positions = [
        Position(row["position_key"], InstrumentKey(row["kind"], row["venue"], row["symbol"]), Decimal(row["quantity"]),
                 row["currency"], _dec(row["price"]), _dec(row["market_value"]), _dec(row["notional"]),
                 _dec(row["margin"]), _dec(row["upnl"]), json.loads(row["extra"]))
        for row in conn.execute(
            """SELECT p.*, i.kind, i.venue, i.symbol FROM position_snapshots p JOIN instruments i USING (instrument_id)
               WHERE p.run_id = ? ORDER BY p.position_key""", (run_id,))
    ]
    row = conn.execute("SELECT provider FROM accounts WHERE account_id = ?", (run["account_id"],)).fetchone()
    provider = row["provider"] if row is not None else None
    detail, cash = json.loads(snap["detail"]), decimal_map(snap["cash"])
    if provider == "okx" and "crypto_exchange" not in detail:
        detail["crypto_exchange"] = True
    cash_quality = CashQuality(snap["cash_quality"])
    if provider in ("shinhan", "mirae"):
        positions = [replace(p, extra={**p.extra, "currency_reported": False})
                     if p.currency == "KRW" and p.instrument.venue != "XKRX" and "currency_reported" not in p.extra
                     else p for p in positions]
        if "cash_currency_reported" not in detail and "KRW" in cash:
            unconverted = detail.setdefault("unconverted_cash", {})
            unconverted["unknown"] = str(Decimal(unconverted.get("unknown", "0")) + cash.pop("KRW"))
            detail["cash_currency_reported"] = False
            if not cash:
                cash_quality = CashQuality.MISSING
    return AccountFetch(
        account_id=run["account_id"], status=FetchStatus(run["status"]), requested_at=parse_iso(run["requested_at"]),
        received_at=parse_iso(run["received_at"]), source_at=parse_iso(run["source_at"]) if run["source_at"] else None,
        cash=cash, cash_quality=cash_quality,
        unsettled=decimal_map(snap["unsettled"]), liabilities=decimal_map(snap["liabilities"]),
        equity_reported=decimal_map(snap["equity_reported"]), nav_quality=NavQuality(snap["nav_quality"]),
        positions=positions, detail=detail,
    )


def next_attempt(conn: sqlite3.Connection, account_id: str, minute: datetime) -> int:
    row = conn.execute("SELECT MAX(attempt) AS a FROM collection_runs WHERE account_id = ? AND scheduled_minute = ?",
                       (account_id, iso(minute_floor(minute)))).fetchone()
    return 0 if row["a"] is None else row["a"] + 1


def heartbeat(conn: sqlite3.Connection, component: str, now: datetime, detail: dict | None = None) -> None:
    with write_tx(conn):
        conn.execute(
            """INSERT INTO heartbeats (component, at, detail) VALUES (?, ?, ?)
               ON CONFLICT (component) DO UPDATE SET at = excluded.at, detail = excluded.detail""",
            (component, iso(now), dumps(detail or {})),
        )


def raise_alert(conn: sqlite3.Connection, key: str, severity: str, message: str, now: datetime) -> bool:
    with write_tx(conn):
        row = conn.execute("SELECT resolved_at FROM alerts WHERE alert_key = ?", (key,)).fetchone()
        conn.execute(
            """INSERT INTO alerts (alert_key, severity, message, first_at, last_at, count, resolved_at)
               VALUES (?, ?, ?, ?, ?, 1, NULL)
               ON CONFLICT (alert_key) DO UPDATE SET severity = excluded.severity, message = excluded.message,
                 last_at = excluded.last_at, count = alerts.count + 1, resolved_at = NULL,
                 first_at = CASE WHEN alerts.resolved_at IS NULL THEN alerts.first_at ELSE excluded.first_at END""",
            (key, severity, message, iso(now), iso(now)),
        )
    return row is None or row["resolved_at"] is not None


def resolve_alert(conn: sqlite3.Connection, key: str, now: datetime) -> None:
    with write_tx(conn):
        conn.execute("UPDATE alerts SET resolved_at = ? WHERE alert_key = ? AND resolved_at IS NULL", (iso(now), key))


def insert_calendar_version(conn: sqlite3.Connection, market: str, sessions: list, now: datetime) -> int:
    with write_tx(conn):
        cur = conn.execute("INSERT INTO calendar_versions (market, sessions, recorded_at) VALUES (?, ?, ?)",
                           (market, dumps(sessions), iso(now)))
    return cur.lastrowid


def _calendar(r: sqlite3.Row) -> dict:
    return {"version_id": r["version_id"], "market": r["market"], "sessions": json.loads(r["sessions"]),
            "recorded_at": parse_iso(r["recorded_at"])}


def calendar_version(conn: sqlite3.Connection, version_id: int) -> dict:
    return _calendar(conn.execute("SELECT * FROM calendar_versions WHERE version_id = ?", (version_id,)).fetchone())


def calendar_versions_since(conn: sqlite3.Connection, since: datetime) -> list[dict]:
    rows = conn.execute(
        """SELECT * FROM calendar_versions WHERE recorded_at >= ? OR version_id IN
             (SELECT MAX(version_id) FROM calendar_versions WHERE recorded_at < ? GROUP BY market)
           ORDER BY recorded_at, version_id""", (iso(since), iso(since))).fetchall()
    return [_calendar(r) for r in rows]


def latest_position_keys(conn: sqlite3.Connection, account_ids: list[str], now: datetime) -> set[InstrumentKey]:
    keys = set()
    for account_id in account_ids:
        run = latest_successful_run(conn, account_id, now, now)
        if run is None:
            continue
        for row in conn.execute("""SELECT i.kind, i.venue, i.symbol FROM position_snapshots p
                                   JOIN instruments i USING (instrument_id) WHERE p.run_id = ?""", (run["run_id"],)):
            keys.add(InstrumentKey(row["kind"], row["venue"], row["symbol"]))
    return keys


def committed_minutes(conn: sqlite3.Connection, since: datetime) -> list[datetime]:
    return [parse_iso(r["minute"]) for r in conn.execute(
        "SELECT DISTINCT minute FROM portfolio_snapshots WHERE minute >= ? ORDER BY minute", (iso(since),))]


def record_gap_range(conn: sqlite3.Connection, start: datetime, end: datetime, reason: str, now: datetime) -> None:
    with write_tx(conn):
        start = minute_floor(start)
        covered = conn.execute("SELECT MAX(to_minute) AS m FROM collection_gaps WHERE from_minute <= ? AND to_minute >= ?",
                               (iso(start), iso(start))).fetchone()["m"]
        if covered is not None:
            start = max(start, parse_iso(covered) + timedelta(minutes=1))
        if start > minute_floor(end):
            return
        conn.execute("INSERT INTO collection_gaps (from_minute, to_minute, reason, recorded_at) VALUES (?, ?, ?, ?)",
                     (iso(start), iso(minute_floor(end)), reason, iso(now)))


def save_isin_map(conn: sqlite3.Connection, mapping: dict[str, tuple[str, str] | None], now: datetime) -> int:
    current = {isin: (key.venue, key.symbol) if key else None for isin, (key, _) in isin_rows(conn, now).items()}
    changed = [(isin, iso(now), "stock" if value else None, value[0] if value else None, value[1] if value else None)
               for isin, value in mapping.items() if current.get(isin, "absent") != value]
    with write_tx(conn):
        conn.executemany("INSERT INTO isin_map (isin, recorded_at, kind, venue, symbol) VALUES (?, ?, ?, ?, ?)",
                         changed)
    return len(changed)


def isin_rows(conn: sqlite3.Connection, knowledge: datetime) -> dict[str, tuple[InstrumentKey | None, str]]:
    rows = conn.execute("""SELECT m.isin, m.kind, m.venue, m.symbol, m.recorded_at FROM isin_map m
                           JOIN (SELECT isin, MAX(recorded_at) AS r FROM isin_map WHERE recorded_at <= ?
                                 GROUP BY isin) l
                             ON l.isin = m.isin AND l.r = m.recorded_at""", (iso(knowledge),)).fetchall()
    return {r["isin"]: (InstrumentKey(r["kind"], r["venue"], r["symbol"]) if r["kind"] else None, r["recorded_at"])
            for r in rows}


def isin_keys(conn: sqlite3.Connection, knowledge: datetime) -> dict[str, InstrumentKey]:
    return {isin: key for isin, (key, _) in isin_rows(conn, knowledge).items() if key is not None}


def latest_classification_recorded(conn: sqlite3.Connection, knowledge: datetime) -> datetime | None:
    row = conn.execute("SELECT MAX(recorded_at) AS r FROM classifications WHERE recorded_at <= ?",
                       (iso(knowledge),)).fetchone()
    return parse_iso(row["r"]) if row["r"] else None
