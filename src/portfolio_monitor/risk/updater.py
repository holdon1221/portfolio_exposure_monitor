from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import sqlite3
from collections.abc import Callable
from datetime import date, datetime, timedelta

from portfolio_monitor.adapters.common import ProviderError
from portfolio_monitor.models import InstrumentKey, dumps, iso, parse_iso
from portfolio_monitor.risk.clock import HORIZONS, ExchangeCalendar, UnknownSession, last_completed
from portfolio_monitor.risk.estimate import VERSION, benchmark_vectors, benchmark_volatility, digest, estimate, \
    load_benchmarks, sample, sample_crypto, sample_won
from portfolio_monitor.risk.history import BTC_USD, BTC_USDT, FALLBACK_AFTER, FX_KEY, NEW_YORK, OKX_UNKNOWN, SETTLED, \
    PriceHistory, load_series, released_day, series_rows, settled_day
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import write_tx

INTERVAL = timedelta(hours=1)
RATE_INTERVAL = timedelta(hours=3)
RATE_OVERDUE = timedelta(days=2)
GRACE = {"weekly": timedelta(days=5), "monthly": timedelta(days=9)}
VENUES = ("US", "XKRX")
ALIGNMENT = "korean_close_common_clock"
REFERENCES = {"US": InstrumentKey("stock", "US", "SPY"), "XKRX": InstrumentKey("stock", "XKRX", "069500")}
WON = InstrumentKey("cash", "FIAT", "KRW")
COIN = re.compile(r"[A-Z0-9]{1,20}")
LINEAR_SWAP = re.compile(r"[A-Z0-9]{1,20}-USDT-SWAP")
CRYPTO_CONVENTIONS = {"asset": "okx_usdt_price_in_usd", "swap": "okx_mark_price_usdt_settled"}
log = logging.getLogger("portfolio_monitor.risk")


def eligible(key: InstrumentKey) -> bool:
    return key == WON or key.kind == "stock" and key.venue in VENUES \
        or (key.kind, key.venue) == ("asset", "CRYPTO") and COIN.fullmatch(key.symbol) is not None \
        or (key.kind, key.venue) == ("swap", "OKX") and LINEAR_SWAP.fullmatch(key.symbol) is not None


def price_keys(key: InstrumentKey) -> tuple[InstrumentKey, ...]:
    if key == WON:
        return (FX_KEY,)
    if key.kind == "stock":
        return (key,)
    symbol = key.symbol if key.kind == "swap" else f"{key.symbol}-USDT"
    own = () if key.symbol == "USDT" else (InstrumentKey("fx", "OKX", symbol),)
    return tuple(dict.fromkeys((BTC_USD, BTC_USDT, *own)))


def closed(key: InstrumentKey, point: tuple[date, date]) -> date:
    return point[1] if key.venue in ("US", "H10") else point[0]


def covers(row: sqlite3.Row | None, needed: date) -> bool:
    return row is not None and row["covered_through"] is not None and row["covered_through"] >= needed.isoformat()


