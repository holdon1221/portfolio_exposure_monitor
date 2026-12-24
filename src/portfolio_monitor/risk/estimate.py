from __future__ import annotations

import bisect
import hashlib
import tomllib
from dataclasses import dataclass, field
from datetime import date, timedelta
from math import fsum, sqrt
from pathlib import Path

from portfolio_monitor.models import dumps

VERSION = "risk-2026.3"
PERIODS = {"monthly": 12, "weekly": 52}
GROUPS = ("market", "sector", "industry")
MAX_GAP = timedelta(days=7)
REGISTRY = Path(__file__).with_name("benchmarks.toml")


@dataclass(frozen=True)
class Benchmark:
    id: str
    group: str
    index: str
    label: str
    proxy: str
    valid_from: date | None = None


@dataclass
class Series:
    provider: str
    convention: str
    closes: dict[date, str]
    start_reached: bool = False
    covered_through: date | None = None
    days: list[date] = field(init=False)

    def __post_init__(self):
        self.days = sorted(self.closes)


def load_benchmarks(path: Path = REGISTRY) -> tuple[str, tuple[Benchmark, ...]]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    found = tuple(Benchmark(**row) for row in data["benchmark"])
    if len({b.id for b in found}) != len(found) or len({b.proxy for b in found}) != len(found) \
            or any(b.group not in GROUPS for b in found):
        raise ValueError("benchmark ids and proxies must be unique and groups known")
    return data["version"], found


def ols(y: list[float], x: list[float]) -> tuple[float, float, float | None, float] | None:
    n = len(y)
    mean_x, mean_y = fsum(x) / n, fsum(y) / n
    sxx = fsum((a - mean_x) ** 2 for a in x)
    if n < 3 or sxx <= 0:
        return None
    beta = fsum((a - mean_x) * (b - mean_y) for a, b in zip(x, y)) / sxx
    alpha = mean_y - beta * mean_x
    sse = fsum((b - alpha - beta * a) ** 2 for a, b in zip(x, y))
    syy = fsum((b - mean_y) ** 2 for b in y)
    return beta, alpha, 1 - sse / syy if syy > 0 else None, sqrt(sse / (n - 2) / sxx)


def returns(prices: list[float]) -> list[float]:
    return [b / a - 1 for a, b in zip(prices, prices[1:])]


def usd_returns(found: dict) -> list[float]:
    closes = [float(c) for c in found["closes"]]
    if "rates" in found:
        closes = [c / float(r) for c, r in zip(closes, found["rates"])]
    if "usdt" in found:
        usd = [float(index) / float(spot) for index, spot in found["usdt"]]
        if found.get("contract"):
            return [move * b / a for move, a, b in zip(returns(closes), usd, usd[1:])]
        closes = [c * u for c, u in zip(closes, usd)]
    return returns(closes)


def volatility(values: list[float], horizon: str) -> float:
    mean = fsum(values) / len(values)
    return sqrt(fsum((v - mean) ** 2 for v in values) / (len(values) - 1) * PERIODS[horizon])


def benchmark_volatility(vectors: dict, horizon: str) -> dict[str, float]:
    return {name: round(volatility(returns([float(c) for c in vector["closes"]]), horizon), 12)
            for name, vector in vectors["benchmarks"].items() if not isinstance(vector, str)}


def digest(value) -> str:
    return hashlib.sha256(dumps(value).encode()).hexdigest()


def benchmark_vectors(benchmarks: tuple[Benchmark, ...], proxies: dict[str, Series], days: list[date]) -> dict:
    out = {}
    for b in benchmarks:
        series = proxies.get(b.proxy)
        if series is None:
            out[b.id] = "benchmark_missing"
        elif b.valid_from and days[0] < b.valid_from:
            out[b.id] = "benchmark_history"
        elif any(d not in series.closes for d in days):
            early = series.start_reached and days[0] < series.days[0]
            out[b.id] = "benchmark_history" if early else "benchmark_missing"
        else:
            out[b.id] = {"provider": series.provider, "closes": [series.closes[d] for d in days]}
    return {"days": [d.isoformat() for d in days], "benchmarks": out}


def observed(days: list[date], points: list[date]) -> list[date | None]:
    out = []
    for i, point in enumerate(points):
        at = bisect.bisect_right(days, point) - 1
        day = days[at] if at >= 0 and point - days[at] <= MAX_GAP else None
        fresh = i == 0 or day is None or day > points[i - 1] or point == points[i - 1]
        out.append(day if fresh else None)
    return out


def sample(security: Series, venue: str, clock: list[tuple[date, date]], fx: Series | None) -> dict:
    points = [us if venue == "US" else cutoff for cutoff, us in clock]
    days = observed(security.days, points)
    if None in days:
        first = security.days[0] if security.days else points[-1]
        young = security.start_reached and first > points[0] and all(d for p, d in zip(points, days) if p >= first)
        return {"reason": "insufficient_history" if young else "missing_prices",
                "available": max(sum(d is not None for d in days) - 1, 0)}
    found = {"days": days, "closes": [security.closes[d] for d in days],
             "early": sum(d != p for p, d in zip(points, days))}
    return found if venue == "US" else with_rates(found, clock, fx)


def with_rates(found: dict, clock: list[tuple[date, date]], fx: Series | None) -> dict:
    us = [day for _, day in clock]
    rated = observed(fx.days, us) if fx and fx.covered_through and fx.covered_through >= us[-1] else [None]
    if None in rated:
        return {"reason": "missing_fx", "available": 0}
    return found | {"rate_days": rated, "rates": [fx.closes[d] for d in rated]}


def sample_won(clock: list[tuple[date, date]], fx: Series | None) -> dict:
    return with_rates({"days": [cutoff for cutoff, _ in clock], "closes": ["1"] * len(clock), "early": 0}, clock, fx)


def sample_crypto(price: Series | None, index: Series, spot: Series, clock: list[tuple[date, date]],
                  contract: bool) -> dict:
    days = [cutoff for cutoff, _ in clock]
    if any(d not in s.closes for s in (index, spot) for d in days):
        return {"reason": "missing_usd_rate", "available": 0}
    if price is not None and (absent := [d for d in days if d not in price.closes]):
        first = price.days[0] if price.days else days[-1]
        young = price.start_reached and absent[-1] < first
        return {"reason": "insufficient_history" if young else "missing_prices",
                "available": max(len(days) - len(absent) - 1, 0)}
    closes = ["1"] * len(days) if price is None else [price.closes[d] for d in days]
    return {"days": days, "closes": closes, "early": 0, "usdt": [[index.closes[d], spot.closes[d]] for d in days]} \
        | ({"contract": True} if contract else {})


def estimate(found: dict, vectors: dict) -> dict[str, list | str]:
    y, out = usd_returns(found), {}
    for name, vector in vectors["benchmarks"].items():
        if isinstance(vector, str):
            out[name] = vector
            continue
        fit = ols(y, returns([float(c) for c in vector["closes"]]))
        out[name] = "no_variation" if fit is None else [None if v is None else round(v, 10) for v in fit]
    return out
