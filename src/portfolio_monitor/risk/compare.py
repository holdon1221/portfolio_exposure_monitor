from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from bisect import bisect_right
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from pathlib import Path
from statistics import median, variance
from typing import NamedTuple

from portfolio_monitor.classification.products import ProductLookup
from portfolio_monitor.classification.resolver import Classifier, classifier_at
from portfolio_monitor.config import ConfigError, load_settings
from portfolio_monitor.exposure.lookthrough import EQUITY, INDEX, UNKNOWN
from portfolio_monitor.models import InstrumentKey, utc_now
from portfolio_monitor.risk.clock import HORIZONS, ZONES, ExchangeCalendar, UnknownSession, last_completed, period_end
from portfolio_monitor.risk.estimate import VERSION, Series, load_benchmarks, observed, ols, returns
from portfolio_monitor.risk.history import FX_KEY, NEW_YORK, RELEASED, SETTLED, load_series, series_rows
from portfolio_monitor.risk.updater import REFERENCES
from portfolio_monitor.storage.db import connect

METHODS = ("calendar", "per_market", "common")
BENCHMARKS = ("SPY", "QQQ")
ESTIMATION, EVALUATION, WEEKS = 104, 4, 264
FIRST_HEDGE = ESTIMATION + 2
US_INDEX = re.compile(r"S&P(?! ?(?:GSCI|Global|KRX|Korea))|NASDAQ|나스닥|미국|\bUS\b|U\.S\.|Dow Jones|다우존스", re.I)
HEDGED = re.compile(r"\bH\)|헤지|hedged", re.I)
GEARED = re.compile(r"레버리지|인버스|\b[23]X\b|Ultra|\bBull\b|\bBear\b|Inverse", re.I)
CLASSES = ("US stock", "US ETF", "Korean stock", "Korean ETF, domestic or other index", "Korean ETF, US index, unhedged",
           "Korean ETF, US index, hedged", "Leveraged or inverse ETF")
UNCLASSIFIED = "Not classified"
FIRST_TRADE = {"US": time(12, 0), "XKRX": time(15, 30)}


class Point(NamedTuple):
    own: float
    market: float
    traded: datetime
    published: datetime


Prices = list[Point | None]


def at(venue: str, day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, ZONES[venue])


def rate_published(day: date) -> datetime:
    return at("US", day + timedelta(days=8 - day.weekday()), RELEASED)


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
            legs = [(venue, d), ("US", m)]
            out.append(Point(price, float(market.closes[m]),
                             min(at(v, day, FIRST_TRADE[v]) for v, day in legs + ([("US", rate)] if rate else [])),
                             max([at(v, day, SETTLED) for v, day in legs] + ([rate_published(rate)] if rate else []))))
    return out


def fit(prices: Prices) -> tuple[float, float | None, float] | None:
    if None in prices:
        return None
    found = ols(returns([p.own for p in prices]), returns([p.market for p in prices]))
    return None if found is None else (found[0], found[2], found[3])


def last_known(weekly: dict[str, Prices], start: int, begins: datetime) -> int | None:
    for end in range(start, ESTIMATION - 1, -1):
        windows = [weekly[m][end - ESTIMATION:end + 1] for m in METHODS]
        if all(p is None or p.published <= begins for w in windows for p in w):
            return None if any(None in w for w in windows) else end
    return None


def out_of_sample(weekly: dict[str, Prices], target: Prices) -> tuple[int, dict[str, float]] | None:
    held, left = [], {m: [] for m in METHODS}
    for start in range(FIRST_HEDGE, len(target) - EVALUATION, EVALUATION):
        first, last = target[start], target[start + EVALUATION]
        end = None if first is None or last is None else last_known(weekly, start, first.traded)
        fits = {m: fit(weekly[m][end - ESTIMATION:end + 1]) for m in METHODS} if end is not None else {}
        if not fits or None in fits.values():
            continue
        own, market = last.own / first.own - 1, last.market / first.market - 1
        held.append(own)
        for m, found in fits.items():
            left[m].append(own - found[0] * market)
    if len(held) < 12 or variance(held) == 0:
        return None
    return len(held), {m: variance(v) / variance(held) for m, v in left.items()}


def category(key: InstrumentKey, classify: Classifier, products: Callable, name: str | None,
             funds: set[InstrumentKey]) -> tuple[str, str]:
    product, found = products(key), classify(key)
    if product is None and key not in funds and (found is None or not found.fund):
        return ((UNCLASSIFIED, "") if found is None else ("US stock" if key.venue == "US" else "Korean stock", ""))
    stored = json.loads(classify.rows.get((key.kind, key.venue, key.symbol), {}).get("evidence") or "{}")
    multiple = product.multiple if product else found.multiple if found else None
    facts = [f for f in (product and product.classification, found) if f]
    index = " ".join(filter(None, [*(f.index for f in facts), stored.get("tracked_index"), stored.get("official_index"),
                                   stored.get("reviewed_index")]))
    title = " ".join(filter(None, [name, stored.get("name")]))
    if multiple is None and key not in funds and not GEARED.search(f"{title} {index}"):
        note = "factor not recorded"
    else:
        note = "" if multiple is None else f"factor {multiple.normalize():f}"
    if multiple is not None and multiple != 1 or multiple is None and GEARED.search(f"{title} {index}"):
        return "Leveraged or inverse ETF", note
    if key.venue == "US":
        return "US ETF", note
    if facts and facts[0].asset_class not in (EQUITY, INDEX, UNKNOWN):
        return "Korean ETF, domestic or other index", note
    country = next((f.country for f in facts if f.country), None)
    if country != "US" if country else not US_INDEX.search(f"{title} {index}"):
        return "Korean ETF, domestic or other index", note
    if HEDGED.search(f"{title} {index}"):
        return "Korean ETF, US index, hedged", note
    return "Korean ETF, US index, " + ("unhedged" if title else "hedging not recorded"), note


