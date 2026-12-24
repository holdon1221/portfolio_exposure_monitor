from __future__ import annotations

import bisect
import calendar
import hashlib
import tomllib
from dataclasses import dataclass, field
from datetime import date, timedelta
from math import fsum, sqrt
from pathlib import Path

from portfolio_monitor.models import dumps

VERSION = "risk-2026.1"
HORIZONS = {"monthly": 60, "weekly": 104}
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


def period_end(day: date, horizon: str) -> date:
    if horizon == "weekly":
        return day - timedelta(days=day.weekday()) + timedelta(days=4)
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def last_completed(today: date, horizon: str) -> date:
    end = period_end(today, horizon)
    if end < today:
        return end
    return end - timedelta(days=7) if horizon == "weekly" else today.replace(day=1) - timedelta(days=1)


def window(end: date, horizon: str) -> list[date]:
    ends = [end]
    for _ in range(HORIZONS[horizon]):
        last = ends[-1]
        ends.append(last - timedelta(days=7) if horizon == "weekly" else last.replace(day=1) - timedelta(days=1))
    return ends[::-1]


def endpoints(days: list[date], horizon: str) -> dict[date, date]:
    return {period_end(day, horizon): day for day in days}


def before(days: list[date], limit: date, strict: bool) -> date | None:
    at = (bisect.bisect_left if strict else bisect.bisect_right)(days, limit) - 1
    return days[at] if at >= 0 and limit - days[at] <= MAX_GAP else None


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


def sample(security: Series, venue: str, horizon: str, end: date, reference: Series, us_days: list[date],
           fx: Series) -> dict:
    ends, own = window(end, horizon), endpoints(security.days, horizon)
    market = endpoints(reference.days, horizon)
    usable = [e for e in ends if e in own and e in market and market[e] - own[e] <= MAX_GAP]
    if len(usable) < len(ends):
        first = min(own, default=end)
        young = security.start_reached and first > ends[0] and all(e in usable for e in ends if e >= first)
        return {"reason": "insufficient_history" if young else "missing_prices",
                "available": max(len(usable) - 1, 0)}
    days = [own[e] for e in ends]
    if venue == "US":
        return {"days": days, "paired": days, "closes": [security.closes[d] for d in days]}
    paired = [before(us_days, d, strict=True) for d in days]
    rated = [p and before(fx.days, p, strict=False) for p in paired]
    if None in paired or None in rated:
        return {"reason": "missing_fx" if None not in paired else "benchmark_missing", "available": 0}
    return {"days": days, "paired": paired, "closes": [security.closes[d] for d in days],
            "rate_days": rated, "rates": [fx.closes[d] for d in rated]}


def estimate(found: dict, vectors: dict) -> dict[str, list | str]:
    closes = [float(c) for c in found["closes"]]
    if "rates" in found:
        closes = [c / float(r) for c, r in zip(closes, found["rates"])]
    y, out = returns(closes), {}
    for name, vector in vectors["benchmarks"].items():
        if isinstance(vector, str):
            out[name] = vector
            continue
        fit = ols(y, returns([float(c) for c in vector["closes"]]))
        out[name] = "no_variation" if fit is None else [None if v is None else round(v, 10) for v in fit]
    return out