def settled(row: sqlite3.Row | None) -> bool:
    return row is not None and (row["failures"] >= FALLBACK_AFTER or row["error"] == OKX_UNKNOWN)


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
        wanted = sorted({k for k in held if eligible(k)} | {WON}, key=lambda k: (k.kind != "stock", k.venue, k.symbol, k.kind))
        self.seen |= set(wanted)
        failed = await self.refresh_prices(wanted, now)
        await self.refresh_estimates(wanted, now)
        if failed:
            repo.raise_alert(self.conn, "risk:history", "warning", "risk price history failed for "
                             + ", ".join(f"{k.symbol} ({code})" for k, code in failed), self.clock())
        else:
            repo.resolve_alert(self.conn, "risk:history", self.clock())

    async def refresh_prices(self, wanted: list[InstrumentKey], now: datetime) -> list[tuple[InstrumentKey, str]]:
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
        needed = [p for k in wanted for p in price_keys(k) if p != FX_KEY]
        for key in dict.fromkeys([*REFERENCES.values(), *self.proxies.values(), *needed]):
            if not self._due(rows.get(key), settled_day(key.venue, now), now):
                continue
            try:
                await self.history.refresh(key, rows.get(key), now)
            except ProviderError as exc:
                if exc.code != OKX_UNKNOWN or key in (BTC_USD, BTC_USDT):
                    failed.append((key, exc.code))
        return failed

    @staticmethod
    def _due(row: sqlite3.Row | None, needed: date, now: datetime, interval: timedelta = INTERVAL / 2) -> bool:
        if row is None:
            return True
        return (row["covered_through"] is None or row["covered_through"] < needed.isoformat()) \
            and now - parse_iso(row["attempted_at"]) >= interval

    async def refresh_estimates(self, wanted: list[InstrumentKey], now: datetime) -> None:
        rows = series_rows(self.conn)
        self.calendar.refresh(self.conn)
        for horizon in HORIZONS:
            try:
                await self._refresh_horizon(horizon, wanted, rows, now)
            except UnknownSession as exc:
                self.problems[horizon] = [f"no session information for {exc}"]
        found = list(dict.fromkeys(p for listed in self.problems.values() for p in listed))
        if found:
            repo.raise_alert(self.conn, "risk:calendar", "warning", "exchange calendar needs a check: "
                             + ", ".join(found[:6]), self.clock())
        else:
            repo.resolve_alert(self.conn, "risk:calendar", self.clock())

    def _window(self, horizon: str, wanted: list[InstrumentKey], rows: dict,
                now: datetime) -> tuple[date, list[tuple[date, date]]] | None:
        end = last_completed(now.astimezone(NEW_YORK).date(), horizon)
        for closing in (end, last_completed(end, horizon)):
            clock = self.calendar.clock(horizon, closing)
            cutoff, us = clock[-1]
            started = self.conn.execute("SELECT 1 FROM risk_estimates WHERE horizon = ? AND window_end = ? AND version = ?",
                                        (horizon, closing.isoformat(), VERSION)).fetchone()
            ready = all(covers(rows.get(k), us) for k in (FX_KEY, *self.proxies.values())) \
                and covers(rows.get(REFERENCES["XKRX"]), cutoff) \
                and all(all(covers(rows.get(p), closed(p, clock[-1])) for p in price_keys(k))
                        or any(settled(rows.get(p)) for p in price_keys(k)) for k in wanted)
            usable = any(covers(rows.get(k), us) for k in self.proxies.values())
            late = now - datetime.combine(closing, SETTLED, NEW_YORK) >= GRACE[horizon]
            if started or ready or usable and late:
                return closing, clock
        return None

    async def _refresh_horizon(self, horizon: str, wanted: list[InstrumentKey], rows: dict, now: datetime) -> None:
        window = self._window(horizon, wanted, rows, now)
        if window is None:
            return
        end, clock = window
        shared = tuple(sorted((k.symbol, r["changed_at"] or "") for k, r in rows.items()
                              if k == FX_KEY or k in REFERENCES.values() or k in self.proxies.values()))
        waiting = {}
        for key in wanted:
            found = {p: rows.get(p) for p in price_keys(key)}
            stamp = (end, tuple(clock), *(row and row["changed_at"] for row in found.values()), shared)
            if self.done.get((key, horizon)) != stamp and (
                    all(covers(row, closed(p, clock[-1])) for p, row in found.items())
                    or any(settled(row) and row["covered_through"] is None for row in found.values())):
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
            absent = [p for p in price_keys(key) if p not in rows or not rows[p]["covered_through"]]
            if absent:
                payloads[key] = {"reason": "missing_usd_rate" if {BTC_USD, BTC_USDT} & {*absent} else "no_price_history",
                                 "available": 0}
                continue
            if key == WON:
                provider, convention, found = fx.provider, fx.convention, sample_won(clock, fx)
            elif key.kind == "stock":
                security = load_series(self.conn, rows[key])
                provider, convention = security.provider, security.convention
                found = sample(security, key.venue, clock, fx)
            else:
                series = {p: load_series(self.conn, rows[p]) for p in price_keys(key)}
                own = next((p for p in series if p.symbol in (key.symbol, f"{key.symbol}-USDT")), None)
                provider, convention = "okx", CRYPTO_CONVENTIONS[key.kind]
                found = sample_crypto(series.get(own), series[BTC_USD], series[BTC_USDT], clock, key.kind == "swap")
            payload = {"provider": provider, "convention": convention, **common}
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