def shown(value: float | None, digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def compare(conn: sqlite3.Connection, today: date) -> list[str]:
    rows = series_rows(conn)
    ready = {k: r for k, r in rows.items() if r["covered_through"]}
    calendar = ExchangeCalendar()
    calendar.refresh(conn)
    markets = {b: load_series(conn, ready[k]) for b in BENCHMARKS if (k := InstrumentKey("stock", "US", b)) in ready}
    fx = load_series(conn, ready[FX_KEY]) if FX_KEY in ready else None
    now = utc_now()
    classify, products = classifier_at(conn, now, now), ProductLookup(conn, now)
    names = {InstrumentKey(*r[:3]): r[3] for r in conn.execute("SELECT kind, venue, symbol, name FROM instruments")}
    funds = {*REFERENCES.values(), *(InstrumentKey("stock", "US", b.proxy) for b in load_benchmarks()[1])}
    clocks = {h: calendar.clock(h, last_completed(today, h), WEEKS if h == "weekly" else None) for h in HORIZONS}
    lines = [f"PEM risk alignment check, {VERSION}, {today}. Stored prices only; nothing was requested or written.",
             "calendar = own last close in the period against the benchmark's last close in the period",
             "per_market = risk-2026.1; common = last Korean session of the period and the US session before it", ""]
    for market, key in REFERENCES.items():
        if key in ready:
            side = market == "US"
            clock = clocks["weekly"][-HORIZONS["weekly"] - 1:]
            series = load_series(conn, ready[key])
            odd = calendar.conflicts(market, series.days, clock[0][side], min(clock[-1][side], series.covered_through))
            lines.append(f"{market} sessions against traded days of {key.symbol}: "
                         + (", ".join(map(str, odd)) if odd else "no difference"))
    lines += ["", "beta (R2) per method, then the standard error under common",
              f"{'class':42}{'symbol':10}{'index':6}{'period':9}" + "".join(f"{m:>15}" for m in METHODS) + f"{'s.e.':>8}"]
    tests, seen, ratios, listed = [], set(), {}, []
    for key in sorted((k for k in ready if k.kind == "stock"), key=lambda k: (k.venue, k.symbol)):
        (group, note), security = category(key, classify, products, names.get(key), funds), load_series(conn, ready[key])
        seen.add(group)
        listed.append(f"{group:42}{key.venue}:{key.symbol}" + (f" ({note})" if note else ""))
        for name, market in markets.items():
            if key == InstrumentKey("stock", "US", name):
                continue
            prices = {h: {m: paired(m, security, key.venue, market, fx, h, clocks[h]) for m in METHODS} for h in HORIZONS}
            for horizon, count in HORIZONS.items():
                fits = {m: fit(prices[horizon][m][-count - 1:]) for m in METHODS}
                if any(fits.values()):
                    lines.append(f"{group:42}{key.symbol:10}{name:6}{horizon:9}" + "".join(
                        f"{shown(f and f[0]) + ' (' + shown(f and f[1]) + ')':>15}" for f in fits.values())
                        + f"{shown(fits['common'] and fits['common'][2]):>8}")
            for target in ("calendar", "common"):
                found = out_of_sample(prices["weekly"], prices["weekly"][target])
                if found:
                    tests.append(f"{group:42}{key.symbol:10}{name:6}{target:10}{found[0]:>4}"
                                 + "".join(f"{found[1][m]:>12.3f}" for m in METHODS))
                    ratios.setdefault((group, name, target), []).append(found[1])
    head = "".join(f"{m:>12}" for m in METHODS)
    lines += ["", f"Out of sample: beta from {ESTIMATION} weekly returns, hedge held for {EVALUATION} weeks, no overlap.",
              "Variance of the hedged return divided by the variance of the unhedged return; lower is better.",
              "Every estimation window ends at the last week whose closes and exchange rate were all published before the",
              "first trade of the hedge. That week is the same for the three methods, so all use the same information.",
              "Closes count as published at 20:30 local time, H.10 rates on the Tuesday after their week, 17:00 New York.",
              "Both target alignments are shown because the target return needs one too; compare methods within a target.",
              "Closes are today's vendor-adjusted series, and only securities stored now are tested.",
              f"{'class':42}{'symbol':10}{'index':6}{'target':10}{'n':>4}{head}", *tests, "",
              f"Median per class\n{'class':42}{'index':6}{'target':10}{'n':>4}{head}"]
    lines += [f"{g:42}{b:6}{t:10}{len(v):>4}" + "".join(f"{median(x[m] for x in v):>12.3f}" for m in METHODS)
              for (g, b, t), v in sorted(ratios.items())]
    unscaled = [r[0] for r in conn.execute("""SELECT DISTINCT i.symbol FROM etf_versions v
        JOIN instruments i ON i.instrument_id = v.etf_id LEFT JOIN etf_metadata m ON m.instrument_id = v.etf_id
        WHERE v.source_kind = 'index_proxy' AND v.multiple IS NULL AND m.leverage IS NULL ORDER BY i.symbol""")]
    lines += ["", "Imported index compositions without a factor: " + (", ".join(unscaled) or "none")]
    lines += ["", "Classes, read from the classification and product records", *sorted(listed),
              "", "Classes without a stored security: " + (", ".join(c for c in CLASSES if c not in seen) or "none"),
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
