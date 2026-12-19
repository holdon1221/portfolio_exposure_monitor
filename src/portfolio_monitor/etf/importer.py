from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import re
import sqlite3
import sys
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import httpx

from portfolio_monitor.adapters.common import ProviderError
from portfolio_monitor.config import ConfigError, load_settings
from portfolio_monitor.etf.rebalance import AnnouncementError, parse_announcement, record_announcement
from portfolio_monitor.etf.sec import USER_AGENT_ENV, SecClient, SecError, parse_nport, user_agent
from portfolio_monitor.etf.versions import SOURCE_KINDS, Holding, Parsed, store_version, validate
from portfolio_monitor.market.book import VENUE_MARKET
from portfolio_monitor.market.feeds import Session
from portfolio_monitor.models import InstrumentKey, iso, parse_iso
from portfolio_monitor.storage.db import connect, migrate

COLUMNS = ("component_key", "kind", "instrument", "quantity", "weight", "market_value", "notional", "price",
           "currency", "fx_rate", "name")
KINDS = ("security", "derivative", "cash", "other")
KEY_RE = re.compile(r"[A-Za-z0-9_.:/ -]{1,64}")
INSTRUMENT_RE = re.compile(r"([a-z_]{1,16}):([A-Z0-9_]{1,16}):([A-Za-z0-9_.\-/]{1,32})")
CURRENCY_RE = re.compile(r"[A-Z]{3,5}")
NUMBER_RE = re.compile(r"[+-]?\d{1,18}(\.\d{1,12})?")
MAX_ROWS = 20000
MAX_BYTES = 16 * 1024 * 1024


class HoldingsFileError(ValueError):
    pass


def number(text: str | None, field: str, line: int) -> Decimal | None:
    if text is None or text.strip() == "":
        return None
    if not NUMBER_RE.fullmatch(text.strip()):
        raise HoldingsFileError(f"line {line}: {field} is not a plain decimal number")
    return Decimal(text.strip())


def instrument(text: str, line: int) -> InstrumentKey | None:
    if not text.strip():
        return None
    match = INSTRUMENT_RE.fullmatch(text.strip())
    if match is None:
        raise HoldingsFileError(f"line {line}: instrument must look like kind:VENUE:SYMBOL")
    return InstrumentKey(*match.groups())


def currency(text: str | None, field: str, line: int) -> str | None:
    if text is None or not text.strip():
        return None
    if not CURRENCY_RE.fullmatch(text.strip()):
        raise HoldingsFileError(f"line {line}: {field} is not a currency code")
    return text.strip()


def read_limited(path: Path) -> bytes:
    with path.open("rb") as fh:
        data = fh.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HoldingsFileError("file too large")
    return data


def parse_holdings(data: bytes) -> list[Holding]:
    if len(data) > MAX_BYTES:
        raise HoldingsFileError("file too large")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HoldingsFileError("file is not UTF-8") from None
    if '"' in text:
        raise HoldingsFileError("double quotes are not allowed; names must not contain commas or quotes")
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    holdings = []
    try:
        if tuple(reader.fieldnames or ()) != COLUMNS:
            raise HoldingsFileError(f"header must be exactly: {','.join(COLUMNS)}")
        for row in reader:
            line = reader.line_num
            if None in row or any(v is None for v in row.values()):
                raise HoldingsFileError(f"line {line}: wrong number of fields")
            if len(holdings) >= MAX_ROWS:
                raise HoldingsFileError("too many rows")
            key, kind = row["component_key"].strip(), row["kind"].strip()
            if not KEY_RE.fullmatch(key):
                raise HoldingsFileError(f"line {line}: invalid component_key")
            if kind not in KINDS:
                raise HoldingsFileError(f"line {line}: kind must be one of {', '.join(KINDS)}")
            weight = number(row["weight"], "weight", line)
            if weight is not None and abs(weight) > 2:
                raise HoldingsFileError(f"line {line}: weight must be a fraction, not a percentage")
            holdings.append(Holding(key, kind, instrument(row["instrument"], line),
                                    number(row["quantity"], "quantity", line), weight,
                                    number(row["market_value"], "market_value", line),
                                    number(row["notional"], "notional", line), number(row["price"], "price", line),
                                    currency(row["currency"], "currency", line),
                                    number(row["fx_rate"], "fx_rate", line), row["name"].strip()[:200] or None))
    except csv.Error as exc:
        raise HoldingsFileError(f"malformed CSV: {exc}") from None
    return holdings


def covering_sessions(conn: sqlite3.Connection, etf: InstrumentKey, as_of: date,
                      knowledge: datetime) -> list[Session]:
    market = VENUE_MARKET.get(etf.venue)
    if market is None:
        return []
    after = datetime.combine(as_of + timedelta(days=1), time(0), timezone.utc)
    rows = conn.execute("""SELECT sessions FROM calendar_versions WHERE market = ? AND recorded_at <= ?
                           ORDER BY recorded_at DESC, version_id DESC""", (market, iso(knowledge))).fetchall()
    for row in rows:
        sessions = [Session(parse_iso(s), parse_iso(e)) for s, e in json.loads(row["sessions"])]
        if sessions and min(s.start for s in sessions) <= after <= max(s.start for s in sessions):
            return sessions
    return []


