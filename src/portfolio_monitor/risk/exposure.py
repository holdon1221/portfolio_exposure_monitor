from __future__ import annotations

import json
import sqlite3
import zlib
from datetime import date, datetime
from decimal import Decimal
from math import fsum

from portfolio_monitor.models import InstrumentKey, dumps, iso, parse_iso
from portfolio_monitor.risk.estimate import Benchmark, usd_returns, volatility
from portfolio_monitor.risk.updater import eligible
from portfolio_monitor.storage.db import write_tx

ZERO = Decimal(0)
ROUNDING = 1e-9
PER_MARKET = "risk-2026.1"
EXPIRES = {"weekly": 35, "monthly": 75}
UNSUPPORTED = {"swap": "derivative", "futures": "derivative", "option": "derivative", "unsupported": "derivative",
               "fx": "fx", "asset": "crypto"}


def account_payload(holdings: list[tuple[InstrumentKey, Decimal | None]], nav: Decimal | None, status: str) -> dict:
    merged: dict[InstrumentKey, list] = {}
    for key, value in holdings:
        row = merged.setdefault(key, [ZERO, 0])
        row[0] += value or ZERO
        row[1] += value is None
    return {"nav": nav, "status": status, "positions": [
        [k.kind, k.venue, k.symbol, None if missing else value]
        for k, (value, missing) in sorted(merged.items(), key=lambda kv: (kv[0].kind, kv[0].venue, kv[0].symbol))]}


def record_day(conn: sqlite3.Connection, minute: datetime, payloads: dict[str, dict]) -> None:
    stamp = iso(minute)
    with write_tx(conn):
        conn.executemany("""INSERT INTO risk_days (day, account_key, minute, payload) VALUES (?, ?, ?, ?)
                            ON CONFLICT (day, account_key) DO UPDATE SET minute = excluded.minute,
                            payload = excluded.payload WHERE excluded.minute >= risk_days.minute""",
                         [(stamp[:10], key, stamp, zlib.compress(dumps(p).encode())) for key, p in payloads.items()])


def load_days(conn: sqlite3.Connection, since: str | None = None) -> list[tuple[datetime, dict[str, dict]]]:
    first = since or conn.execute("SELECT MAX(day) FROM risk_days").fetchone()[0]
    days: dict[str, dict[str, tuple[str, dict]]] = {}
    for r in conn.execute("SELECT * FROM risk_days WHERE day >= ? ORDER BY day", (first or "",)):
        days.setdefault(r["day"], {})[r["account_key"]] = r["minute"], json.loads(zlib.decompress(r["payload"]))
    out = []
    for rows in days.values():
        if "*" in rows:
            minute = rows["*"][0]
            out.append((parse_iso(minute), {key: payload for key, (at, payload) in rows.items() if at == minute}))
    return out


class Estimates:
    def __init__(self, conn: sqlite3.Connection, horizon: str, keys: set[InstrumentKey]):
        self.conn, self.horizon = conn, horizon
        self.rows: dict[InstrumentKey, list[sqlite3.Row]] = {}
        self.cache: dict[int, dict] = {}
        self.bases: dict[str, tuple[str | None, str | None]] = {}
        self.windows = conn.execute("""SELECT version, window_end, MIN(recorded_at) AS since FROM risk_estimates
                                       WHERE horizon = ? GROUP BY version, window_end""", (horizon,)).fetchall()
        for r in conn.execute("""SELECT e.estimate_id, e.window_end, e.recorded_at, e.version, i.kind, i.venue, i.symbol
                                 FROM risk_estimates e JOIN instruments i USING (instrument_id) WHERE e.horizon = ?
                                 ORDER BY e.window_end DESC, e.revision DESC""", (horizon,)):
            key = InstrumentKey(r["kind"], r["venue"], r["symbol"])
            if key in keys:
                self.rows.setdefault(key, []).append(r)

    def basis(self, minute: datetime) -> tuple[str | None, str | None]:
        known = iso(minute.replace(second=59, microsecond=999999))
        if known not in self.bases:
            self.bases[known] = self._basis(known)
        return self.bases[known]

    def _basis(self, known: str) -> tuple[str | None, str | None]:
        started: dict[str, str] = {}
        for r in self.windows:
            if r["since"] <= known:
                started[r["version"]] = min(started.get(r["version"], r["since"]), r["since"])
        if not started:
            return None, None
        version = max(started, key=started.get)
        if version == PER_MARKET:
            return version, None
        return version, max(r["window_end"] for r in self.windows if r["version"] == version and r["since"] <= known)

    def at(self, key: InstrumentKey, minute: datetime) -> dict:
        known = iso(minute.replace(second=59, microsecond=999999))
        version, window = self.basis(minute)
        row = next((r for r in self.rows.get(key, ()) if r["recorded_at"] <= known and r["version"] == version
                    and window in (None, r["window_end"])), None)
        if row is None:
            return {"reason": "estimate_pending"}
        if row["estimate_id"] not in self.cache:
            blob = self.conn.execute("SELECT payload FROM risk_estimates WHERE estimate_id = ?",
                                     (row["estimate_id"],)).fetchone()[0]
            self.cache[row["estimate_id"]] = json.loads(zlib.decompress(blob))
        found = {**self.cache[row["estimate_id"]], "window_end": row["window_end"], "version": row["version"]}
        if "reason" not in found and (minute.date() - date.fromisoformat(row["window_end"])).days > EXPIRES[self.horizon]:
            found["reason"] = "estimate_expired"
        return found


