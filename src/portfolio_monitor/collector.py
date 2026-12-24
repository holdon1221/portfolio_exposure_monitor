from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import json
import logging
import random
import shutil
import signal
import sqlite3
import sys
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx

from portfolio_monitor.adapters import build_adapter, check_distinct_credentials
from portfolio_monitor.adapters.common import AuthError, ProviderError, RateLimitError, guarded_fetch
from portfolio_monitor.adapters.kiwoom import KiwoomAdapter
from portfolio_monitor.adapters.toss import TossAdapter
from portfolio_monitor.classification.products import ProductLookup, load_products_text, record_products
from portfolio_monitor.classification.resolver import load_overrides, load_toss_mapping, sync_overrides, sync_toss, \
    common_rows, share_class_rows, sync_listing_funds, toss_rows, toss_targets
from portfolio_monitor.classification.krx import DISAGREES, SOURCE as KRX, krx_rows, load_krx_mapping
from portfolio_monitor.classification.ksic import DISAGREES as KSIC_DISAGREES, SOURCE as DART, ksic_rows, \
    load_ksic_mapping, row_target
from portfolio_monitor.classification.sic import load_sic_mapping, sic_rows
from portfolio_monitor.classification.taxonomy import load_taxonomy
from portfolio_monitor.etf.rebalance import load_rules, maintain as maintain_rebalance
from portfolio_monitor.storage.backup import BackupError
from portfolio_monitor.etf.sec import USER_AGENT_ENV, WITHOUT_NOTIONAL, SecClient, SecError, collect, discover, \
    user_agent
from portfolio_monitor.etf.versions import component_keys, load_registry, sync_registry
from portfolio_monitor.config import AccountConfig, ConfigError, Settings, load_secrets, load_settings
from portfolio_monitor.market.book import QuoteBook, ReplayRequired
from portfolio_monitor.market.feeds import PublicFeeds, toss_fund_info, toss_listings, toss_prices, toss_sectors, \
    toss_sessions, toss_usd_krw
from portfolio_monitor.market.etf_index import EtfIndexClient, load_key as load_index_key
from portfolio_monitor.market.opendart import OpenDartClient, load_key
from portfolio_monitor.models import AccountFetch, FetchStatus, InstrumentKey, iso, minute_floor, parse_iso, utc_now
from portfolio_monitor.risk.exposure import record_day, recorded_keys
from portfolio_monitor.risk.history import FedRates, OkxCandles, PriceHistory
from portfolio_monitor.risk.updater import RiskUpdater
from portfolio_monitor.snapshot import compute_snapshot, describe, write_snapshot
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate, write_tx
from portfolio_monitor.storage.replica import publish_replica

MAX_ATTEMPTS = 3
LATE_INTERVAL = timedelta(seconds=10)
BOOK_WINDOW = timedelta(minutes=15)
WARM_WINDOW = timedelta(days=8)
EPSILON = timedelta(microseconds=1)
CALENDAR_INTERVAL = timedelta(hours=1)
DISK_FREE_FRACTION = 0.05
RESIDUAL_TOLERANCE = Decimal("0.01")
SEC_INTERVAL = timedelta(hours=6)
REPLICA_INTERVAL = timedelta(seconds=60)
SECTOR_INTERVAL = timedelta(hours=24)
SECTOR_RETRY = timedelta(hours=1)
FUND_RETRY = timedelta(minutes=5)
DART_INTERVAL = timedelta(days=7)
DART_FAILURES = 3
log = logging.getLogger("portfolio_monitor.collector")


class AlreadyRunning(RuntimeError):
    pass


def acquire_lock(path: Path):
    handle = path.open("a")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise AlreadyRunning(f"another collector holds {path}") from None
    return handle


