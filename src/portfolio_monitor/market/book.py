from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from portfolio_monitor.exposure.valuation import Market, Quote
from portfolio_monitor.market.feeds import Batch, Entry, Session, key_string
from portfolio_monitor.models import InstrumentKey, iso, parse_iso
from portfolio_monitor.storage import repo

HISTORY = 64
LIVE_WINDOW = timedelta(minutes=5)
CLOSE_GRACE = timedelta(minutes=10)
VENUE_MARKET = {"XKRX": "KR", "US": "US"}
SOURCE_PRIORITY = {"toss": 0, "okx": 0, "upbit": 0}
ONE = Decimal(1)


class ReplayRequired(LookupError):
    pass


@dataclass
class Stored:
    entry: Entry
    source: str
    observed_at: datetime
    recorded_at: datetime
    last_seen: datetime
    batch_id: int

    @property
    def ref(self) -> str:
        return str(self.batch_id)


def to_payload(batch: Batch) -> dict:
    return {k: [str(e.price), e.currency, iso(e.quote_time) if e.quote_time else None]
            for k, e in sorted(batch.entries.items())}


def from_payload(payload: dict) -> dict[str, Entry]:
    return {k: Entry(Decimal(v[0]), v[1], parse_iso(v[2]) if v[2] else None) for k, v in payload.items()}


class QuoteBook:
    def __init__(self):
        self._rows: dict[tuple[str, str], list[Stored]] = {}
        self._trimmed: set[tuple[str, str]] = set()
        self.sessions: dict[str, list[Session]] = {}

    def add(self, batch: Batch, recorded_at: datetime, batch_id: int) -> None:
        for key, entry in batch.entries.items():
            rows = self._rows.setdefault((batch.kind, key), [])
            same = next((r for r in rows if r.entry == entry and r.source == batch.source), None)
            if same is not None:
                same.last_seen = max(same.last_seen, batch.received_at)
                continue
            observed = entry.quote_time or batch.received_at
            rows.append(Stored(entry, batch.source, observed, recorded_at, batch.received_at, batch_id))
            rows.sort(key=lambda r: (r.observed_at, r.recorded_at, r.batch_id))
            if len(rows) > HISTORY:
                self._trimmed.add((batch.kind, key))
                del rows[:-HISTORY]

    def record(self, conn: sqlite3.Connection, batch: Batch, now: datetime) -> int:
        batch_id, recorded_at = repo.insert_price_batch(conn, batch.kind, batch.source, batch.received_at,
                                                        to_payload(batch), now)
        self.add(batch, recorded_at, batch_id)
        return batch_id

    def warm(self, conn: sqlite3.Connection, since: datetime) -> None:
        for row in repo.recent_price_batches(conn, since):
            batch = Batch(row["kind"], row["source"], row["received_at"], from_payload(row["payload"]))
            self.add(batch, row["recorded_at"], row["batch_id"])

    def _pick(self, kind: str, key: str, boundary: datetime, knowledge: datetime) -> Stored | None:
        eligible = [r for r in self._rows.get((kind, key), ()) if r.observed_at <= boundary
                    and r.recorded_at <= knowledge]
        if not eligible:
            if (kind, key) in self._trimmed:
                raise ReplayRequired(f"{kind}:{key}")
            return None
        best_priority = min(SOURCE_PRIORITY.get(r.source, 9) for r in eligible)
        return max((r for r in eligible if SOURCE_PRIORITY.get(r.source, 9) == best_priority),
                   key=lambda r: (r.observed_at, r.recorded_at, r.batch_id))

    def _quality(self, kind: str, key: str, row: Stored, boundary: datetime) -> str:
        age = boundary - row.observed_at
        market = VENUE_MARKET.get(key.split(":")[1]) if kind == "price" else None
        if market is None:
            return "live" if age <= LIVE_WINDOW else "stale"
        sessions = self.sessions.get(market)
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
        if row.observed_at >= last.start and min(row.last_seen, boundary) >= last.end:
            return "close"
        return "stale"

    def market(self, keys: list[InstrumentKey], boundary: datetime,
               knowledge: datetime) -> tuple[Market, list[tuple[str, str]], list[str]]:
        prices: dict[InstrumentKey, Quote] = {}
        fx: dict[str, Decimal] = {"KRW": ONE}
        refs: list[tuple[str, str]] = []
        stale: list[str] = []
        for key in keys:
            text = key_string(key)
            row = self._pick("price", text, boundary, knowledge)
            if row is None:
                continue
            quality = self._quality("price", text, row, boundary)
            prices[key] = Quote(row.entry.price, row.entry.currency, quality)
            refs.append(("price", f"{row.ref}#{text}"))
            if quality in ("stale", "extended"):
                stale.append(text)
        for kind, currency in sorted(k for k in self._rows if k[0] == "fx"):
            row = self._pick(kind, currency, boundary, knowledge)
            if row is None or row.entry.currency != "KRW":
                continue
            fx[currency] = row.entry.price
            refs.append(("fx", f"{row.ref}#{currency}"))
            if self._quality("fx", currency, row, boundary) == "stale":
                stale.append(f"fx:{currency}")
        return Market(prices, fx), refs, stale
