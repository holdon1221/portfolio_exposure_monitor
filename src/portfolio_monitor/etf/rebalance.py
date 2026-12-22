from __future__ import annotations

import json
import logging
import re
import sqlite3
import tomllib
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from portfolio_monitor.etf.versions import FULL_SOURCES, UNMAPPED, weights
from portfolio_monitor.market.book import VENUE_MARKET
from portfolio_monitor.market.feeds import Session
from portfolio_monitor.models import dumps, iso, parse_iso
from portfolio_monitor.storage.db import write_tx

log = logging.getLogger("portfolio_monitor.rebalance")

DEFAULT_RULES = Path(__file__).with_name("rebalance_rules.toml")
MATCH_WINDOW = timedelta(days=7)
WEIGHT_TOLERANCE = Decimal("0.005")
HORIZON_MONTHS = 12
PENDING_SESSIONS, STALE_SESSIONS = 1, 3
TERMINAL = ("confirmed", "effective_unverifiable")
OUTCOMES = TERMINAL + ("pending_data", "stale", "evidence_withdrawn")
KEY_RE = re.compile(r"([a-z_]{1,16}):([A-Z0-9_]{1,16}):([A-Za-z0-9_.\-/]{1,32})")
DUPLICATE_RE = re.compile(r"~\d+$")
POSITION_RE = re.compile(r"(#\d+)?(~\d+)?$")
SECURITY_ID_RE = re.compile(r"[A-Z]{2}[A-Z0-9]{9}\d|[A-Z0-9]{8}\d")
MIN_TIME = datetime(2000, 1, 1, tzinfo=timezone.utc)
MAX_TIME = datetime(2100, 1, 1, tzinfo=timezone.utc)
URL_RE = re.compile(r"https://[!-~]+")
HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?)+")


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
    market: str


def load_rules(path: Path = DEFAULT_RULES) -> list[Rule]:
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    out = []
    for item in data.get("rule", []):
        months = tuple(int(m) for m in item["months"])
        if not months or any(not 1 <= m <= 12 for m in months) or not 0 <= item["weekday"] <= 6 \
                or item["nth"] not in (1, 2, 3, 4, -1) or item["market"] not in VENUE_MARKET.values():
            raise ValueError(f"invalid rebalance rule for {item.get('index_id')}")
        out.append(Rule(item["index_id"], months, item["weekday"], item["nth"],
                        time.fromisoformat(item["close_local"]), ZoneInfo(item["timezone"]), item["market"]))
    return out


def nth_weekday(year: int, month: int, weekday: int, nth: int) -> date:
    if nth == -1:
        last = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
        return last - timedelta(days=(last.weekday() - weekday) % 7)
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (nth - 1))


def sessions_at(conn, market: str | None, knowledge: datetime) -> list[Session]:
    if market is None:
        return []
    by_day: dict = {}
    for row in conn.execute("""SELECT sessions FROM calendar_versions WHERE market = ? AND recorded_at <= ?
                               ORDER BY recorded_at, version_id""", (market, iso(knowledge))):
        listed = [Session(parse_iso(s), parse_iso(e)) for s, e in json.loads(row["sessions"])]
        if not listed:
            continue
        first, last = min(s.start for s in listed).date(), max(s.start for s in listed).date()
        for day in [d for d in by_day if first <= d <= last]:
            del by_day[day]
        for s in listed:
            by_day[s.start.date()] = s
    return [by_day[d] for d in sorted(by_day)]


def rule_estimates(rule: Rule, now: datetime, sessions: list[Session] = ()) -> list[datetime]:
    closes = {s.start.astimezone(rule.tz).date(): s.end for s in sessions}
    covered = (min(closes), max(closes)) if closes else None
    out = []
    for offset in range(HORIZON_MONTHS + 1):
        year, month = now.year + (now.month - 1 + offset) // 12, (now.month - 1 + offset) % 12 + 1
        if month not in rule.months:
            continue
        day = nth_weekday(year, month, rule.weekday, rule.nth)
        if covered and covered[0] <= day <= covered[1] and day not in closes:
            earlier = [d for d in closes if d < day]
            day = max(earlier) if earlier else day
        at = closes.get(day) or datetime.combine(day, rule.close_local, rule.tz).astimezone(timezone.utc)
        if at >= now - MATCH_WINDOW:
            out.append(at)
    return out


