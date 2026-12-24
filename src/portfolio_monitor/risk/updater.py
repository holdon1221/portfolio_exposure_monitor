from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
from collections.abc import Callable
from datetime import date, datetime, timedelta

from portfolio_monitor.adapters.common import ProviderError
from portfolio_monitor.models import InstrumentKey, dumps, iso, parse_iso
from portfolio_monitor.risk.estimate import HORIZONS, VERSION, Series, benchmark_vectors, digest, estimate, \
    last_completed, load_benchmarks, sample
from portfolio_monitor.risk.history import FALLBACK_AFTER, FX_KEY, NEW_YORK, SETTLED, PriceHistory, load_series, \
    released_day, series_rows, settled_day
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import write_tx

INTERVAL = timedelta(hours=1)
RATE_INTERVAL = timedelta(hours=3)
RATE_OVERDUE = timedelta(days=2)
PROXY_GRACE = timedelta(days=1)
VENUES = ("US", "XKRX")
REFERENCES = {"US": InstrumentKey("stock", "US", "SPY"), "XKRX": InstrumentKey("stock", "XKRX", "069500")}
log = logging.getLogger("portfolio_monitor.risk")


def eligible(key: InstrumentKey) -> bool:
    return key.kind == "stock" and key.venue in VENUES


class RiskUpdater:
    def __init__(self, conn: sqlite3.Connection, history: PriceHistory, clock: Callable[[], datetime]):
        self.conn, self.history, self.clock = conn, history, clock
        self.registry, self.benchmarks = load_benchmarks()
        self.proxies = {b.proxy: InstrumentKey("stock", "US", b.proxy) for b in self.benchmarks}
        self.ran_at: datetime | None = None
        self.seen: set[InstrumentKey] = set()
        self.done: dict[tuple[InstrumentKey, str], tuple] = {}

    def due(self, held: set[InstrumentKey], now: datetime) -> bool:
        return self.ran_at is None or now - self.ran_at >= INTERVAL or bool({k for k in held if eligible(k)} - self.seen)

    async def run(self, held: set[InstrumentKey]) -> None:
        now = self.clock()
        self.ran_at = now
        stocks = sorted((k for k in held if eligible(k)), key=lambda k: (k.venue, k.symbol))
        self.seen |= set(stocks)
        failed = await self.refresh_prices(stocks, now)
        await self.refresh_estimates(stocks, now)
        if failed:
            repo.raise_alert(self.conn, "risk:history", "warning", "risk price history failed for "
                             + ", ".join(f"{k.symbol} ({code})" for k, code in failed), self.clock())
        else:
            repo.resolve_alert(self.conn, "risk:history", self.clock())

    async def refresh_prices(self, stocks: list[InstrumentKey], now: datetime) -> list[tuple[InstrumentKey, str]]:
        rows, failed = series_rows(self.conn), []
        self.history.down = {}
        fx = rows.get(FX_KEY)
        if self._due(fx, released_day(now), now, RATE_INTERVAL):
            try:
                await self.history.refresh_rates(now)
            except ProviderError as exc:
                failed.append((FX_KEY, exc.code))
        fx = series_rows(self.conn).get(FX_KEY)
        if fx["covered_through"] and fx["covered_through"] < released_day(now - RATE_OVERDUE).isoformat():
            failed.append((FX_KEY, "h10_overdue"))
        for key in dict.fromkeys([*REFERENCES.values(), *self.proxies.values(), *stocks]):
            if not self._due(rows.get(key), settled_day(key.venue, now), now):
                continue
            try:
                await self.history.refresh(key, rows.get(key), now)
            except ProviderError as exc:
                failed.append((key, exc.code))
        return failed

    @staticmethod
    def _due(row: sqlite3.Row | None, needed: date, now: datetime, interval: timedelta = INTERVAL / 2) -> bool:
        if row is None:
            return True
        return (row["covered_through"] is None or row["covered_through"] < needed.isoformat()) \
            and now - parse_iso(row["attempted_at"]) >= interval

    async def refresh_estimates(self, stocks: list[InstrumentKey], now: datetime) -> None:
        rows = series_rows(self.conn)
        ends = {h: last_completed(now.astimezone(NEW_YORK).date(), h) for h in HORIZONS}
        shared = tuple(sorted((k.symbol, r["changed_at"] or "") for k, r in rows.items()
                              if k == FX_KEY or k in REFERENCES.values() or k.symbol in self.proxies and k.venue == "US"))
        waiting = [(key, h, stamp) for key in stocks if (row := rows.get(key)) is not None
                   and (row["covered_through"] or row["failures"] >= FALLBACK_AFTER)
                   for h, end in ends.items() if self.done.get((key, h)) != (stamp := (end, row["changed_at"], shared))]
        if not waiting:
            return
        proxies = {symbol: load_series(self.conn, rows[key]) for symbol, key in self.proxies.items()
                   if key in rows and rows[key]["covered_through"]}
        references = {venue: load_series(self.conn, rows[key]) for venue, key in REFERENCES.items()
                      if key in rows and rows[key]["covered_through"]}
        fx = load_series(self.conn, rows[FX_KEY]) if FX_KEY in rows and rows[FX_KEY]["covered_through"] else None
        vectors: dict[tuple, tuple[str, dict]] = {}
        for key, horizon, stamp in waiting:
            await asyncio.sleep(0)
            if not rows[key]["covered_through"]:
                self._record(key, horizon, ends[horizon], {"reason": "no_price_history", "available": 0})
                self.done[key, horizon] = stamp
                continue
            security = proxies.get(key.symbol) if key.venue == "US" else None
            security = security or load_series(self.conn, rows[key])
            if self._estimate(key, horizon, ends[horizon], security, references, proxies, fx, vectors, now):
                self.done[key, horizon] = stamp

    def _estimate(self, key: InstrumentKey, horizon: str, end: date, security: Series, references: dict[str, Series],
                  proxies: dict[str, Series], fx: Series | None, vectors: dict, now: datetime) -> bool:
        market = references.get(key.venue)
        us = references.get("US")
        if market is None or us is None or any(s.covered_through < end for s in (security, market, us)):
            return False
        late = len(proxies) < len(self.proxies) or any(s.covered_through < end for s in proxies.values())
        if late and now - datetime.combine(end, SETTLED, NEW_YORK) < PROXY_GRACE:
            return False
        if key.venue != "US" and fx is None:
            return False
        found = sample(security, key.venue, horizon, end, market, us.days, fx)
        payload = {"provider": security.provider, "convention": security.convention, "registry": self.registry,
                   "alignment": "same_us_session" if key.venue == "US" else "previous_us_session"}
        if "reason" in found:
            payload |= {"reason": found["reason"], "available": found["available"]}
        else:
            if key.venue != "US" and fx.covered_through < found["paired"][-1]:
                return False
            paired = tuple(found["paired"])
            if paired not in vectors:
                vector = benchmark_vectors(self.benchmarks, proxies, list(paired))
                vectors[paired] = digest([self.registry, vector]), vector
            sha, vector = vectors[paired]
            payload |= {"benchmarks": sha, "days": found["days"], "closes": found["closes"],
                        "results": estimate(found, vector)}
            if "rates" in found:
                payload |= {"rate_days": found["rate_days"], "rates": found["rates"]}
            payload["days"] = [d.isoformat() for d in payload["days"]]
            if "rate_days" in payload:
                payload["rate_days"] = [d.isoformat() for d in payload["rate_days"]]
            self._keep_inputs(sha, vector, now)
        self._record(key, horizon, end, payload)
        return True

    def _keep_inputs(self, sha: str, vector: dict, now: datetime) -> None:
        with write_tx(self.conn):
            self.conn.execute("INSERT INTO risk_inputs (sha256, recorded_at, payload) VALUES (?, ?, ?) "
                              "ON CONFLICT (sha256) DO NOTHING", (sha, iso(now), repo.pack(vector)))

    def _record(self, key: InstrumentKey, horizon: str, end: date, payload: dict) -> None:
        now = self.clock()
        inputs = hashlib.sha256(dumps([VERSION, payload]).encode()).hexdigest()
        with write_tx(self.conn):
            instrument = repo.instrument_id(self.conn, key, now)
            last = self.conn.execute("""SELECT revision, inputs_sha256 FROM risk_estimates WHERE instrument_id = ?
                                        AND horizon = ? AND window_end = ? ORDER BY revision DESC LIMIT 1""",
                                     (instrument, horizon, end.isoformat())).fetchone()
            if last is not None and last["inputs_sha256"] == inputs:
                return
            self.conn.execute("""INSERT INTO risk_estimates (instrument_id, horizon, window_end, revision, recorded_at,
                                   version, inputs_sha256, payload) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                              (instrument, horizon, end.isoformat(), 0 if last is None else last["revision"] + 1,
                               iso(now), VERSION, inputs, repo.pack(payload)))
