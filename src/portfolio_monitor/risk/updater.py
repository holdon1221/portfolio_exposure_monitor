from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
from collections.abc import Callable
from datetime import date, datetime, timedelta

from portfolio_monitor.adapters.common import ProviderError
from portfolio_monitor.models import InstrumentKey, dumps, iso, parse_iso
from portfolio_monitor.risk.clock import HORIZONS, ExchangeCalendar, UnknownSession, last_completed
from portfolio_monitor.risk.estimate import VERSION, benchmark_vectors, benchmark_volatility, digest, estimate, \
    load_benchmarks, sample
from portfolio_monitor.risk.history import FALLBACK_AFTER, FX_KEY, NEW_YORK, SETTLED, PriceHistory, load_series, \
    released_day, series_rows, settled_day
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import write_tx

INTERVAL = timedelta(hours=1)
RATE_INTERVAL = timedelta(hours=3)
RATE_OVERDUE = timedelta(days=2)
GRACE = {"weekly": timedelta(days=5), "monthly": timedelta(days=9)}
VENUES = ("US", "XKRX")
ALIGNMENT = "korean_close_common_clock"
REFERENCES = {"US": InstrumentKey("stock", "US", "SPY"), "XKRX": InstrumentKey("stock", "XKRX", "069500")}
log = logging.getLogger("portfolio_monitor.risk")


def eligible(key: InstrumentKey) -> bool:
    return key.kind == "stock" and key.venue in VENUES


def covers(row: sqlite3.Row | None, needed: date) -> bool:
    return row is not None and row["covered_through"] is not None and row["covered_through"] >= needed.isoformat()


def settled(row: sqlite3.Row | None) -> bool:
    return row is not None and row["failures"] >= FALLBACK_AFTER