def _observe(conn, event_id: int, kind: str, observed_at: datetime, now: datetime, evidence: dict,
             announced_at=None, effective_at=None, changes=None, source_url=None) -> int:
    cur = conn.execute(
        """INSERT INTO rebalance_observations (event_id, observed_at, recorded_at, kind, announced_at, effective_at,
             announced_changes, source_url, evidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (event_id, iso(observed_at), iso(now), kind, iso(announced_at) if announced_at else None,
         iso(effective_at) if effective_at else None, dumps(changes) if changes is not None else None, source_url,
         dumps(evidence)))
    return cur.lastrowid


def _event(conn, subject: str, kind: str, estimate: datetime, now: datetime) -> tuple[int, bool]:
    row = conn.execute("""SELECT event_id FROM rebalance_events WHERE subject_id = ? AND kind = ? AND
                          scheduled_at_estimate = ?""", (subject, kind, iso(estimate))).fetchone()
    if row is not None:
        return row["event_id"], False
    cur = conn.execute("""INSERT INTO rebalance_events (subject_id, kind, scheduled_at_estimate, created_at)
                          VALUES (?, ?, ?, ?)""", (subject, kind, iso(estimate), iso(now)))
    return cur.lastrowid, True


def _latest_estimates(conn, subject: str, tz: ZoneInfo) -> dict:
    out = {}
    for r in conn.execute("""SELECT e.event_id, e.scheduled_at_estimate, o.effective_at FROM rebalance_events e
                             LEFT JOIN rebalance_observations o ON o.event_id = e.event_id
                               AND o.kind = 'scheduled_estimate'
                             WHERE e.subject_id = ? AND e.kind = 'scheduled'
                             ORDER BY e.event_id, o.recorded_at, o.observation_id""", (subject,)):
        estimate = parse_iso(r["effective_at"] or r["scheduled_at_estimate"])
        nominal = parse_iso(r["scheduled_at_estimate"]).astimezone(tz)
        out[(nominal.year, nominal.month)] = (r["event_id"], estimate)
    return out


def expand_rules(conn: sqlite3.Connection, rules: list[Rule], now: datetime) -> None:
    with write_tx(conn):
        for rule in rules:
            existing = _latest_estimates(conn, rule.index_id, rule.tz)
            for estimate in rule_estimates(rule, now, sessions_at(conn, rule.market, now)):
                local = estimate.astimezone(rule.tz)
                known = existing.get((local.year, local.month))
                if known is None:
                    event_id, _ = _event(conn, rule.index_id, "scheduled", estimate, now)
                    _observe(conn, event_id, "scheduled_estimate", now, now, {"rule": rule.index_id},
                             effective_at=estimate)
                elif known[1] != estimate:
                    _observe(conn, known[0], "scheduled_estimate", now, now,
                             {"rule": rule.index_id, "revised_from": iso(known[1])}, effective_at=estimate)


def _scheduled_near(conn, subject: str, at: datetime) -> int | None:
    rows = conn.execute("""SELECT event_id, scheduled_at_estimate FROM rebalance_events
                           WHERE subject_id = ? AND kind = 'scheduled'""", (subject,)).fetchall()
    near = [(abs(parse_iso(r["scheduled_at_estimate"]) - at), r["event_id"]) for r in rows
            if abs(parse_iso(r["scheduled_at_estimate"]) - at) <= MATCH_WINDOW]
    return min(near)[1] if near else None


def _event_for(conn, subject: str, at: datetime, now: datetime) -> int:
    event_id = _scheduled_near(conn, subject, at)
    return event_id if event_id is not None else _event(conn, subject, "unscheduled", at, now)[0]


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


def _timestamp(raw: dict, field: str) -> datetime:
    value = raw.get(field)
    if not isinstance(value, str) or len(value) > 40:
        raise AnnouncementError(f"{field} must be an ISO time string with a UTC offset")
    try:
        parsed = parse_iso(value)
        parse_iso(iso(parsed))
    except (ValueError, OverflowError):
        raise AnnouncementError(f"{field} must be an ISO time string with a UTC offset") from None
    if not MIN_TIME <= parsed < MAX_TIME:
        raise AnnouncementError(f"{field} is out of range")
    return parsed


def parse_announcement(data: bytes) -> dict:
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise AnnouncementError("announcement must be UTF-8 JSON") from None
    if not isinstance(raw, dict) or set(raw) - {"subject", "announced_at", "effective_at", "source_url",
                                                "additions", "deletions", "weights"}:
        raise AnnouncementError("unexpected announcement fields")
    announced, effective = _timestamp(raw, "announced_at"), _timestamp(raw, "effective_at")
    subject = raw.get("subject")
    if not isinstance(subject, str) or not 0 < len(subject) <= 64:
        raise AnnouncementError("subject must be an index id or an instrument key")
    url = raw.get("source_url")
    try:
        parts = urlsplit(url) if isinstance(url, str) and len(url) <= 500 and URL_RE.fullmatch(url) else None
        host = parts.hostname if parts else None
    except ValueError:
        parts = host = None
    if parts is None or parts.scheme != "https" or not host or not HOST_RE.fullmatch(host):
        raise AnnouncementError("source_url must be an https URL with a host")
    changes = {f: _change_list(raw.get(f, []), f) for f in ("additions", "deletions", "weights")}
    if not any(changes.values()):
        raise AnnouncementError("announcement lists no changes")
    return {"subject": subject, "announced_at": announced, "effective_at": effective, "source_url": url,
            "changes": changes}


def record_announcement(conn: sqlite3.Connection, ann: dict, now: datetime) -> tuple[int, bool]:
    with write_tx(conn):
        for row in conn.execute("""SELECT o.event_id, o.announced_at, o.effective_at, o.announced_changes, o.source_url
                                   FROM rebalance_observations o JOIN rebalance_events e USING (event_id)
                                   WHERE e.subject_id = ? AND o.kind = 'announced'""", (ann["subject"],)):
            if (row["announced_at"], row["effective_at"], row["source_url"]) == \
                    (iso(ann["announced_at"]), iso(ann["effective_at"]), ann["source_url"]) \
                    and json.loads(row["announced_changes"]) == ann["changes"]:
                return row["event_id"], False
        event_id = _event_for(conn, ann["subject"], ann["effective_at"], now)
        _observe(conn, event_id, "announced", ann["announced_at"], now, {}, ann["announced_at"],
                 ann["effective_at"], ann["changes"], ann["source_url"])
    return event_id, True


def _funds(conn, subject: str) -> list[sqlite3.Row]:
    match = KEY_RE.fullmatch(subject)
    if match:
        return conn.execute("SELECT instrument_id, venue FROM instruments WHERE kind = ? AND venue = ? AND symbol = ?",
                            match.groups()).fetchall()
    return conn.execute("""SELECT i.instrument_id, i.venue FROM etf_metadata m JOIN instruments i USING (instrument_id)
                           WHERE m.index_id = ?""", (subject,)).fetchall()


def _dec(value) -> Decimal | None:
    return None if value is None else Decimal(value)


def holdings_of(conn, version) -> dict[str, Decimal]:
    out = {}
    for r in conn.execute("""SELECT h.*, i.kind AS ikind, i.venue, i.symbol FROM etf_holdings h LEFT JOIN instruments i
                             ON i.instrument_id = h.component_instrument_id WHERE h.version_id = ?""",
                          (version["version_id"],)):
        exposure, _ = weights(r["kind"], _dec(r["weight"]), _dec(r["market_value"]), _dec(r["notional"]),
                              _dec(r["quantity"]), _dec(r["price"]), r["currency"], _dec(r["fx_rate"]),
                              _dec(version["fund_net_assets"]), version["currency"])
        key = f"{r['ikind']}:{r['venue']}:{r['symbol']}" if r["ikind"] else \
            f"cash:{r['component_key']}" if r["kind"] == "cash" else f"unresolved:{r['component_key']}"
        if r["kind"] == "derivative" and (r["raw_name"] or "").startswith(UNMAPPED):
            exposure = None
        if exposure is None or (key in out and out[key] is None):
            out[key] = None
        else:
            out[key] = out.get(key, Decimal(0)) + exposure
    return out


def constituents(conn, version_id: int) -> dict[str, str]:
    out = {}
    for r in conn.execute("""SELECT h.component_key, i.kind, i.venue, i.symbol FROM etf_holdings h LEFT JOIN instruments i
                             ON i.instrument_id = h.component_instrument_id WHERE h.version_id = ? AND h.kind != 'cash'
                             AND (h.kind != 'derivative' OR h.component_instrument_id IS NOT NULL)
                             ORDER BY h.component_key""", (version_id,)):
        base = component = (DUPLICATE_RE if r["kind"] else POSITION_RE).sub("", r["component_key"])
        number = 1
        while component in out:
            number += 1
            component = f"{base} ({number})"
        out[component] = f"{r['kind']}:{r['venue']}:{r['symbol']}" if r["kind"] else f"unresolved:{component}"
    return out


def constituent_change(conn, previous_id: int, version_id: int) -> tuple[list[str], list[str]]:
    before, after = constituents(conn, previous_id), constituents(conn, version_id)

    def missing(rows: dict[str, str], other: dict[str, str]) -> list[str]:
        labels = set(other.values())
        return sorted({label for component, label in rows.items() if label not in labels and not (
            component in other and (SECURITY_ID_RE.fullmatch(component) or label.startswith("unresolved:")
                                    or other[component].startswith("unresolved:")))})
    return missing(after, before), missing(before, after)


def match_version(changes: dict, version, held: dict[str, Decimal]) -> tuple[str, dict]:
    full = version["source_kind"] in FULL_SOURCES and not any(k.startswith("unresolved:") for k in held)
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
        elif key in held:
            mismatched.append(f"delete:{key}")
        else:
            (matched if full else unverified).append(f"delete:{key}")
    weights_unresolved = False
    for item in changes["weights"]:
        key = item.get("instrument")
        if key is None:
            unresolved.append(item["name"])
            weights_unresolved = True
        elif key in held and held[key] is None:
            unresolved.append(key)
            weights_unresolved = True
        elif key in held and abs(held[key] - Decimal(item["weight"])) <= WEIGHT_TOLERANCE:
            matched.append(f"weight:{key}")
        else:
            mismatched.append(f"weight:{key}")
    evidence = {"version_id": version["version_id"], "source_kind": version["source_kind"], "matched": matched,
                "unverified": unverified, "unresolved": unresolved}
    if mismatched:
        return "mismatch", {**evidence, "mismatched": mismatched}
    if matched and not weights_unresolved and not unverified:
        return "confirmed", evidence
    return "incomplete", evidence


def _structurally_unverifiable(changes: dict) -> bool:
    resolvable = [i for f in ("additions", "deletions", "weights") for i in changes[f] if "instrument" in i]
    return not resolvable or any("instrument" not in i for i in changes["weights"])


def _as_of_close(version, sessions: list[Session]) -> datetime | None:
    day = date.fromisoformat(version["as_of_date"])
    for s in sessions:
        if s.start.date() == day or s.end.date() == day:
            return s.end
    return None


def status_of(observations, now: datetime) -> str:
    rows = [o for o in observations if parse_iso(o["recorded_at"]) <= now]
    announcements = [o for o in rows if o["kind"] == "announced"]
    if not announcements:
        if any(o["kind"] == "scheduled_estimate" for o in rows):
            return "scheduled_estimate"
        return "observed_change" if rows else "unknown"
    latest = announcements[-1]
    linked = [o for o in rows if o["kind"] in OUTCOMES
              and json.loads(o["evidence"]).get("announcement_id") == latest["observation_id"]]
    withdrawn = [i for i, o in enumerate(linked) if o["kind"] == "evidence_withdrawn"]
    linked = linked[withdrawn[-1] + 1:] if withdrawn else linked
    terminal = [o for o in linked if o["kind"] in TERMINAL]
    if terminal:
        return terminal[-1]["kind"]
    if linked:
        return linked[-1]["kind"]
    return "effective_announced" if parse_iso(latest["effective_at"]) <= now else "announced"


def _evaluate_event(conn, event, now: datetime) -> None:
    observations = conn.execute("""SELECT * FROM rebalance_observations WHERE event_id = ? AND recorded_at <= ?
                                   ORDER BY recorded_at, observation_id""", (event["event_id"], iso(now))).fetchall()
    current = status_of(observations, now)
    if current == "confirmed":
        confirmed = [o for o in observations if o["kind"] == "confirmed"][-1]
        evidence = json.loads(confirmed["evidence"])
        superseded = conn.execute("""SELECT 1 FROM etf_versions c JOIN etf_versions v
                                     ON v.version_id = c.supersedes_version_id AND v.origin = c.origin
                                     WHERE c.supersedes_version_id = ?
                                     AND c.completeness != 'failed' AND c.recorded_at <= ?""",
                                  (evidence.get("version_id"), iso(now))).fetchone()
        if superseded is None:
            return
        with write_tx(conn):
            _observe(conn, event["event_id"], "evidence_withdrawn", now, now,
                     {"version_id": evidence.get("version_id"), "announcement_id": evidence.get("announcement_id")})
        observations = conn.execute("""SELECT * FROM rebalance_observations WHERE event_id = ? AND recorded_at <= ?
                                       ORDER BY recorded_at, observation_id""",
                                    (event["event_id"], iso(now))).fetchall()
        current = status_of(observations, now)
    if current in TERMINAL or current in ("scheduled_estimate", "observed_change", "unknown", "announced"):
        return
    ann = [o for o in observations if o["kind"] == "announced"][-1]
    effective = parse_iso(ann["effective_at"])
    changes = json.loads(ann["announced_changes"])
    outcome, examined, markets = None, False, set()
    for fund in _funds(conn, event["subject_id"]):
        markets.add(fund["venue"])
        sessions = sessions_at(conn, VENUE_MARKET.get(fund["venue"]), now)
        for version in conn.execute(
                """SELECT * FROM etf_versions v WHERE etf_id = ? AND completeness != 'failed' AND as_of_date >= ?
                     AND recorded_at <= ? AND NOT EXISTS (SELECT 1 FROM etf_versions c
                       WHERE c.supersedes_version_id = v.version_id AND c.origin = v.origin
                         AND c.completeness != 'failed'
                         AND c.recorded_at <= ?)
                   ORDER BY as_of_date, recorded_at, version_id""",
                (fund["instrument_id"], effective.date().isoformat(), iso(now), iso(now))).fetchall():
            close = _as_of_close(version, sessions)
            if close is None and not effective.date().isoformat() < version["as_of_date"] < now.date().isoformat() \
                    or close is not None and not effective <= close <= now:
                continue
            examined = True
            result, evidence = match_version(changes, version, holdings_of(conn, version))
            if result == "confirmed":
                outcome = ("confirmed", evidence, parse_iso(version["retrieved_at"]))
                break
        if outcome:
            break
    if outcome is None and examined and _structurally_unverifiable(changes):
        outcome = ("effective_unverifiable", {"unresolved": [i.get("name") for f in changes.values() for i in f
                                                               if "instrument" not in i]}, now)
    with write_tx(conn):
        if outcome is not None:
            _observe(conn, event["event_id"], outcome[0], outcome[2], now,
                     {**outcome[1], "announcement_id": ann["observation_id"]}, effective_at=effective)
            return
        market = next((VENUE_MARKET[v] for v in sorted(markets) if v in VENUE_MARKET), None)
        passed = sum(1 for s in sessions_at(conn, market, now) if s.start > effective and s.end <= now)
        target = "stale" if passed >= STALE_SESSIONS else "pending_data" if passed >= PENDING_SESSIONS else None
        if target and target != current:
            _observe(conn, event["event_id"], target, now, now,
                     {"sessions_after_effective": passed, "announcement_id": ann["observation_id"]},
                     effective_at=effective)


def evaluate(conn: sqlite3.Connection, now: datetime) -> None:
    for event in conn.execute("SELECT * FROM rebalance_events ORDER BY event_id").fetchall():
        try:
            _evaluate_event(conn, event, now)
        except (ValueError, KeyError, TypeError, ArithmeticError, json.JSONDecodeError) as exc:
            log.warning("rebalance event %s skipped (%s)", event["event_id"], type(exc).__name__)


def observe_changes(conn: sqlite3.Connection, now: datetime) -> None:
    funds = conn.execute("""SELECT DISTINCT v.etf_id, i.kind, i.venue, i.symbol, m.index_id FROM etf_versions v
                            JOIN instruments i ON i.instrument_id = v.etf_id
                            LEFT JOIN etf_metadata m ON m.instrument_id = v.etf_id""").fetchall()
    filing = {r["version_id"]: (r["etf_id"], r["as_of_date"]) for r in
              conn.execute("SELECT version_id, etf_id, as_of_date FROM etf_versions")}
    seen, recorded = set(), {}
    for r in conn.execute("""SELECT evidence FROM rebalance_observations WHERE kind = 'observed_change'
                             ORDER BY recorded_at, observation_id"""):
        evidence = json.loads(r["evidence"])
        seen.add(evidence.get("version_id"))
        recorded[filing.get(evidence.get("version_id"))] = evidence.get("previous_version_id"), \
            evidence.get("version_id")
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
            change = constituent_change(conn, previous["version_id"], version["version_id"])
            known = recorded.get((version["etf_id"], version["as_of_date"]))
            if not any(change) or known and constituent_change(conn, *known) == change:
                continue
            with write_tx(conn):
                event_id = _event_for(conn, subject, parse_iso(version["effective_at"]), now)
                observed = max(parse_iso(version["retrieved_at"]), parse_iso(previous["retrieved_at"]))
                _observe(conn, event_id, "observed_change", observed, now,
                         {"version_id": version["version_id"], "previous_version_id": previous["version_id"],
                          "added": change[0], "removed": change[1]})
            seen.add(version["version_id"])


def carried_forward(conn: sqlite3.Connection, version, boundary: datetime, knowledge: datetime) -> bool:
    row = conn.execute("SELECT kind, venue, symbol FROM instruments WHERE instrument_id = ?",
                       (version["etf_id"],)).fetchone()
    if row is None:
        return False
    index_id = version["index_id"]
    subjects = [f"{row['kind']}:{row['venue']}:{row['symbol']}"] + ([index_id] if index_id else [])
    for event in conn.execute(f"""SELECT event_id FROM rebalance_events
                                  WHERE subject_id IN ({','.join('?' * len(subjects))})""", subjects):
        observations = conn.execute("""SELECT * FROM rebalance_observations WHERE event_id = ? AND recorded_at <= ?
                                       ORDER BY recorded_at, observation_id""",
                                    (event["event_id"], iso(knowledge))).fetchall()
        if status_of(observations, min(boundary, knowledge)) in ("pending_data", "stale"):
            return True
    return False


def maintain(conn: sqlite3.Connection, rules: list[Rule], now: datetime) -> None:
    expand_rules(conn, rules, now)
    observe_changes(conn, now)
    evaluate(conn, now)
