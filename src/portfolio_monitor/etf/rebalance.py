from __future__ import annotations

import json
import re
import sqlite3
import tomllib
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from portfolio_monitor.etf.versions import FULL_SOURCES, weights
from portfolio_monitor.market.book import VENUE_MARKET
from portfolio_monitor.market.feeds import Session
from portfolio_monitor.models import dumps, iso, parse_iso
from portfolio_monitor.storage.db import write_tx

DEFAULT_RULES = Path(__file__).with_name("rebalance_rules.toml")
MATCH_WINDOW = timedelta(days=7)
WEIGHT_TOLERANCE = Decimal("0.005")
HORIZON_MONTHS = 12
PENDING_SESSIONS, STALE_SESSIONS = 1, 3
TERMINAL = ("confirmed", "effective_unverifiable")
STATUS_KINDS = ("scheduled_estimate", "announced", "pending_data", "stale") + TERMINAL
KEY_RE = re.compile(r"([a-z_]{1,16}):([A-Z0-9_]{1,16}):([A-Za-z0-9_.\-/]{1,32})")


class AnnouncementError(ValueError):
    pass


@dataclass(frozen=True)
class Rule:
    index_id: str
    months: tuple[int, ...]
    weekday: int
    nth: int
    close_local: time
    tz: ZoneInfo


def load_rules(path: Path = DEFAULT_RULES) -> list[Rule]:
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    out = []
    for item in data.get("rule", []):
        months = tuple(int(m) for m in item["months"])
        if not months or any(not 1 <= m <= 12 for m in months) or not 0 <= item["weekday"] <= 6 \
                or item["nth"] not in (1, 2, 3, 4, -1):
            raise ValueError(f"invalid rebalance rule for {item.get('index_id')}")
        out.append(Rule(item["index_id"], months, item["weekday"], item["nth"],
                        time.fromisoformat(item["close_local"]), ZoneInfo(item["timezone"])))
    return out