class RiskUpdater:
    def __init__(self, conn: sqlite3.Connection, history: PriceHistory, clock: Callable[[], datetime]):
        self.conn, self.history, self.clock = conn, history, clock
        self.registry, self.benchmarks = load_benchmarks()
        self.proxies = {b.proxy: InstrumentKey("stock", "US", b.proxy) for b in self.benchmarks}
        self.calendar = ExchangeCalendar()
        self.ran_at: datetime | None = None
        self.seen: set[InstrumentKey] = set()
        self.done: dict[tuple[InstrumentKey, str], tuple] = {}
        self.problems: dict[str, list[str]] = {}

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
        self.history.begin()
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
        self.calendar.refresh(self.conn)
        for horizon in HORIZONS:
            try:
                await self._refresh_horizon(horizon, stocks, rows, now)
            except UnknownSession as exc:
                self.problems[horizon] = [f"no session information for {exc}"]
        found = list(dict.fromkeys(p for listed in self.problems.values() for p in listed))
        if found:
            repo.raise_alert(self.conn, "risk:calendar", "warning", "exchange calendar needs a check: "
                             + ", ".join(found[:6]), self.clock())
        else:
            repo.resolve_alert(self.conn, "risk:calendar", self.clock())

    def _window(self, horizon: str, stocks: list[InstrumentKey], rows: dict,
                now: datetime) -> tuple[date, list[tuple[date, date]]] | None:
        end = last_completed(now.astimezone(NEW_YORK).date(), horizon)
        for closing in (end, last_completed(end, horizon)):
            clock = self.calendar.clock(horizon, closing)
            cutoff, us = clock[-1]
            started = self.conn.execute("SELECT 1 FROM risk_estimates WHERE horizon = ? AND window_end = ? AND version = ?",
                                        (horizon, closing.isoformat(), VERSION)).fetchone()
            ready = all(covers(rows.get(k), us) for k in (FX_KEY, *self.proxies.values())) \
                and covers(rows.get(REFERENCES["XKRX"]), cutoff) \
                and all(covers(rows.get(k), us if k.venue == "US" else cutoff) or settled(rows.get(k)) for k in stocks)
            usable = any(covers(rows.get(k), us) for k in self.proxies.values())
            late = now - datetime.combine(closing, SETTLED, NEW_YORK) >= GRACE[horizon]
            if started or ready or usable and late:
                return closing, clock
        return None

    async def _refresh_horizon(self, horizon: str, stocks: list[InstrumentKey], rows: dict, now: datetime) -> None:
        window = self._window(horizon, stocks, rows, now)
        if window is None:
            return
        end, clock = window
        cutoff, us = clock[-1]
        shared = tuple(sorted((k.symbol, r["changed_at"] or "") for k, r in rows.items()
                              if k == FX_KEY or k in REFERENCES.values() or k in self.proxies.values()))
        waiting = {}
        for key in stocks:
            row = rows.get(key)
            stamp = (end, tuple(clock), row and row["changed_at"], shared)
            if self.done.get((key, horizon)) != stamp and (
                    covers(row, us if key.venue == "US" else cutoff)
                    or settled(row) and row["covered_through"] is None):
                waiting[key] = stamp
        if not waiting:
            return
        proxies = {symbol: load_series(self.conn, rows[key]) for symbol, key in self.proxies.items()
                   if key in rows and rows[key]["covered_through"]}
        fx = load_series(self.conn, rows[FX_KEY]) if FX_KEY in rows and rows[FX_KEY]["covered_through"] else None
        self.problems[horizon] = [f"{market} {day}" for market, at in (("XKRX", 0), ("US", 1))
                                  if covers(rows.get(REFERENCES[market]), clock[-1][at])
                                  for day in self.calendar.conflicts(market, load_series(
                                      self.conn, rows[REFERENCES[market]]).days, clock[0][at], clock[-1][at])]
        vector = benchmark_vectors(self.benchmarks, proxies, [day for _, day in clock])
        sha = digest([self.registry, vector])
        common = {"registry": self.registry, "alignment": ALIGNMENT}
        measured = {"benchmarks": sha, "volatility": benchmark_volatility(vector, horizon)}
        payloads = {}
        for key in waiting:
            await asyncio.sleep(0)
            if not rows[key]["covered_through"]:
                payloads[key] = {"reason": "no_price_history", "available": 0}
                continue
            security = load_series(self.conn, rows[key])
            found = sample(security, key.venue, clock, fx)
            payload = {"provider": security.provider, "convention": security.convention, **common}
            if "reason" not in found:
                payload |= measured | {"results": estimate(found, vector)}
                found |= {f: [d.isoformat() for d in found[f]] for f in ("days", "rate_days") if f in found}
            payloads[key] = payload | found
        self._record(horizon, end, payloads, sha, vector)
        self.done |= {(key, horizon): stamp for key, stamp in waiting.items()}

    def _record(self, horizon: str, end: date, payloads: dict[InstrumentKey, dict], sha: str, vector: dict) -> None:
        now = self.clock()
        with write_tx(self.conn):
            if any("results" in p for p in payloads.values()):
                self.conn.execute("INSERT INTO risk_inputs (sha256, recorded_at, payload) VALUES (?, ?, ?) "
                                  "ON CONFLICT (sha256) DO NOTHING", (sha, iso(now), repo.pack(vector)))
            for key, payload in payloads.items():
                inputs = hashlib.sha256(dumps([VERSION, payload]).encode()).hexdigest()
                instrument = repo.instrument_id(self.conn, key, now)
                last = self.conn.execute("""SELECT revision, inputs_sha256 FROM risk_estimates WHERE instrument_id = ?
                                            AND horizon = ? AND window_end = ? ORDER BY revision DESC LIMIT 1""",
                                         (instrument, horizon, end.isoformat())).fetchone()
                if last is not None and last["inputs_sha256"] == inputs:
                    continue
                self.conn.execute("""INSERT INTO risk_estimates (instrument_id, horizon, window_end, revision, recorded_at,
                                       version, inputs_sha256, payload) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                                  (instrument, horizon, end.isoformat(), 0 if last is None else last["revision"] + 1,
                                   iso(now), VERSION, inputs, repo.pack(payload)))