def due(account: AccountConfig, minute: datetime) -> bool:
    return int(minute.timestamp() // 60) % (account.poll_seconds // 60) == 0


UNTOSSED_REASONS = ("toss_unavailable", "not_in_toss_sectors", "toss_sector_outside_taxonomy")


def sec_agent() -> str | None:
    try:
        return user_agent()
    except SecError:
        return None


class Collector:
    def __init__(self, settings: Settings, conn, adapters: dict, toss_market: TossAdapter | None,
                 feeds: PublicFeeds | None, book: QuoteBook, compose=None,
                 clock: Callable[[], datetime] = utc_now, sleep=asyncio.sleep, dart: OpenDartClient | None = None,
                 etf_index: EtfIndexClient | None = None, risk: RiskUpdater | None = None):
        self.settings, self.conn, self.adapters = settings, conn, adapters
        self.accounts = [a for a in settings.accounts if a.enabled]
        self.toss_market, self.feeds, self.book, self.compose = toss_market, feeds, book, compose
        self.clock, self.sleep = clock, sleep
        self.inflight: dict[str, asyncio.Task] = {}
        self.market_task: asyncio.Task | None = None
        self.snapshotted: set[datetime] = set()
        self.calendars_at: datetime | None = None
        self.rebalance_at: datetime | None = None
        self.sectors_at: datetime | None = None
        self.sectors_seen: set[InstrumentKey] = set()
        self.sectors_reused: set[InstrumentKey] = set()
        self.listings: tuple | None = None
        self.sectors: tuple | None = None
        self.industries: dict[str, tuple[str, ...]] = {}
        self.industries_failed_at: datetime | None = None
        self.commons: dict[InstrumentKey, InstrumentKey] | None = None
        self.sectors_task: asyncio.Task | None = None
        self.dart = dart
        self.dart_task: asyncio.Task | None = None
        self.etf_index = etf_index
        self.index_names: dict[str, tuple[str, str]] = {}
        self.index_names_failed_at: datetime | None = None
        self.dart_failed_at: datetime | None = None
        self.dart_at: dict[InstrumentKey, datetime] = {}
        self.dart_failed: dict[InstrumentKey, datetime] = {}
        self.dart_streak: set[InstrumentKey] = set()
        self.dart_codes: dict[InstrumentKey, tuple[str, str] | None] = {}
        self.dart_changed = False
        self.corp_codes: dict[str, str] = {}
        self.corp_codes_at: datetime | None = None
        self.funds_at: dict[InstrumentKey, datetime] = {}
        self.unprofiled: set[InstrumentKey] = set()
        self.sec_gaps: dict[str, list[str]] = {}
        self.sec_warned: set[str] | None = None
        self.sec_at: datetime | None = None
        self.replica_at: datetime | None = None
        self.replica_built = False
        self.publish_task: asyncio.Task | None = None
        self.sec: SecClient | None = None
        self.sec_task: asyncio.Task | None = None
        self.registry = load_registry()
        self.taxonomy = load_taxonomy()
        self.rules = load_rules()
        self.risk = risk
        self.risk_task: asyncio.Task | None = None
        self.stopping = False

    def cutoff(self, minute: datetime) -> datetime:
        return minute + timedelta(seconds=self.settings.scheduler.cutoff_seconds)

    def timeout(self, account: AccountConfig) -> float:
        return float(account.timeout_seconds or self.settings.scheduler.fetch_timeout_seconds)

    def _record(self, fetch: AccountFetch, minute: datetime) -> None:
        repo.record_fetch(self.conn, fetch, minute, repo.next_attempt(self.conn, fetch.account_id, minute),
                          self.clock())

    async def collect_account(self, account: AccountConfig, minute: datetime) -> AccountFetch:
        adapter = self.adapters[account.id]
        for attempt in range(MAX_ATTEMPTS):
            timeout = self.timeout(account)
            if attempt:
                remaining = (self.cutoff(minute) - self.clock()).total_seconds()
                if remaining <= 0:
                    break
                timeout = min(timeout, remaining)
            fetch = await guarded_fetch(account.id, timeout, adapter.fetch, now=self.clock)
            self._record(fetch, minute)
            if fetch.status is FetchStatus.OK:
                repo.resolve_alert(self.conn, f"auth:{account.id}", self.clock())
                repo.resolve_alert(self.conn, f"fetch:{account.id}", self.clock())
                return fetch
            if fetch.status is FetchStatus.AUTH_FAILED:
                repo.raise_alert(self.conn, f"auth:{account.id}", "critical",
                                 f"{account.label}: authentication failed ({fetch.error_code})", self.clock())
                return fetch
            delay = 2 ** attempt + random.uniform(0, 1)
            if attempt + 1 >= MAX_ATTEMPTS or self.clock() + timedelta(seconds=delay) >= self.cutoff(minute):
                break
            await self.sleep(delay)
        repo.raise_alert(self.conn, f"fetch:{account.id}", "warning",
                         f"{account.label}: fetch failed ({fetch.error_code})", self.clock())
        return fetch

    def start_minute(self, minute: datetime) -> None:
        for account in self.accounts:
            if not due(account, minute):
                continue
            task = self.inflight.get(account.id)
            if task is not None and not task.done():
                self._record(AccountFetch(account_id=account.id, status=FetchStatus.SKIPPED_INFLIGHT,
                                          requested_at=self.clock(), error_code="inflight"), minute)
                continue
            self.inflight[account.id] = asyncio.create_task(self.collect_account(account, minute))
        if self.market_task is None or self.market_task.done():
            self.market_task = asyncio.create_task(self.refresh_market())

    async def refresh_market(self) -> None:
        jobs = []
        if self.toss_market is not None:
            now = self.clock()
            held = repo.latest_position_keys(self.conn, [a.id for a in self.accounts], now)
            held |= component_keys(self.conn, held, now, now)
            stocks = sorted((k for k in held if k.kind == "stock"), key=lambda k: (k.venue, k.symbol))
            jobs += [("toss-prices", lambda: toss_prices(self.toss_market, stocks)),
                     ("toss-fx", lambda: toss_usd_krw(self.toss_market))]
        if self.feeds is not None:
            jobs += [("okx", self.feeds.okx_spot), ("upbit", self.feeds.upbit_usdt_krw)]
        for name, job in jobs:
            try:
                self.book.record(self.conn, await job(), self.clock())
                repo.resolve_alert(self.conn, f"market:{name}", self.clock())
            except (ProviderError, httpx.HTTPError, PermissionError, ValueError, KeyError) as exc:
                repo.raise_alert(self.conn, f"market:{name}", "warning",
                                 f"market data {name} failed ({getattr(exc, 'code', type(exc).__name__)})", self.clock())
        if self.toss_market is not None:
            try:
                await self.refresh_new_funds()
                repo.resolve_alert(self.conn, "funds:toss", self.clock())
            except (ProviderError, httpx.HTTPError, PermissionError, ValueError, KeyError, sqlite3.Error) as exc:
                repo.raise_alert(self.conn, "funds:toss", "warning",
                                 f"new fund lookup failed ({getattr(exc, 'code', type(exc).__name__)})", self.clock())
        now = self.clock()
        if self.toss_market is not None and (self.calendars_at is None or now - self.calendars_at >= CALENDAR_INTERVAL):
            try:
                for market in ("KR", "US"):
                    sessions = await toss_sessions(self.toss_market, market)
                    self.book.record_calendar(self.conn, market, sessions, self.clock())
                self.calendars_at = now
            except (ProviderError, httpx.HTTPError, ValueError, KeyError) as exc:
                repo.raise_alert(self.conn, "market:calendar", "warning",
                                 f"market calendar failed ({getattr(exc, 'code', type(exc).__name__)})", now)
        if (self.toss_market is not None or sec_agent() is not None) \
                and (self.sectors_task is None or self.sectors_task.done()):
            unseen = self.unclassified_since_refresh(now)
            if self.sectors_at is None or now - self.sectors_at >= SECTOR_INTERVAL \
                    or now - self.sectors_at >= SECTOR_RETRY and unseen:
                self.sectors_at = now
                self.sectors_task = asyncio.create_task(self.refresh_sectors())
            elif self.listings and self.sectors and (
                    unseen - self.sectors_reused or self.dart_changed
                    or any(at is not None and now - at >= SECTOR_RETRY
                           for at in (self.industries_failed_at, self.index_names_failed_at))):
                self.sectors_task = asyncio.create_task(self.refresh_sectors(reuse=True))
        if self.dart is not None and self.commons is not None \
                and (self.dart_task is None or self.dart_task.done()) \
                and (self.dart_failed_at is None or now - self.dart_failed_at >= SECTOR_RETRY):
            if due_codes := self.due_industry_codes(now):
                self.dart_task = asyncio.create_task(self.refresh_industry_codes(due_codes))
            elif not self.dart_failed:
                repo.resolve_alert(self.conn, "classification:opendart", now)
        if self.rebalance_at is None or now - self.rebalance_at >= CALENDAR_INTERVAL:
            try:
                maintain_rebalance(self.conn, self.rules, self.clock())
                self.rebalance_at = now
                repo.resolve_alert(self.conn, "rebalance", now)
            except (sqlite3.Error, ValueError, KeyError, ArithmeticError) as exc:
                log.warning("rebalance maintenance failed (%s)", type(exc).__name__)
                repo.raise_alert(self.conn, "rebalance", "warning", "rebalance maintenance failed", now)
        self.start_risk()
        if self.sec_gaps:
            self.warn_sec_gaps(repo.latest_position_keys(self.conn, [a.id for a in self.accounts], now), now)
        if (self.sec_at is None or now - self.sec_at >= SEC_INTERVAL) and \
                (self.sec_task is None or self.sec_task.done()):
            self.sec_at = now
            self.sec_task = asyncio.create_task(self.refresh_sec(now))

    def start_risk(self) -> None:
        if self.risk is None or self.risk_task is not None and not self.risk_task.done():
            return
        now = self.clock()
        held = repo.latest_position_keys(self.conn, [a.id for a in self.accounts], now)
        try:
            held |= recorded_keys(self.conn)
        except Exception as exc:
            log.warning("recorded risk positions are unreadable (%s)", type(exc).__name__)
        if self.risk.due(held, now):
            self.risk_task = asyncio.create_task(self.refresh_risk(held))

    async def refresh_risk(self, held: set[InstrumentKey]) -> None:
        try:
            await self.risk.run(held)
            repo.resolve_alert(self.conn, "risk:update", self.clock())
        except Exception as exc:
            log.warning("risk update failed (%s)", type(exc).__name__)
            repo.raise_alert(self.conn, "risk:update", "warning", f"risk update failed ({type(exc).__name__})",
                             self.clock())

    def unclassified_since_refresh(self, now: datetime) -> set[InstrumentKey]:
        return {k for k in repo.latest_position_keys(self.conn, [a.id for a in self.accounts], now)
                if k.kind == "stock" and k not in self.sectors_seen}

    def kiwoom(self) -> KiwoomAdapter | None:
        return next((a for a in self.adapters.values() if isinstance(a, KiwoomAdapter)), None)

    async def refresh_industries(self) -> None:
        kiwoom = self.kiwoom()
        if kiwoom is None:
            return
        try:
            self.industries = await kiwoom.industries()
            self.industries_failed_at = None
            repo.resolve_alert(self.conn, "classification:krx", self.clock())
        except (ProviderError, httpx.HTTPError, PermissionError, ValueError, KeyError) as exc:
            self.industries_failed_at = self.clock()
            repo.raise_alert(self.conn, "classification:krx", "warning",
                             f"KRX industry refresh failed ({getattr(exc, 'code', type(exc).__name__)})", self.clock())

    def due_industry_codes(self, now: datetime) -> list[InstrumentKey]:
        rows, commons = repo.classifications_at(self.conn, now, now), self.commons or {}
        stocks = {commons.get(k, k) for k in self.held(now) if k.kind == "stock" and k.venue == "XKRX"
                  and not rows.get((k.kind, k.venue, k.symbol), {}).get("fund")}
        self.dart_failed = {k: at for k, at in self.dart_failed.items() if k in stocks}
        due = [k for k in stocks if (now - self.dart_failed[k] >= SECTOR_RETRY if k in self.dart_failed
                                     else k not in self.dart_at or now - self.dart_at[k] >= DART_INTERVAL)]
        asked = self.dart_at | self.dart_failed
        return sorted(due, key=lambda k: (k in asked, asked.get(k, now), k.symbol))

    def industry_codes(self, keys) -> dict[InstrumentKey, tuple[str, str]]:
        stored = repo.latest_by_source(self.conn, DART)
        out = {}
        for key in keys:
            row = stored.get((key.kind, key.venue, key.symbol))
            evidence = json.loads(row["evidence"]) if row else {}
            known = (evidence["ksic"], evidence["corp_code"]) if "ksic" in evidence else None
            if code := self.dart_codes.get(key, known):
                out[key] = code
        return out

    async def corp_code(self, symbol: str) -> str | None:
        now = self.clock()
        if symbol not in self.corp_codes and (self.corp_codes_at is None
                                              or now - self.corp_codes_at >= SECTOR_INTERVAL):
            try:
                self.corp_codes = await self.dart.corp_codes()
            except Exception:
                self.dart_failed_at = self.clock()
                raise
            self.corp_codes_at = now
        return self.corp_codes.get(symbol)

    async def refresh_industry_codes(self, keys: list[InstrumentKey]) -> None:
        known, failure = self.industry_codes(keys), None
        self.dart_failed_at = None
        for key in keys:
            stored = known.get(key, (None, None))[1]
            try:
                corp = stored or await self.corp_code(key.symbol)
                code = await self.dart.industry(corp, key.symbol) if corp else None
                if code is None and stored and (corp := await self.corp_code(key.symbol)) not in (None, stored):
                    code = await self.dart.industry(corp, key.symbol)
            except Exception as exc:
                failure = exc
                self.dart_failed[key] = self.clock()
                self.dart_streak.add(key)
                if len(self.dart_streak) >= DART_FAILURES or isinstance(exc, (AuthError, RateLimitError)):
                    self.dart_failed_at = self.clock()
                if self.dart_failed_at is not None:
                    self.dart_streak.clear()
                    break
                continue
            self.dart_streak.clear()
            self.dart_at[key] = self.clock()
            self.dart_failed.pop(key, None)
            self.dart_codes[key] = (code, corp) if code else None
            self.dart_changed |= self.dart_codes[key] != known.get(key)
        if failure is None:
            if not self.dart_failed:
                repo.resolve_alert(self.conn, "classification:opendart", self.clock())
        else:
            repo.raise_alert(self.conn, "classification:opendart", "warning", "OpenDART industry lookup failed "
                             f"({getattr(failure, 'code', type(failure).__name__)})", self.clock())

    async def fund_details(self, keys: list[InstrumentKey]) -> tuple[dict, dict]:
        info, profiles = await toss_fund_info(self.toss_market, keys), {}
        kiwoom = self.kiwoom()
        if kiwoom is not None:
            wanted = sorted((k for k in info if k.venue == "XKRX"), key=lambda k: k.symbol)
            failure = None
            for key in wanted:
                try:
                    profiles[key] = await kiwoom.fund_profile(key.symbol)
                except (ProviderError, httpx.HTTPError, PermissionError, ValueError, KeyError) as exc:
                    failure = exc
                    if isinstance(exc, (AuthError, RateLimitError, httpx.HTTPError)):
                        break
            self.unprofiled = (self.unprofiled | set(wanted)) - set(profiles)
            if self.unprofiled & set(self.held(self.clock())) and failure is not None:
                repo.raise_alert(self.conn, "funds:kiwoom", "warning", "fund profile lookup failed "
                                 f"({getattr(failure, 'code', type(failure).__name__)})", self.clock())
        return info, profiles

    async def refresh_index_names(self) -> None:
        if self.etf_index is None:
            return
        try:
            self.index_names = await self.etf_index.index_names(self.clock())
            self.index_names_failed_at = None
            repo.resolve_alert(self.conn, "classification:etf_index", self.clock())
        except (ProviderError, httpx.HTTPError, PermissionError) as exc:
            self.index_names_failed_at = self.clock()
            repo.raise_alert(self.conn, "classification:etf_index", "warning", "ETF index names refresh failed "
                             f"({getattr(exc, 'code', type(exc).__name__)})", self.clock())

    async def refresh_new_funds(self) -> None:
        now = self.clock()
        rows = repo.classifications_at(self.conn, now, now)
        pending, held = [], self.held(now)
        self.funds_at = {k: at for k, at in self.funds_at.items() if k in held}
        for key in held:
            row = rows.get((key.kind, key.venue, key.symbol))
            if key.kind == "stock" and (row is None or key in self.unprofiled
                                           or row["fund"] and "multiple" not in json.loads(row["evidence"])) \
                    and (key not in self.funds_at or now - self.funds_at[key] >= FUND_RETRY):
                pending.append(key)
        if pending:
            self.funds_at |= dict.fromkeys(pending, now)
            info, profiles = await self.fund_details(pending)
            sync_listing_funds(self.conn, self.taxonomy, set(info), dict.fromkeys(info, True), self.clock(), info,
                               profiles, self.index_names)
        if not self.unprofiled & set(self.held(self.clock())):
            repo.resolve_alert(self.conn, "funds:kiwoom", self.clock())

    async def refresh_sectors(self, reuse: bool = False) -> None:
        toss, seen, complete, self.dart_changed = None, set(self.held(self.clock())), True, False
        if self.toss_market is not None:
            if not reuse or self.index_names_failed_at is not None:
                await self.refresh_index_names()
            try:
                listings, info, profiles = {}, {}, {}
                try:
                    if not reuse:
                        self.listings = await toss_listings(self.toss_market)
                    isins, listings, self.commons = self.listings
                    now = self.clock()
                    repo.save_isin_map(self.conn, isins, now)
                    known = {InstrumentKey(*key) for key in repo.classifications_at(self.conn, now, now)}
                    funds = [k for k in seen | known if listings.get(k) is True]
                    if funds:
                        info, profiles = await self.fund_details(funds)
                    if not reuse:
                        repo.resolve_alert(self.conn, "listings:toss", now)
                except (ProviderError, httpx.HTTPError, PermissionError, ValueError, KeyError, sqlite3.Error) as exc:
                    complete = False
                    if not reuse:
                        repo.raise_alert(self.conn, "listings:toss", "warning", "Toss listings refresh failed "
                                         f"({getattr(exc, 'code', type(exc).__name__)})", self.clock())
                try:
                    if not reuse:
                        self.sectors = await toss_sectors(self.toss_market)
                    if not reuse or self.industries_failed_at is not None:
                        await self.refresh_industries()
                    sectors, members = self.sectors
                finally:
                    now = self.clock()
                    classified = {InstrumentKey(*key) for key in repo.latest_by_source(self.conn, "toss")}
                    targets = set(self.held(now)) | classified
                    commons = self.commons or {}
                    targets |= {commons[k] for k in targets if k in commons}
                    if listings:
                        known = {InstrumentKey(*key) for key in repo.classifications_at(self.conn, now, now)}
                        sync_listing_funds(self.conn, self.taxonomy, targets | known, listings, now, info,
                                           profiles, self.index_names)
                mapping = load_toss_mapping(self.taxonomy)
                funds = {InstrumentKey(*key) for key, row in repo.classifications_at(self.conn, now, now).items()
                         if row["fund"]}
                ordered = sorted(targets - funds - self.linked_shares(), key=lambda k: (k.kind, k.venue, k.symbol))
                rows, problems = toss_rows(self.taxonomy, sectors, members, mapping, ordered, now)
                candidates = {k: toss_targets(self.taxonomy, sectors, members, mapping, k)[2] for k in problems}
                industries = self.krx_industries(ordered)
                known = load_krx_mapping(self.taxonomy)
                krx, vetoed = krx_rows(self.taxonomy, rows, problems, candidates, industries, known, now)
                rows = {k: r for k, r in rows.items() if k not in vetoed}
                problems |= dict.fromkeys(vetoed, DISAGREES)
                candidates |= {k: {t} for k, t in vetoed.items()}
                codes = self.industry_codes(ordered)
                names = {k: {KRX: n} for k, found in industries.items() if (n := next(filter(known.get, found), None))}
                allowed = {k: known[name[KRX]] for k, name in names.items()}
                dart, refused = ksic_rows(self.taxonomy, rows, candidates, krx, allowed, codes,
                                          load_ksic_mapping(self.taxonomy), now)
                for key in dart.keys() | refused:
                    if row := rows.pop(key, None):
                        candidates[key] = {row_target(row)}
                        problems[key] = KSIC_DISAGREES if key in refused else "opendart_classified"
                    krx.pop(key, None)
                closed = {k: problems.get(k, "toss_classified") for k in industries if k not in krx}
                stored = {InstrumentKey(*ident) for ident in repo.latest_by_source(self.conn, DART)} & set(ordered)
                unsettled = {k: problems.get(k, "toss_classified") for k in codes.keys() | stored if k not in dart}
                toss = rows, problems, candidates, (KRX, krx, closed, names), (DART, dart, unsettled, {
                    k: {"ksic": code, "corp_code": corp} for k, (code, corp) in codes.items()})
            except (ProviderError, httpx.HTTPError, PermissionError, ValueError, KeyError, sqlite3.Error) as exc:
                complete = False
                repo.raise_alert(self.conn, "classification:toss", "warning",
                                 f"Toss sector classification failed ({getattr(exc, 'code', type(exc).__name__)})",
                                 self.clock())
        if reuse:
            self.sectors_reused |= seen
        else:
            self.sectors_seen, self.sectors_reused = seen if complete else set(), set()
        await self.refresh_sic(toss, reuse)

    def held(self, now: datetime) -> list[InstrumentKey]:
        positions = repo.latest_position_keys(self.conn, [a.id for a in self.accounts], now)
        return sorted(positions | component_keys(self.conn, positions, now, now),
                      key=lambda k: (k.kind, k.venue, k.symbol))

    def untossed_scope(self, now: datetime) -> tuple[dict, dict]:
        current = repo.classifications_at(self.conn, now, now)
        tossed = repo.latest_by_source(self.conn, "toss")
        scope, candidates, linked = {}, {}, self.linked_shares()
        for k in self.held(now):
            ident = (k.kind, k.venue, k.symbol)
            source = current.get(ident, {}).get("source")
            if k.kind != "stock" or k.venue != "US" or k in linked or source not in (None, "sec_sic", "toss_common"):
                continue
            state = json.loads(tossed[ident]["evidence"]) if ident in tossed else {}
            if ident in tossed and tossed[ident]["asset_class"] != repo.REVOKED:
                continue
            if "candidates" not in state and state.get("reason", "toss_unavailable") not in UNTOSSED_REASONS:
                continue
            scope[k] = state.get("reason", "toss_unavailable")
            candidates[k] = set(state.get("candidates", ()))
        return scope, candidates

    def krx_industries(self, keys) -> dict[InstrumentKey, tuple[str, ...]]:
        stored = repo.latest_by_source(self.conn, KRX)
        out = {}
        for key in keys:
            if key.kind != "stock" or key.venue != "XKRX":
                continue
            row = stored.get((key.kind, key.venue, key.symbol))
            known = json.loads(row["evidence"]).get("krx_industry") if row else None
            out[key] = self.industries.get(key.symbol) or ((known,) if known else ())
        return out

    def linked_shares(self) -> set[InstrumentKey]:
        if self.commons is not None:
            return set(self.commons)
        return {InstrumentKey(*ident) for ident in repo.latest_by_source(self.conn, "share_class")}

    def sync_share_classes(self, now: datetime, settled: Callable[[InstrumentKey], bool]) -> None:
        if self.commons is None:
            return
        known = {InstrumentKey(*ident) for ident in repo.latest_by_source(self.conn, "share_class")}
        linked = {k: self.commons[k] for k in known | set(self.held(now)) if k in self.commons}
        rows, problems = share_class_rows(self.taxonomy, linked, repo.classifications_at(self.conn, now, now), now)
        replaced = dict.fromkeys((k for k, common in linked.items() if k in rows or settled(common)), "share_class")
        for source in ("toss", "toss_common", KRX, DART, "sec_sic"):
            sync_toss(self.conn, {}, replaced, now, self.taxonomy.version, source=source, enqueue=False, tx=False)
        sync_toss(self.conn, rows, problems, now, self.taxonomy.version, source="share_class", tx=False,
                  evidence={k: {"common_share": common.symbol} for k, common in linked.items()})
        sync_toss(self.conn, {}, dict.fromkeys(known - set(linked), "common_share_unlinked"), now,
                  self.taxonomy.version, source="share_class", enqueue=False, tx=False)

    async def refresh_sic(self, toss: tuple | None, reuse: bool = False) -> None:
        now = self.clock()
        if toss:
            scope, candidates = {k: r for k, r in toss[1].items() if k.kind == "stock" and k.venue == "US"}, toss[2]
        else:
            scope, candidates = self.untossed_scope(now)
        agent, codes, unavailable, failure = sec_agent(), {}, set(scope), None
        unsettled = set(scope) if agent is None else set()
        if agent is not None and scope:
            if self.sec is None:
                self.sec = SecClient(agent)
            for key in sorted(scope, key=lambda k: k.symbol):
                try:
                    cik = await self.sec.cik_for(key.symbol)
                    code = await self.sec.sic_for(cik) if cik else None
                except (SecError, ProviderError, httpx.HTTPError, PermissionError, ValueError, KeyError) as exc:
                    failure = exc
                    unsettled.add(key)
                    continue
                if code:
                    unavailable.discard(key)
                    codes[key] = code
        try:
            mapping = load_sic_mapping(self.taxonomy)
            written = self.clock()
            with write_tx(self.conn):
                if toss is not None:
                    sync_toss(self.conn, toss[0], toss[1], written, self.taxonomy.version, tx=False,
                              evidence={k: {"candidates": sorted(c)} for k, c in toss[2].items()})
                    common = common_rows(self.taxonomy, toss[1], toss[2], written)
                    resolved = {key: "toss_classified" for key in toss[0]}
                    closed = {k: r for k, r in (toss[1] | resolved).items() if k not in common}
                    sync_toss(self.conn, common, closed, written,
                              self.taxonomy.version, source="toss_common", enqueue=False, tx=False)
                    for source, found, closed, known in toss[3:]:
                        sync_toss(self.conn, found, closed, written, self.taxonomy.version, source=source,
                                  enqueue=False, tx=False, evidence=known)
                stored = repo.latest_by_source(self.conn, "sec_sic")
                known = dict(codes)
                for k in unavailable:
                    row = stored.get((k.kind, k.venue, k.symbol))
                    if row is not None and (code := json.loads(row["evidence"]).get("sic")):
                        known[k] = code
                rows = sic_rows(self.taxonomy, scope, candidates, known, mapping, written)
                sync_toss(self.conn, rows, {k: "sic_does_not_resolve_toss" if k in known else "no_sic_classification"
                                            for k in scope if k not in rows}, written, self.taxonomy.version,
                          source="sec_sic", enqueue=False, tx=False, evidence={k: {"sic": c} for k, c in known.items()})
                self.sync_share_classes(written, lambda common: toss is not None and common not in unsettled)
        except (ValueError, KeyError, sqlite3.Error) as exc:
            repo.raise_alert(self.conn, "classification:toss" if toss else "classification:sec_sic", "warning",
                             f"classification write failed ({type(exc).__name__})", self.clock())
            return
        if toss is not None and not reuse:
            repo.resolve_alert(self.conn, "classification:toss", written)
        if failure is not None:
            repo.raise_alert(self.conn, "classification:sec_sic", "warning",
                             f"SEC SIC classification failed ({getattr(failure, 'code', type(failure).__name__)})",
                             self.clock())
        elif agent is not None and scope:
            repo.resolve_alert(self.conn, "classification:sec_sic", written)

    async def refresh_sec(self, now: datetime) -> None:
        try:
            agent = user_agent()
        except SecError as exc:
            repo.raise_alert(self.conn, "sec:user_agent", "warning", str(exc), now)
            return
        if agent is None:
            repo.raise_alert(self.conn, "sec:user_agent", "warning",
                             f"automated ETF holdings are off until {USER_AGENT_ENV} is set", now)
            return
        repo.resolve_alert(self.conn, "sec:user_agent", now)
        if self.sec is None:
            self.sec = SecClient(agent)
        try:
            held = repo.latest_position_keys(self.conn, [a.id for a in self.accounts], now)
            funds = {InstrumentKey(*key) for key, row in repo.classifications_at(self.conn, now, now).items()
                     if row["fund"]}
            found, failure = await discover(self.sec, self.registry,
                                            sorted(held, key=lambda k: (k.kind, k.venue, k.symbol)), funds)
            if found:
                sync_registry(self.conn, found, self.taxonomy, self.clock())
            results = await collect(self.conn, self.sec, {**found, **self.registry}, self.clock)
            if failure:
                results["discovery"] = failure
        except (SecError, ProviderError, httpx.HTTPError, PermissionError, sqlite3.Error, KeyError,
                ValueError) as exc:
            self.sec_gaps = {}
            repo.raise_alert(self.conn, "sec:holdings", "warning",
                             f"SEC holdings collection failed ({getattr(exc, 'code', type(exc).__name__)})", now)
            return
        missing = sorted(k for k, s in results.items() if s == "not_found" or s.startswith("failed"))
        self.sec_gaps = {"unavailable or rejected": missing, "incomplete (derivatives without mapped notional)": sorted(
            k for k, s in results.items() if s.endswith(WITHOUT_NOTIONAL) and k not in missing)}
        names = {f"{k.kind}:{k.venue}:{k.symbol}" for k in held} | {"discovery"}
        for cause, funds in self.sec_gaps.items():
            if unheld := [k for k in funds if k not in names]:
                log.warning("SEC holdings %s for reference ETFs: %s", cause, ", ".join(unheld))
        self.sec_warned = None
        self.warn_sec_gaps(held, now)

    def warn_sec_gaps(self, held: set[InstrumentKey], now: datetime) -> None:
        names = {f"{k.kind}:{k.venue}:{k.symbol}" for k in held} | {"discovery"}
        bad = {cause: found for cause, funds in self.sec_gaps.items() if (found := [k for k in funds if k in names])}
        warned = {k for found in bad.values() for k in found}
        if warned == self.sec_warned:
            return
        self.sec_warned = warned
        if bad:
            repo.raise_alert(self.conn, "sec:holdings", "warning", "; ".join(
                f"SEC holdings {cause} for {', '.join(found)}" for cause, found in bad.items()), now)
        else:
            repo.resolve_alert(self.conn, "sec:holdings", now)

    def product_lookup(self):
        path = self.settings.products
        try:
            data = path.read_bytes() if path is not None else None
            stamp = hashlib.sha256(data).hexdigest() if data is not None else None
            if data is not None and stamp != getattr(self, "_products_stamp", None):
                record_products(self.conn, load_products_text(self.taxonomy, data.decode()), self.clock())
                self._products_stamp = stamp
            if data is not None:
                repo.resolve_alert(self.conn, "classification:products", self.clock())
        except (OSError, ValueError, ArithmeticError, sqlite3.Error) as exc:
            repo.raise_alert(self.conn, "classification:products", "warning",
                             f"product file could not be loaded ({type(exc).__name__})", self.clock())
        return lambda knowledge: ProductLookup(self.conn, knowledge)

    def snapshot(self, minute: datetime, kind: str, knowledge: datetime) -> bool:
        s = self.settings.scheduler
        boundary = self.cutoff(minute)
        try:
            snap = compute_snapshot(self.conn, self.accounts, self.book, minute, boundary, knowledge, self.compose,
                                    timedelta(seconds=s.stale_after_seconds), timedelta(seconds=s.drop_after_seconds),
                                    self.product_lookup())
            written = write_snapshot(self.conn, snap, kind, boundary, self.clock())
        except ReplayRequired:
            log.warning("quote history trimmed for %s; snapshot skipped", minute)
            return False
        except Exception:
            log.exception("snapshot %s for %s failed", kind, minute)
            if kind == "timely":
                repo.raise_alert(self.conn, "snapshot", "critical", "snapshot computation failed", self.clock())
            return False
        if written is not None:
            self.record_risk(snap)
            log.info("snapshot %s rev %s %s", kind, written[1], describe(snap))
        if kind != "timely":
            return True
        repo.resolve_alert(self.conn, "snapshot", self.clock())
        for account_id in snap.totals["missing_accounts"]:
            repo.raise_alert(self.conn, f"missing:{account_id}", "warning", f"account {account_id} missing or "
                             "indeterminate in NAV", self.clock())
        for account_id, state in snap.accounts.items():
            if state["status"] == "fresh" and state.get("nav_quality") != "indeterminate":
                repo.resolve_alert(self.conn, f"missing:{account_id}", self.clock())
            nav = state.get("nav_krw")
            large = [r["path"] for r in state.get("residuals", ())
                     if nav and abs(r["krw"]) > abs(nav) * RESIDUAL_TOLERANCE]
            if large:
                repo.raise_alert(self.conn, f"residual:{account_id}", "warning",
                                 f"ETF valuation residual above tolerance on {len(large)} position(s)", self.clock())
            elif state.get("nav_krw") is not None:
                repo.resolve_alert(self.conn, f"residual:{account_id}", self.clock())
        return True

    def record_risk(self, snap) -> None:
        try:
            record_day(self.conn, snap.minute, snap.risk)
        except (sqlite3.Error, ValueError, TypeError) as exc:
            log.warning("risk positions were not recorded (%s)", type(exc).__name__)
            repo.raise_alert(self.conn, "risk:positions", "warning", "risk positions could not be recorded",
                             self.clock())
        else:
            repo.resolve_alert(self.conn, "risk:positions", self.clock())

    async def publish(self, now: datetime) -> None:
        due = self.replica_at is None or now - self.replica_at >= REPLICA_INTERVAL
        if self.settings.replica_dir is None or not due:
            return
        self.replica_at = now
        try:
            rebuild, self.replica_built = not self.replica_built, False
            await asyncio.to_thread(publish_replica, self.settings.db_path, self.settings.replica_dir, rebuild)
            self.replica_built = True
            repo.resolve_alert(self.conn, "replica", now)
        except (OSError, sqlite3.Error, BackupError) as exc:
            log.warning("replica publish failed (%s)", type(exc).__name__)
            repo.raise_alert(self.conn, "replica", "warning", "read-only replica for the API could not be published",
                             now)

    def check_disk(self, now: datetime) -> None:
        usage = shutil.disk_usage(self.settings.data_dir)
        if usage.free < usage.total * DISK_FREE_FRACTION:
            repo.raise_alert(self.conn, "disk", "critical",
                             f"disk free {usage.free * 100 // usage.total}% under data directory", now)
        else:
            repo.resolve_alert(self.conn, "disk", now)

    def committed(self, minute: datetime) -> bool:
        return self.conn.execute("SELECT 1 FROM portfolio_snapshots WHERE minute = ? LIMIT 1",
                                 (iso(minute),)).fetchone() is not None

    async def tick(self, state: dict) -> float:
        now = self.clock()
        minute = minute_floor(now)
        if state.get("started") != minute:
            state["started"] = minute
            self.start_minute(minute)
        boundary = self.cutoff(minute)
        if now >= boundary and minute not in self.snapshotted:
            if self.committed(minute):
                self.snapshotted.add(minute)
            else:
                if repo.latest_committed_minute(self.conn) is None and state.get("first") and state["first"] < minute:
                    repo.record_gap_range(self.conn, state["first"], minute - timedelta(minutes=1), "skipped", now)
                repo.record_gap(self.conn, minute, "skipped", now)
                if self.snapshot(minute, "timely", boundary):
                    self.snapshotted.add(minute)
        if state.get("late_at") is None or now - state["late_at"] >= LATE_INTERVAL:
            state["late_at"] = now
            window = timedelta(seconds=self.settings.scheduler.late_window_seconds)
            for m in sorted(self.snapshotted):
                if now - m < window:
                    self.snapshot(m, "late", now)
                else:
                    self.snapshot(m, "late", m + window - EPSILON)
                    self.snapshotted.discard(m)
            self.book.trim(now - BOOK_WINDOW)
            self.check_disk(now)
            repo.heartbeat(self.conn, "collector", now, {"inflight": sum(not t.done() for t in self.inflight.values())})
            if self.publish_task is None or self.publish_task.done():
                self.publish_task = asyncio.create_task(self.publish(now))
        next_minute = minute + timedelta(minutes=1)
        targets = [t for t in (boundary, next_minute, now + LATE_INTERVAL) if t > now]
        return max(0.05, (min(targets) - now).total_seconds())

    async def run(self) -> None:
        now = self.clock()
        repo.record_gap(self.conn, minute_floor(now), "restart", now)
        window = timedelta(seconds=self.settings.scheduler.late_window_seconds)
        beat = self.conn.execute("SELECT at FROM heartbeats WHERE component = 'collector'").fetchone()
        anchors = [minute_floor(now), parse_iso(beat["at"]) if beat else None, repo.latest_committed_minute(self.conn)]
        since = min(a for a in anchors if a is not None) - window - LATE_INTERVAL
        self.snapshotted = set(repo.committed_minutes(self.conn, since))
        state: dict = {"first": minute_floor(now)}
        try:
            while not self.stopping:
                try:
                    delay = await self.tick(state)
                except Exception:
                    log.exception("collector tick failed")
                    delay = 1.0
                await self.sleep(delay)
        finally:
            tasks = [t for t in list(self.inflight.values()) + [self.market_task, self.risk_task] if t is not None]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def serve(config: Path) -> None:
    settings = load_settings(config)
    secrets = load_secrets(settings.secrets_file)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    lock = acquire_lock(settings.data_dir / "collector.lock")
    conn = connect(settings.db_path)
    migrate(conn)
    now = utc_now()
    accounts = [a for a in settings.accounts if a.enabled]
    check_distinct_credentials(accounts, secrets)
    for account in settings.accounts:
        repo.register_account(conn, account, now)
    taxonomy = load_taxonomy()
    sync_overrides(conn, load_overrides(taxonomy, now), now, taxonomy.version)
    sync_registry(conn, load_registry(), taxonomy, now)
    adapters = {a.id: build_adapter(a, secrets) for a in accounts}
    toss = next((a for a in accounts if a.provider == "toss"), None)
    toss_market = adapters[toss.id] if toss else None
    book = QuoteBook()
    book.warm(conn, now - WARM_WINDOW, now - BOOK_WINDOW)
    dart = None
    try:
        key = load_key(secrets)
        dart = OpenDartClient(key) if key else None
        for alert in ("opendart:key",) if dart else ("opendart:key", "classification:opendart"):
            repo.resolve_alert(conn, alert, now)
    except ConfigError as exc:
        repo.raise_alert(conn, "opendart:key", "warning", f"OpenDART is off: {exc}", now)
    etf_index = None
    try:
        key = load_index_key(settings.secrets_file.parent)
        etf_index = EtfIndexClient(key) if key else None
        for alert in ("etf_index:key",) if etf_index else ("etf_index:key", "classification:etf_index"):
            repo.resolve_alert(conn, alert, now)
    except ConfigError as exc:
        repo.raise_alert(conn, "etf_index:key", "warning", f"ETF index names are off: {exc}", now)
    fed, candles = FedRates(), OkxCandles()
    kiwoom = next((a for a in adapters.values() if isinstance(a, KiwoomAdapter)), None)
    risk = RiskUpdater(conn, PriceHistory(conn, toss_market, kiwoom, fed, candles), utc_now) \
        if toss_market or kiwoom else None
    collector = Collector(settings, conn, adapters, toss_market, PublicFeeds(), book, dart=dart, etf_index=etf_index,
                          risk=risk)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda: setattr(collector, "stopping", True))
    try:
        await collector.run()
    finally:
        if collector.publish_task is not None:
            await asyncio.gather(collector.publish_task, return_exceptions=True)
        for adapter in adapters.values():
            await adapter.aclose()
        await collector.feeds.aclose()
        await fed.aclose()
        await candles.aclose()
        if dart is not None:
            if collector.dart_task is not None:
                collector.dart_task.cancel()
            await dart.aclose()
        if etf_index is not None:
            await etf_index.aclose()
        conn.close()
        lock.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pem-collector")
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    try:
        asyncio.run(serve(args.config))
    except (ConfigError, AlreadyRunning, OSError) as exc:
        print(f"collector error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
