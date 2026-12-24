from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from bisect import bisect_right
from datetime import date
from pathlib import Path
from statistics import median, variance

from portfolio_monitor.config import ConfigError, load_settings
from portfolio_monitor.models import InstrumentKey, utc_now
from portfolio_monitor.risk.clock import HORIZONS, ExchangeCalendar, UnknownSession, last_completed, period_end
from portfolio_monitor.risk.estimate import VERSION, Series, load_benchmarks, observed, ols, returns
from portfolio_monitor.risk.history import FX_KEY, NEW_YORK, load_series, series_rows
from portfolio_monitor.risk.updater import REFERENCES
from portfolio_monitor.storage.db import connect

METHODS = ("calendar", "per_market", "common")
BENCHMARKS = ("SPY", "QQQ")
ESTIMATION, EVALUATION, WEEKS = 104, 4, 264
US_INDEX = re.compile(r"S&P|NASDAQ|나스닥|미국|\bUS\b|U\.S\.|Dow Jones|다우존스", re.I)
HEDGED = re.compile(r"\(H\)|헤지|hedged", re.I)
GEARED = re.compile(r"레버리지|인버스|\b[23]X\b|Ultra|\bBull\b|\bBear\b|Inverse", re.I)
CLASSES = ("US stock", "US ETF", "Korean stock", "Korean ETF, domestic or other index", "Korean ETF, US index, unhedged",
           "Korean ETF, US index, hedged", "Leveraged or inverse ETF")
Prices = list[tuple[float, float] | None]


def last_at(series: Series, day: date | None) -> date | None:
    at = bisect_right(series.days, day) - 1 if day else -1
    return series.days[at] if at >= 0 and (day - series.days[at]).days <= 7 else None


def paired(method: str, security: Series, venue: str, market: Series, fx: Series | None, horizon: str,
           clock: list[tuple[date, date]]) -> Prices:
    ends = [period_end(cutoff, horizon) for cutoff, _ in clock]
    if method == "common":
        own = observed(security.days, [us if venue == "US" else cutoff for cutoff, us in clock])
        other = [us if us in market.closes else None for _, us in clock]
        rated = other
    else:
        mine = {period_end(d, horizon): d for d in security.days}
        theirs = {period_end(d, horizon): d for d in market.days}
        own = [mine.get(e) for e in ends]
        if method == "calendar":
            other, rated = [theirs.get(e) for e in ends], own
        elif venue == "US":
            other = rated = [d if d in market.closes else None for d in own]
        else:
            other = rated = [d and last_at(market, date.fromordinal(d.toordinal() - 1)) for d in own]
    out: Prices = []
    for d, m, r in zip(own, other, rated):
        rate = last_at(fx, r) if venue != "US" and fx and r and r <= fx.covered_through else None
        if d is None or m is None or venue != "US" and rate is None:
            out.append(None)
        else:
            price = float(security.closes[d]) / (float(fx.closes[rate]) if rate else 1)
            out.append((price, float(market.closes[m])))
    return out


def fit(prices: Prices) -> tuple[float, float | None, float] | None:
    if None in prices:
        return None
    found = ols(returns([p for p, _ in prices]), returns([m for _, m in prices]))
    return None if found is None else (found[0], found[2], found[3])


def out_of_sample(weekly: dict[str, Prices], target: Prices) -> tuple[int, dict[str, float]] | None:
    held, left = [], {m: [] for m in METHODS}
    for start in range(ESTIMATION, len(target) - EVALUATION, EVALUATION):
        first, last = target[start], target[start + EVALUATION]
        fits = {m: fit(weekly[m][start - ESTIMATION:start + 1]) for m in METHODS}
        if first is None or last is None or None in fits.values():
            continue
        own, market = last[0] / first[0] - 1, last[1] / first[1] - 1
        held.append(own)
        for m, found in fits.items():
            left[m].append(own - found[0] * market)
    if len(held) < 12 or variance(held) == 0:
        return None
    return len(held), {m: variance(v) / variance(held) for m, v in left.items()}


def category(key: InstrumentKey, meta: sqlite3.Row | None, funds: set[InstrumentKey]) -> str:
    named = " ".join(str(meta[f]) for f in ("name", "index_id") if meta and meta[f])
    if key not in funds and (meta is None or meta["updated_at"] is None):
        return "US stock" if key.venue == "US" else "Korean stock"
    if meta and meta["leverage"] is not None and float(meta["leverage"]) != 1 or GEARED.search(named):
        return "Leveraged or inverse ETF"
    if key.venue == "US":
        return "US ETF"
    if not US_INDEX.search(named):
        return "Korean ETF, domestic or other index"
    return f"Korean ETF, US index, {'hedged' if HEDGED.search(named) else 'unhedged'}"


