from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import zlib
from collections import Counter
from decimal import Decimal
from math import fsum, sqrt
from pathlib import Path
from statistics import covariance
from time import perf_counter

from portfolio_monitor.config import ConfigError, load_settings
from portfolio_monitor.risk.clock import HORIZONS
from portfolio_monitor.risk.estimate import PERIODS, VERSION
from portfolio_monitor.risk.exposure import Component, Estimates, components, entries, load_days
from portfolio_monitor.risk.history import series_rows
from portfolio_monitor.risk.portfolio import portfolio_view
from portfolio_monitor.storage.db import connect

PREVIOUS = "risk-2026.2"


def label(c: Component) -> str:
    return "contract" if c.contract else {"stock": f"stock {c.key.venue}", "asset": "crypto or stablecoin",
                                          "cash": "cash"}.get(c.key.kind, c.key.kind)


def explicit(parts: list[tuple[float, list[float]]], periods: int) -> tuple[float, list[float]]:
    sigma = [[covariance(a, b) for _, b in parts] for _, a in parts]
    product = [fsum(s * w for s, (w, _) in zip(row, parts)) for row in sigma]
    variance = fsum(w * p for (w, _), p in zip(parts, product))
    return sqrt(max(variance, 0) * periods), [w * p / variance if variance > 0 else 0 for (w, _), p in zip(parts, product)]


def replay(conn: sqlite3.Connection, horizon: str) -> tuple[int, int]:
    found: dict[tuple, dict[str, tuple]] = {}
    for r in conn.execute("""SELECT e.*, i.symbol, i.venue FROM risk_estimates e JOIN instruments i USING (instrument_id)
                             WHERE e.horizon = ? AND i.kind = 'stock' AND e.version IN (?, ?) ORDER BY e.revision""",
                          (horizon, PREVIOUS, VERSION)):
        payload = json.loads(zlib.decompress(r["payload"]))
        kept = tuple(json.dumps(payload.get(f)) for f in ("closes", "rates", "benchmarks"))
        found.setdefault((r["venue"], r["symbol"], r["window_end"], kept), {})[r["version"]] = \
            payload.get("results"), payload.get("volatility"), payload.get("reason")
    pairs = [v for v in found.values() if len(v) == 2]
    return len(pairs), sum(v[PREVIOUS] == v[VERSION] for v in pairs)


def check(conn: sqlite3.Connection) -> list[str]:
    lines = [f"PEM portfolio risk check, {VERSION}. Stored data only; nothing was requested or written. No amounts are shown."]
    for key, row in series_rows(conn).items():
        if key.venue in ("OKX", "H10"):
            count, first = conn.execute("SELECT COUNT(*), MIN(day) FROM risk_prices WHERE series_id = ?",
                                        (row["series_id"],)).fetchone()
            lines.append(f"series {key.symbol}: {count} days, {first} to {row['covered_through']}, "
                         f"failures {row['failures']} {row['error'] or ''}".rstrip())
    days = load_days(conn)
    if not days:
        return lines + ["no recorded positions yet"]
    minute, accounts = days[-1]
    for horizon in HORIZONS:
        estimates = Estimates(conn, horizon, {e.key for e in entries(accounts, "*")})
        version, window = estimates.basis(minute)
        pairs, equal = replay(conn, horizon)
        lines += ["", f"{horizon}: version {version}, window end {window}",
                  f"  {PREVIOUS} replay on identical observations: {equal} of {pairs} stock estimates equal"]
        for number, account in enumerate(["*", *sorted(a for a in accounts if a != "*")]):
            name = "all accounts" if account == "*" else f"account {number}"
            started = perf_counter()
            view = portfolio_view(accounts, account, estimates, minute)
            took = (perf_counter() - started) * 1000
            if view["coverage"] is None:
                lines.append(f"  {name}: waiting for the first {VERSION} estimates")
                continue
            found = components(accounts, account, estimates, minute)
            states = Counter((label(c), c.reason or "estimated") for c in found)
            lines.append(f"  {name}: {view['reason'] or 'ok'}, capital estimated {view['coverage']['capital']['modeled_pct'] or 0:.1f}%, "
                         f"complete {view['coverage']['complete']}, {took:.0f} ms")
            lines += [f"    {kind}: {state} {count}" for (kind, state), count in sorted(states.items())]
            if view["volatility_pct"]:
                nav = Decimal(accounts[account]["nav"])
                kept = [c for c in found if c.returns and c.value]
                total, shares = explicit([(float(c.value / nav), c.returns) for c in kept], PERIODS[horizon])
                shown = {(r["kind"], r["venue"], r["symbol"], r["contract"]): r["risk_pct"] for r in view["components"]
                         if r["risk_pct"] is not None}
                gap = max(abs(s * 100 - shown[c.key.kind, c.key.venue, c.key.symbol, c.contract]) for s, c in zip(shares, kept))
                lines.append(f"    explicit covariance matrix: volatility differs by {abs(total * 100 - view['volatility_pct']):.1e} "
                             f"points, contributions by at most {gap:.1e}, their sum is {fsum(shares) * 100:.6f}%")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pem-risk-verify")
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        conn = connect(load_settings(args.config).db_path, readonly=True)
        try:
            conn.execute("BEGIN")
            print("\n".join(check(conn)))
        finally:
            conn.close()
    except (ConfigError, KeyError, OSError, ValueError, sqlite3.Error) as exc:
        print(f"risk verify error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
