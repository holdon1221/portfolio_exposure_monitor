from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from portfolio_monitor.exposure.valuation import Market, Quote
from portfolio_monitor.market.feeds import Batch, Entry, Session, key_string
from portfolio_monitor.models import InstrumentKey, iso, parse_iso
from portfolio_monitor.storage import repo

LIVE_WINDOW = timedelta(minutes=5)
CLOSE_GRACE = timedelta(minutes=5)
VENUE_MARKET = {"XKRX": "KR", "US": "US"}
SOURCE_PRIORITY = {"toss": 0, "okx": 0, "upbit": 0}
TRIM_EVERY = 100
ONE = Decimal(1)


class ReplayRequired(LookupError):
    pass


@dataclass(frozen=True)
class Stored:
    entry: Entry
    source: str
    observed_at: datetime
    recorded_at: datetime
    received_at: datetime
    batch_id: int

    @property
    def rank(self) -> tuple[datetime, datetime, int]:
        return self.observed_at, self.recorded_at, self.batch_id


def to_payload(batch: Batch) -> dict:
    return {k: [str(e.price), e.currency, iso(e.quote_time) if e.quote_time else None]
            for k, e in sorted(batch.entries.items())}


def from_payload(payload: dict) -> dict[str, Entry]:
    return {k: Entry(Decimal(v[0]), v[1], parse_iso(v[2]) if v[2] else None) for k, v in payload.items()}