def shown(value: float | None, digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def compare(conn: sqlite3.Connection, today: date) -> list[str]:
    rows = series_rows(conn)
    ready = {k: r for k, r in rows.items() if r["covered_through"]}
    calendar = ExchangeCalendar()
    calendar.refresh(conn)
    markets = {b: load_series(conn, ready[k]) for b in BENCHMARKS if (k := InstrumentKey("stock", "US", b)) in ready}
    fx = load_series(conn, ready[FX_KEY]) if FX_KEY in ready else None
    known = {InstrumentKey(r["kind"], r["venue"], r["symbol"]): r for r in conn.execute(
        """SELECT i.kind, i.venue, i.symbol, i.name, m.index_id, m.leverage, m.updated_at
           FROM instruments i LEFT JOIN etf_metadata m USING (instrument_id)""")}
    funds = {*REFERENCES.values(), *(InstrumentKey("stock", "US", b.proxy) for b in load_benchmarks()[1])}
    clocks = {h: calendar.clock(h, last_completed(today, h), WEEKS if h == "weekly" else None) for h in HORIZONS}
    lines = [f"PEM risk alignment check, {VERSION}, {today}. Stored prices only; nothing was requested or written.",
             "calendar = own last close in the period against the benchmark's last close in the period",
             "per_market = risk-2026.1; common = last Korean session of the period and the US session before it", ""]
    for market, key in REFERENCES.items():
        if key in ready:
            at = market == "US"
            clock = clocks["weekly"][-HORIZONS["weekly"] - 1:]
            series = load_series(conn, ready[key])
            odd = calendar.conflicts(market, series.days, clock[0][at], min(clock[-1][at], series.covered_through))
            lines.append(f"{market} sessions against traded days of {key.symbol}: "
                         + (", ".join(map(str, odd)) if odd else "no difference"))
    lines += ["", "beta (R2) per method, then the standard error under common",
              f"{'class':38}{'symbol':10}{'index':6}{'period':9}" + "".join(f"{m:>15}" for m in METHODS) + f"{'s.e.':>8}"]
    tests, seen, ratios = [], set(), {}
    for key in sorted((k for k in ready if k.kind == "stock"), key=lambda k: (k.venue, k.symbol)):
        group, security = category(key, known.get(key), funds), load_series(conn, ready[key])
        seen.add(group)
        for name, market in markets.items():
            if key == InstrumentKey("stock", "US", name):
                continue
            prices = {h: {m: paired(m, security, key.venue, market, fx, h, clocks[h]) for m in METHODS} for h in HORIZONS}
            for horizon, count in HORIZONS.items():
                fits = {m: fit(prices[horizon][m][-count - 1:]) for m in METHODS}
                if any(fits.values()):
                    lines.append(f"{group:38}{key.symbol:10}{name:6}{horizon:9}" + "".join(
                        f"{shown(f and f[0]) + ' (' + shown(f and f[1]) + ')':>15}" for f in fits.values())
                        + f"{shown(fits['common'] and fits['common'][2]):>8}")
            for target in ("calendar", "common"):
                found = out_of_sample(prices["weekly"], prices["weekly"][target])
                if found:
                    tests.append(f"{group:38}{key.symbol:10}{name:6}{target:10}{found[0]:>4}"
                                 + "".join(f"{found[1][m]:>12.3f}" for m in METHODS))
                    ratios.setdefault((group, name, target), []).append(found[1])
    head = "".join(f"{m:>12}" for m in METHODS)
    lines += ["", f"Out of sample: beta from {ESTIMATION} weekly returns, hedge held for the next {EVALUATION} weeks, no overlap.",
              "Variance of the hedged return divided by the variance of the unhedged return; lower is better.",
              "With the common target, the calendar beta already contains about one US session of the first hedge week,",
              "which favours the calendar method slightly.",
              "Both target alignments are shown because the target return needs one too.",
              f"{'class':38}{'symbol':10}{'index':6}{'target':10}{'n':>4}{head}", *tests, "",
              f"Median per class\n{'class':38}{'index':6}{'target':10}{'n':>4}{head}"]
    lines += [f"{g:38}{b:6}{t:10}{len(v):>4}" + "".join(f"{median(x[m] for x in v):>12.3f}" for m in METHODS)
              for (g, b, t), v in sorted(ratios.items())]
    lines += ["", "Classes without a stored security: " + (", ".join(c for c in CLASSES if c not in seen) or "none"),
              "Monthly hedges are not tested out of sample: the stored history is about as long as one monthly window."]
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pem-risk-check", description="Compare risk alignments on stored prices.")
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        conn = connect(load_settings(args.config).db_path, readonly=True)
        try:
            print("\n".join(compare(conn, utc_now().astimezone(NEW_YORK).date())))
        finally:
            conn.close()
    except (ConfigError, KeyError, OSError, ValueError, UnknownSession, sqlite3.Error) as exc:
        print(f"risk check error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