def nth_weekday(year: int, month: int, weekday: int, nth: int) -> date:
    if nth == -1:
        last = (date(year + month // 12, month % 12 + 1, 1)) - timedelta(days=1)
        return last - timedelta(days=(last.weekday() - weekday) % 7)
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (nth - 1))


def rule_estimates(rule: Rule, now: datetime) -> list[datetime]:
    out = []
    for offset in range(HORIZON_MONTHS + 1):
        year, month = now.year + (now.month - 1 + offset) // 12, (now.month - 1 + offset) % 12 + 1
        if month not in rule.months:
            continue
        day = nth_weekday(year, month, rule.weekday, rule.nth)
        at = datetime.combine(day, rule.close_local, rule.tz).astimezone(timezone.utc)
        if at >= now - MATCH_WINDOW:
            out.append(at)
    return out


def _observe(conn, event_id: int, kind: str, observed_at: datetime, now: datetime, evidence: dict,
             announced_at=None, effective_at=None, changes=None, source_url=None) -> None:
    conn.execute(
        """INSERT INTO rebalance_observations (event_id, observed_at, recorded_at, kind, announced_at, effective_at,
             announced_changes, source_url, evidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (event_id, iso(observed_at), iso(now), kind, iso(announced_at) if announced_at else None,
         iso(effective_at) if effective_at else None, dumps(changes) if changes is not None else None, source_url,
         dumps(evidence)))


def _event(conn, subject: str, kind: str, estimate: datetime, now: datetime) -> tuple[int, bool]:
    row = conn.execute("""SELECT event_id FROM rebalance_events WHERE subject_id = ? AND kind = ? AND
                          scheduled_at_estimate = ?""", (subject, kind, iso(estimate))).fetchone()
    if row is not None:
        return row["event_id"], False
    cur = conn.execute("""INSERT INTO rebalance_events (subject_id, kind, scheduled_at_estimate, created_at)
                          VALUES (?, ?, ?, ?)""", (subject, kind, iso(estimate), iso(now)))
    return cur.lastrowid, True


def expand_rules(conn: sqlite3.Connection, rules: list[Rule], now: datetime) -> None:
    with write_tx(conn):
        for rule in rules:
            for estimate in rule_estimates(rule, now):
                event_id, created = _event(conn, rule.index_id, "scheduled", estimate, now)
                if created:
                    _observe(conn, event_id, "scheduled_estimate", now, now, {"rule": rule.index_id})


def _nearest_event(conn, subject: str, at: datetime) -> int | None:
    rows = conn.execute("SELECT event_id, scheduled_at_estimate FROM rebalance_events WHERE subject_id = ?",
                        (subject,)).fetchall()
    near = [(abs(parse_iso(r["scheduled_at_estimate"]) - at), r["event_id"]) for r in rows
            if abs(parse_iso(r["scheduled_at_estimate"]) - at) <= MATCH_WINDOW]
    return min(near)[1] if near else None


def _change_list(items, field: str) -> list[dict]:
    if not isinstance(items, list) or len(items) > 5000:
        raise AnnouncementError(f"{field} must be a list")
    out = []
    for item in items:
        if not isinstance(item, dict) or set(item) - {"instrument", "name", "weight"}:
            raise AnnouncementError(f"{field} entries must be objects with instrument, name or weight")
        entry = {}
        if "instrument" in item:
            if not isinstance(item["instrument"], str) or not KEY_RE.fullmatch(item["instrument"]):
                raise AnnouncementError(f"{field}: instrument must look like kind:VENUE:SYMBOL")
            entry["instrument"] = item["instrument"]
        if "name" in item:
            if not isinstance(item["name"], str) or not 0 < len(item["name"]) <= 200:
                raise AnnouncementError(f"{field}: name must be a short string")
            entry["name"] = item["name"]
        if not entry:
            raise AnnouncementError(f"{field}: each entry needs an instrument or a name")
        if "weight" in item:
            if field != "weights" or not isinstance(item["weight"], str) \
                    or not re.fullmatch(r"\d{1,3}(\.\d{1,12})?", item["weight"]) or Decimal(item["weight"]) > 1:
                raise AnnouncementError("weights: weight must be a fraction string such as \"0.05\"")
            entry["weight"] = item["weight"]
        elif field == "weights":
            raise AnnouncementError("weights entries need a weight")
        out.append(entry)
    return out


def parse_announcement(data: bytes) -> dict:
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise AnnouncementError("announcement must be UTF-8 JSON") from None
    if not isinstance(raw, dict) or set(raw) - {"subject", "announced_at", "effective_at", "source_url",
                                                "additions", "deletions", "weights"}:
        raise AnnouncementError("unexpected announcement fields")
    try:
        announced, effective = parse_iso(raw["announced_at"]), parse_iso(raw["effective_at"])
    except (KeyError, TypeError, ValueError):
        raise AnnouncementError("announced_at and effective_at must be ISO times with a UTC offset") from None
    subject = raw.get("subject")
    if not isinstance(subject, str) or not 0 < len(subject) <= 64:
        raise AnnouncementError("subject must be an index id or an instrument key")
    url = raw.get("source_url")
    if url is not None and (not isinstance(url, str) or not url.startswith("https://") or len(url) > 500):
        raise AnnouncementError("source_url must be an https URL")
    changes = {f: _change_list(raw.get(f, []), f) for f in ("additions", "deletions", "weights")}
    if not any(changes.values()):
        raise AnnouncementError("announcement lists no changes")
    return {"subject": subject, "announced_at": announced, "effective_at": effective, "source_url": url,
            "changes": changes}


def record_announcement(conn: sqlite3.Connection, ann: dict, now: datetime) -> int:
    with write_tx(conn):
        event_id = _nearest_event(conn, ann["subject"], ann["effective_at"])
        if event_id is None:
            event_id, _ = _event(conn, ann["subject"], "unscheduled", ann["effective_at"], now)
        _observe(conn, event_id, "announced", ann["announced_at"], now, {}, ann["announced_at"],
                 ann["effective_at"], ann["changes"], ann["source_url"])
    return event_id


def _sessions(conn, market: str | None, knowledge: datetime) -> list[Session]:
    if market is None:
        return []
    found = set()
    for row in conn.execute("SELECT sessions FROM calendar_versions WHERE market = ? AND recorded_at <= ?",
                            (market, iso(knowledge))):
        found.update((parse_iso(s), parse_iso(e)) for s, e in json.loads(row["sessions"]))
    return [Session(s, e) for s, e in sorted(found)]


def _funds(conn, subject: str) -> list[sqlite3.Row]:
    match = KEY_RE.fullmatch(subject)
    if match:
        return conn.execute("SELECT instrument_id, venue FROM instruments WHERE kind = ? AND venue = ? AND symbol = ?",
                            match.groups()).fetchall()
    return conn.execute("""SELECT i.instrument_id, i.venue FROM etf_metadata m JOIN instruments i USING (instrument_id)
                           WHERE m.index_id = ?""", (subject,)).fetchall()


def _holdings(conn, version) -> dict[str, Decimal]:
    out = {}
    for r in conn.execute("""SELECT h.*, i.kind AS ikind, i.venue, i.symbol FROM etf_holdings h JOIN instruments i
                             ON i.instrument_id = h.component_instrument_id WHERE h.version_id = ?""",
                          (version["version_id"],)):
        exposure, _ = weights(r["kind"], Decimal(r["weight"]) if r["weight"] else None,
                              Decimal(r["market_value"]) if r["market_value"] else None,
                              Decimal(r["notional"]) if r["notional"] else None,
                              Decimal(r["quantity"]) if r["quantity"] else None,
                              Decimal(r["price"]) if r["price"] else None, r["currency"],
                              Decimal(r["fx_rate"]) if r["fx_rate"] else None,
                              Decimal(version["fund_net_assets"]) if version["fund_net_assets"] else None,
                              version["currency"])
        out[f"{r['ikind']}:{r['venue']}:{r['symbol']}"] = exposure or Decimal(0)
    return out


def match_version(changes: dict, version, held: dict[str, Decimal]) -> tuple[str, dict]:
    full = version["source_kind"] in FULL_SOURCES
    matched, mismatched, unverified, unresolved = [], [], [], []
    for item in changes["additions"]:
        key = item.get("instrument")
        if key is None:
            unresolved.append(item["name"])
        else:
            (matched if key in held else mismatched).append(f"add:{key}")
    for item in changes["deletions"]:
        key = item.get("instrument")
        if key is None:
            unresolved.append(item["name"])
        elif not full:
            unverified.append(f"delete:{key}")
        else:
            (mismatched if key in held else matched).append(f"delete:{key}")
    for item in changes["weights"]:
        key = item.get("instrument")
        if key is None:
            unresolved.append(item["name"])
        elif key in held and abs(held[key] - Decimal(item["weight"])) <= WEIGHT_TOLERANCE:
            matched.append(f"weight:{key}")
        else:
            mismatched.append(f"weight:{key}")
    evidence = {"version_id": version["version_id"], "source_kind": version["source_kind"], "matched": matched,
                "unverified": unverified, "unresolved": unresolved}
    if mismatched:
        return "mismatch", {**evidence, "mismatched": mismatched}
    return ("confirmed" if matched else "effective_unverifiable"), evidence


def _status_rows(conn, event_id: int) -> list[sqlite3.Row]:
    return conn.execute("""SELECT * FROM rebalance_observations WHERE event_id = ?
                           ORDER BY recorded_at, observation_id""", (event_id,)).fetchall()


def status_of(observations, now: datetime) -> str:
    status = None
    announced = None
    for o in observations:
        if o["kind"] in STATUS_KINDS:
            status = o["kind"]
        if o["kind"] == "announced":
            announced = o
    if status is None:
        return "observed_change" if observations else "unknown"
    if status == "announced" and parse_iso(announced["effective_at"]) <= now:
        return "effective_announced"
    return status


def evaluate(conn: sqlite3.Connection, now: datetime) -> None:
    events = conn.execute("SELECT * FROM rebalance_events").fetchall()
    for event in events:
        observations = _status_rows(conn, event["event_id"])
        current = status_of(observations, now)
        announced = [o for o in observations if o["kind"] == "announced"]
        if current in TERMINAL or not announced:
            continue
        ann = announced[-1]
        effective = parse_iso(ann["effective_at"])
        if effective > now:
            continue
        changes = json.loads(ann["announced_changes"])
        outcome = None
        markets = set()
        for fund in _funds(conn, event["subject_id"]):
            markets.add(fund["venue"])
            versions = conn.execute(
                """SELECT * FROM etf_versions WHERE etf_id = ? AND completeness != 'failed' AND as_of_date >= ?
                     AND recorded_at <= ? ORDER BY as_of_date, recorded_at, version_id""",
                (fund["instrument_id"], effective.date().isoformat(), iso(now))).fetchall()
            for version in versions:
                result, evidence = match_version(changes, version, _holdings(conn, version))
                if result != "mismatch":
                    outcome = (result, evidence, parse_iso(version["recorded_at"]))
                    break
            if outcome and outcome[0] == "confirmed":
                break
        with write_tx(conn):
            if outcome is not None:
                _observe(conn, event["event_id"], outcome[0], outcome[2], now, outcome[1],
                         effective_at=effective)
                continue
            market = next((VENUE_MARKET[v] for v in sorted(markets) if v in VENUE_MARKET), None)
            passed = sum(1 for s in _sessions(conn, market, now) if s.start > effective and s.end <= now)
            target = "stale" if passed >= STALE_SESSIONS else "pending_data" if passed >= PENDING_SESSIONS else None
            if target and target != current:
                _observe(conn, event["event_id"], target, now, now, {"sessions_after_effective": passed},
                         effective_at=effective)


def observe_changes(conn: sqlite3.Connection, now: datetime) -> None:
    funds = conn.execute("""SELECT DISTINCT v.etf_id, i.kind, i.venue, i.symbol, m.index_id FROM etf_versions v
                            JOIN instruments i ON i.instrument_id = v.etf_id
                            LEFT JOIN etf_metadata m ON m.instrument_id = v.etf_id""").fetchall()
    seen = {json.loads(r["evidence"]).get("version_id") for r in
            conn.execute("SELECT evidence FROM rebalance_observations WHERE kind = 'observed_change'")}
    for fund in funds:
        rows = conn.execute(
            """SELECT * FROM etf_versions WHERE etf_id = ? AND completeness = 'complete' AND recorded_at <= ?
               ORDER BY as_of_date, recorded_at, version_id""", (fund["etf_id"], iso(now))).fetchall()
        latest: dict[str, sqlite3.Row] = {}
        for row in rows:
            latest[row["as_of_date"]] = row
        ordered = [latest[d] for d in sorted(latest)]
        subject = fund["index_id"] or f"{fund['kind']}:{fund['venue']}:{fund['symbol']}"
        for previous, version in zip(ordered, ordered[1:]):
            if version["version_id"] in seen:
                continue
            before, after = set(_holdings(conn, previous)), set(_holdings(conn, version))
            if before == after:
                continue
            effective = parse_iso(version["effective_at"])
            with write_tx(conn):
                event_id = _nearest_event(conn, subject, effective)
                if event_id is None:
                    event_id, _ = _event(conn, subject, "unscheduled", effective, now)
                _observe(conn, event_id, "observed_change", parse_iso(version["recorded_at"]), now,
                         {"version_id": version["version_id"], "previous_version_id": previous["version_id"],
                          "added": sorted(after - before), "removed": sorted(before - after)})
            seen.add(version["version_id"])


def maintain(conn: sqlite3.Connection, rules: list[Rule], now: datetime) -> None:
    expand_rules(conn, rules, now)
    observe_changes(conn, now)
    evaluate(conn, now)