class QuoteBook:
    def __init__(self):
        self._rows: dict[tuple[str, str], list[Stored]] = {}
        self.floor: datetime | None = None
        self.calendars: dict[str, list[tuple[datetime, int, list[Session]]]] = {}
        self._batches: set[int] = set()

    def add(self, batch: Batch, recorded_at: datetime, batch_id: int) -> None:
        if batch_id in self._batches:
            return
        self._batches.add(batch_id)
        for key, entry in batch.entries.items():
            observed = entry.quote_time or batch.received_at
            self._rows.setdefault((batch.kind, key), []).append(
                Stored(entry, batch.source, observed, recorded_at, batch.received_at, batch_id))

    def trim(self, floor: datetime) -> None:
        self.floor = floor if self.floor is None else max(self.floor, floor)
        for key, rows in self._rows.items():
            known: dict[str, Stored] = {}
            for r in rows:
                if r.observed_at <= self.floor and r.recorded_at <= self.floor and (
                        r.source not in known or r.rank > known[r.source].rank):
                    known[r.source] = r
            self._rows[key] = [r for r in rows if r.source not in known or r.rank >= known[r.source].rank]

    def record(self, conn: sqlite3.Connection, batch: Batch, now: datetime) -> int:
        batch_id, recorded_at = repo.insert_price_batch(conn, batch.kind, batch.source, batch.received_at,
                                                        to_payload(batch), now)
        self.add(batch, recorded_at, batch_id)
        return batch_id

    def warm(self, conn: sqlite3.Connection, since: datetime, floor: datetime) -> None:
        for count, row in enumerate(repo.recent_price_batches(conn, since)):
            if count % TRIM_EVERY == 0:
                self.trim(floor)
            batch = Batch(row["kind"], row["source"], row["received_at"], from_payload(row["payload"]))
            self.add(batch, row["recorded_at"], row["batch_id"])
        for row in repo.calendar_versions_since(conn, since):
            sessions = [Session(parse_iso(s), parse_iso(e)) for s, e in row["sessions"]]
            self.set_calendar(row["market"], sessions, row["recorded_at"], row["version_id"])
        self.trim(floor)

    def set_calendar(self, market: str, sessions: list[Session], recorded_at: datetime, version_id: int) -> None:
        versions = self.calendars.setdefault(market, [])
        versions.append((recorded_at, version_id, sessions))
        versions.sort(key=lambda v: (v[0], v[1]))

    def record_calendar(self, conn: sqlite3.Connection, market: str, sessions: list[Session], now: datetime) -> int:
        version_id = repo.insert_calendar_version(conn, market, [[iso(s.start), iso(s.end)] for s in sessions], now)
        self.set_calendar(market, sessions, now, version_id)
        return version_id

    def _calendar(self, market: str, knowledge: datetime) -> tuple[datetime, int, list[Session]] | None:
        eligible = [v for v in self.calendars.get(market, ()) if v[0] <= knowledge]
        return eligible[-1] if eligible else None

    def _pick(self, kind: str, key: str, boundary: datetime, knowledge: datetime) -> Stored | None:
        if self.floor is not None and min(boundary, knowledge) < self.floor:
            raise ReplayRequired(f"{kind}:{key}")
        eligible = [r for r in self._rows.get((kind, key), ()) if r.observed_at <= boundary
                    and r.recorded_at <= knowledge]
        if not eligible:
            return None
        best_priority = min(SOURCE_PRIORITY.get(r.source, 9) for r in eligible)
        return max((r for r in eligible if SOURCE_PRIORITY.get(r.source, 9) == best_priority),
                   key=lambda r: r.rank)

    def _quality(self, kind: str, key: str, row: Stored, boundary: datetime,
                 calendar: tuple[datetime, int, list[Session]] | None) -> str:
        age = boundary - row.observed_at
        market = VENUE_MARKET.get(key.split(":")[1]) if kind == "price" else None
        if market is None:
            return "live" if age <= LIVE_WINDOW else "stale"
        sessions = calendar[2] if calendar else None
        if not sessions:
            return "stale"
        if any(s.start <= boundary < s.end for s in sessions):
            return "live" if age <= LIVE_WINDOW else "stale"
        closed = [s for s in sessions if s.end <= boundary]
        if not closed:
            return "stale"
        last = max(closed, key=lambda s: s.end)
        if row.observed_at > last.end + CLOSE_GRACE:
            return "extended"
        if row.observed_at >= last.start and row.received_at >= last.end:
            return "close"
        return "stale"

    @staticmethod
    def _identity(key: str, row: Stored, quality: str) -> str:
        return f"{key}|{row.source}|{row.entry.price}|{row.entry.currency}|{iso(row.observed_at)}|{quality}"

    def market(self, keys: list[InstrumentKey], boundary: datetime,
               knowledge: datetime) -> tuple[Market, list[tuple[str, str]], list[str], datetime | None]:
        prices: dict[InstrumentKey, Quote] = {}
        fx: dict[str, Decimal] = {"KRW": ONE}
        refs: list[tuple[str, str]] = []
        stale: list[str] = []
        identity: list[tuple[str, str]] = []
        recorded: list[datetime] = []
        used_calendars: set[str] = set()
        for key in keys:
            text = key_string(key)
            row = self._pick("price", text, boundary, knowledge)
            if row is None:
                continue
            market = VENUE_MARKET.get(key.venue)
            calendar = self._calendar(market, knowledge) if market else None
            if calendar is not None and market not in used_calendars:
                used_calendars.add(market)
                refs.append(("calendar", str(calendar[1])))
                recorded.append(calendar[0])
            quality = self._quality("price", text, row, boundary, calendar)
            prices[key] = Quote(row.entry.price, row.entry.currency, quality)
            refs.append(("price", f"{row.batch_id}#{text}"))
            identity.append(("price", self._identity(text, row, quality)))
            recorded.append(row.recorded_at)
            if quality in ("stale", "extended"):
                stale.append(text)
        for kind, currency in sorted(k for k in self._rows if k[0] == "fx"):
            row = self._pick(kind, currency, boundary, knowledge)
            if row is None or row.entry.currency != "KRW":
                continue
            fx[currency] = row.entry.price
            refs.append(("fx", f"{row.batch_id}#{currency}"))
            quality = self._quality("fx", currency, row, boundary, None)
            identity.append(("fx", self._identity(currency, row, quality)))
            recorded.append(row.recorded_at)
            if quality == "stale":
                stale.append(f"fx:{currency}")
        return Market(prices, fx, tuple(identity)), refs, stale, max(recorded, default=None)
