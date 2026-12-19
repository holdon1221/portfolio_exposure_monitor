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
VENUE_MARKET = {"XKRX": "KR", "US": "US"}
ONE = Decimal(1)


@dataclass(frozen=True)
class Stored:
    entry: Entry
    observed_at: datetime
    recorded_at: datetime
    ref: str


def to_payload(batch: Batch) -> dict:
    return {k: [str(e.price), e.currency, iso(e.quote_time) if e.quote_time else None]
            for k, e in sorted(batch.entries.items())}


def from_payload(payload: dict) -> dict[str, Entry]:
    return {k: Entry(Decimal(v[0]), v[1], parse_iso(v[2]) if v[2] else None) for k, v in payload.items()}


class QuoteBook:
    def __init__(self):
        self._rows: dict[tuple[str, str], list[Stored]] = {}
        self.sessions: dict[str, list[Session]] = {}

    def add(self, batch: Batch, recorded_at: datetime, batch_id: int) -> None:
        for key, entry in batch.entries.items():
            quote_time = entry.quote_time
            observed = quote_time if quote_time is not None and quote_time <= batch.received_at else batch.received_at
            rows = self._rows.setdefault((batch.kind, key), [])
            rows.append(Stored(entry, observed, recorded_at, f"{batch_id}#{key}"))
            rows.sort(key=lambda r: (r.observed_at, r.recorded_at, r.ref))
            del rows[:-HISTORY]

    def record(self, conn: sqlite3.Connection, batch: Batch, now: datetime) -> int:
        batch_id = repo.insert_price_batch(conn, batch.kind, batch.source, batch.received_at, to_payload(batch), now)
        self.add(batch, now, batch_id)
        return batch_id

    def warm(self, conn: sqlite3.Connection, since: datetime) -> None:
        for row in repo.recent_price_batches(conn, since):
            batch = Batch(row["kind"], row["source"], row["received_at"], from_payload(row["payload"]))
            self.add(batch, row["recorded_at"], row["batch_id"])

    def _pick(self, kind: str, key: str, boundary: datetime, knowledge: datetime) -> Stored | None:
        best = None
        for row in self._rows.get((kind, key), ()):
            if row.observed_at <= boundary and row.recorded_at <= knowledge:
                best = row
        return best

    def _quality(self, kind: str, key: str, row: Stored, boundary: datetime) -> str:
        age = boundary - row.observed_at
        venue = key.split(":")[1] if kind == "price" else None
        market = VENUE_MARKET.get(venue or "")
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
        return "close" if last.start <= row.observed_at else "stale"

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
            refs.append(("price", row.ref))
            if quality == "stale":
                stale.append(text)
        for (kind, currency) in sorted(k for k in self._rows if k[0] == "fx"):
            row = self._pick(kind, currency, boundary, knowledge)
            if row is None or row.entry.currency != "KRW":
                continue
            fx[currency] = row.entry.price
            refs.append(("fx", row.ref))
            if self._quality("fx", currency, row, boundary) == "stale":
                stale.append(f"fx:{currency}")
        return Market(prices, fx), refs, stale