def import_file(conn: sqlite3.Connection, etf: InstrumentKey, path: Path, as_of: date, source_kind: str,
                now: datetime, **fund) -> tuple[int | None, str]:
    if source_kind not in SOURCE_KINDS:
        raise HoldingsFileError(f"source kind must be one of {', '.join(SOURCE_KINDS)}")
    parsed = Parsed(as_of, source_kind, parse_holdings(read_limited(path)), fund.get("fund_net_assets"),
                    fund.get("shares_outstanding"), fund.get("fund_close"), fund.get("currency"),
                    fund.get("multiple"), fund.get("published_at"), fund.get("effective_at"))
    return store_version(conn, etf, parsed, fund.get("source_url"), now, covering_sessions(conn, etf, as_of, now),
                         now)


def _time(text: str | None) -> datetime | None:
    return parse_iso(text) if text else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pem-etf")
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import")
    imp.add_argument("--config", type=Path, required=True)
    imp.add_argument("--etf", required=True, help="instrument key, for example stock:US:IVV")
    imp.add_argument("--file", type=Path, required=True)
    imp.add_argument("--as-of", type=date.fromisoformat, required=True)
    imp.add_argument("--source-kind", required=True, choices=SOURCE_KINDS)
    imp.add_argument("--net-assets")
    imp.add_argument("--shares-outstanding")
    imp.add_argument("--fund-close")
    imp.add_argument("--currency")
    imp.add_argument("--multiple")
    imp.add_argument("--effective-at")
    imp.add_argument("--published-at")
    imp.add_argument("--source-url")
    check = sub.add_parser("sec-check")
    check.add_argument("--ticker", required=True)
    ann = sub.add_parser("announce")
    ann.add_argument("--config", type=Path, required=True)
    ann.add_argument("--file", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "announce":
        return announce(args.config, args.file)
    if args.command == "sec-check":
        return asyncio.run(sec_check(args.ticker))
    try:
        etf = instrument(args.etf, 0)
        if etf is None:
            raise HoldingsFileError("--etf is required")
        fund = {"fund_net_assets": number(args.net_assets, "net assets", 0),
                "shares_outstanding": number(args.shares_outstanding, "shares outstanding", 0),
                "fund_close": number(args.fund_close, "fund close", 0),
                "currency": currency(args.currency, "currency", 0), "multiple": number(args.multiple, "multiple", 0),
                "effective_at": _time(args.effective_at), "published_at": _time(args.published_at),
                "source_url": args.source_url}
        settings = load_settings(args.config)
        conn = connect(settings.db_path)
        migrate(conn)
        version, status = import_file(conn, etf, args.file, args.as_of, args.source_kind,
                                      datetime.now(timezone.utc), **fund)
        conn.close()
    except (HoldingsFileError, ConfigError, OSError, ValueError, ArithmeticError, sqlite3.Error) as exc:
        print(f"import error: {exc}", file=sys.stderr)
        return 2
    print(f"version {version}: {status}")
    return 0 if not status.startswith(("failed", "deferred")) else 1


async def sec_check(ticker: str) -> int:
    try:
        agent = user_agent()
        if agent is None:
            raise SecError(f"set {USER_AGENT_ENV} first")
        client = SecClient(agent)
        try:
            series = await client.series_for(ticker)
            filing = await client.latest_filing(series) if series else None
            if filing is None:
                print(f"{ticker}: no N-PORT series or filing found")
                return 1
            found, parsed = parse_nport(await client.document(filing))
        finally:
            await client.aclose()
        if found != series:
            raise SecError(f"filing belongs to series {found}, expected {series}")
        status, coverage, problems = validate(parsed, None)
    except (SecError, ProviderError, httpx.HTTPError, PermissionError, KeyError, ValueError) as exc:
        print(f"sec-check error: {exc}", file=sys.stderr)
        return 2
    print(f"{ticker}: series {found}, filing {filing.accession} filed {filing.filed}, as of {parsed.as_of_date}, "
          f"{len(parsed.holdings)} holdings, coverage {coverage}, validation {status} {'; '.join(problems)}")
    return 0 if status == "complete" else 1


def announce(config: Path, path: Path) -> int:
    try:
        parsed = parse_announcement(read_limited(path))
        settings = load_settings(config)
        conn = connect(settings.db_path)
        migrate(conn)
        event_id, created = record_announcement(conn, parsed, datetime.now(timezone.utc))
        conn.close()
    except (AnnouncementError, HoldingsFileError, ConfigError, OSError, sqlite3.Error) as exc:
        print(f"announce error: {exc}", file=sys.stderr)
        return 2
    print(f"event {event_id}: {'announced' if created else 'already recorded'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