def holdings(accounts: dict[str, dict], account: str) -> list[tuple[str, InstrumentKey, Decimal | None]]:
    return [(name, InstrumentKey(kind, venue, symbol), None if value is None else Decimal(value))
            for name, payload in sorted(accounts.items()) if name != "*" and account in ("*", name)
            for kind, venue, symbol, value in payload["positions"]]


def contributions(accounts: dict[str, dict], account: str, benchmark: Benchmark, estimates: Estimates,
                  minute: datetime) -> list[dict]:
    rows = []
    for name, key, value in holdings(accounts, account):
        row = {"account": name, "kind": key.kind, "venue": key.venue, "symbol": key.symbol, "value": value,
               "beta": None, "exposure": None, "reason": None}
        rows.append(row)
        if not eligible(key):
            row["reason"] = UNSUPPORTED.get(key.kind, "unsupported_instrument")
            continue
        found = estimates.at(key, minute)
        row |= {k: found.get(k) for k in ("window_end", "provider", "convention", "alignment", "version", "available", "early", "benchmarks")}
        result = found.get("reason") or found["results"].get(benchmark.id, "benchmark_missing")
        if isinstance(result, str):
            row["reason"] = result
            continue
        beta, alpha, r2, error = result
        row |= {"beta": beta, "alpha": alpha, "r2": r2, "standard_error": error, "observations": len(found["days"]) - 1,
                "window_start": found["days"][0], "window_last": found["days"][-1],
                "benchmark_volatility": found.get("volatility", {}).get(benchmark.id)}
        if value is None:
            row["reason"] = "unvalued"
        else:
            row["exposure"] = value * Decimal(str(beta))
    return rows


def modeled_volatility(accounts: dict[str, dict], account: str, estimates: Estimates, minute: datetime) -> float | None:
    parts = []
    nav = accounts[account].get("nav")
    if nav is None or Decimal(nav) <= 0:
        return None
    for _, key, value in holdings(accounts, account):
        found = estimates.at(key, minute) if eligible(key) and value is not None else {"reason": "excluded"}
        if "reason" not in found:
            weight = float(value / Decimal(nav))
            parts.append([weight * r for r in usd_returns(found)])
    if not parts or len({len(p) for p in parts}) > 1:
        return None
    total = volatility([fsum(row) for row in zip(*parts)], estimates.horizon)
    return total if total > ROUNDING * fsum(volatility(p, estimates.horizon) for p in parts) else 0.0


def summarize(rows: list[dict], payload: dict | None, modeled: float | None = None) -> dict:
    supported = [r for r in rows if r["kind"] == "stock" and r["venue"] in ("US", "XKRX")]
    counted = [r for r in supported if r["exposure"] is not None]
    gross = sum((abs(r["value"]) for r in supported if r["value"] is not None), ZERO)
    covered = sum((abs(r["value"]) for r in counted), ZERO)
    exposure = sum((r["exposure"] for r in counted), ZERO) if counted or not supported else None
    nav = Decimal(payload["nav"]) if payload and payload.get("nav") is not None else None
    defined = nav is not None and nav > 0 and payload["status"] == "ok"
    reasons = {r["reason"] for r in supported if r["exposure"] is None}
    beta = exposure / nav if defined and exposure is not None else None
    sigma = counted[0]["benchmark_volatility"] if counted and len({r["benchmarks"] for r in counted}) == 1 else None
    fitted = abs(float(beta)) * sigma if beta is not None and sigma is not None else None
    return {"reason": reasons.pop() if exposure is None and len(reasons) == 1 else None, "exposure": exposure,
            "beta": beta, "r2": min(1.0, (fitted / modeled) ** 2) if fitted is not None and modeled else None,
            "benchmark_volatility_pct": None if sigma is None else sigma * 100,
            "volatility_exposure_pct": None if fitted is None else fitted * 100,
            "supported": len(supported), "estimated": len(counted), "supported_value": gross, "covered_value": covered,
            "coverage_pct": covered / gross * 100 if gross else None,
            "nav_coverage_pct": covered / nav * 100 if defined else None, "complete": len(counted) == len(supported)}


def excluded(rows: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in rows:
        if r["reason"] in ("derivative", "fx", "crypto", "unsupported_instrument"):
            found = out.setdefault(r["reason"], {"count": 0, "value": ZERO})
            found["count"] += 1
            found["value"] += abs(r["value"] or ZERO)
    return out
