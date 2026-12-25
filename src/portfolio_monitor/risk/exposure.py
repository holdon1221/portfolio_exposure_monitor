from __future__ import annotations

import json
import sqlite3
import zlib
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from math import fsum

from portfolio_monitor.models import InstrumentKey, dumps, iso, parse_iso
from portfolio_monitor.exposure.valuation import DERIVATIVES, PROVIDER_REL_TOLERANCE
from portfolio_monitor.risk.estimate import Benchmark, usd_returns, volatility
from portfolio_monitor.risk.updater import eligible
from portfolio_monitor.storage.db import write_tx

ZERO = Decimal(0)
ROUNDING = 1e-9
PER_MARKET = "risk-2026.1"
SECURITIES_ONLY = frozenset({PER_MARKET, "risk-2026.2"})
DOLLARS = InstrumentKey("cash", "FIAT", "USD")
EXPIRES = {"weekly": 35, "monthly": 75}
UNSUPPORTED = {"swap": "derivative", "futures": "derivative", "option": "derivative", "unsupported": "derivative",
               "fx": "fx", "asset": "crypto"}


@dataclass(frozen=True)
class Entry:
    account: str
    key: InstrumentKey
    value: Decimal | None
    contract: bool = False
    reason: str | None = None


def _merged(holdings) -> list[list]:
    merged: dict[InstrumentKey, list] = {}
    for key, value in holdings:
        row = merged.setdefault(key, [ZERO, 0])
        row[0] += value or ZERO
        row[1] += value is None
    return [[k.kind, k.venue, k.symbol, None if missing else value]
            for k, (value, missing) in sorted(merged.items(), key=lambda kv: (kv[0].kind, kv[0].venue, kv[0].symbol))]


def account_payload(holdings: list[tuple[InstrumentKey, Decimal | None]], nav: Decimal | None, status: str,
                    balances=(), contracts=()) -> dict:
    return {"nav": nav, "status": status, "positions": _merged(holdings), "balances": _merged(balances),
            "contracts": [[k.kind, k.venue, k.symbol, value, reason] for k, value, reason in contracts]}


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
        self.recorded = conn.execute("""SELECT DISTINCT recorded_at, version, window_end FROM risk_estimates
                                        WHERE horizon = ? ORDER BY recorded_at""", (horizon,)).fetchall()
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
        rows = [r for r in self.recorded if r["recorded_at"] <= known]
        if not rows:
            return None, None
        version = rows[-1]["version"]
        return version, None if version == PER_MARKET else max(r["window_end"] for r in rows if r["version"] == version)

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


def entries(accounts: dict[str, dict], account: str, version: str | None = None) -> list[Entry]:
    out = []
    for name, payload in sorted(accounts.items()):
        if name == "*" or account not in ("*", name):
            continue
        whole = "contracts" in payload and version not in SECURITIES_ONLY
        rows = [(*row, None) for row in payload["positions"] if not (whole and row[0] in DERIVATIVES)]
        contracts = payload["contracts"] if whole else []
        if whole:
            rows += [(*row, None) for row in payload["balances"]]
        for listed, contract in ((rows, False), (contracts, True)):
            out += [Entry(name, InstrumentKey(kind, venue, symbol), None if value is None else Decimal(value), contract,
                          reason) for kind, venue, symbol, value, reason in listed]
    return out


def recorded_keys(conn: sqlite3.Connection) -> set[InstrumentKey]:
    return {e.key for _, accounts in load_days(conn)[-1:] for e in entries(accounts, "*")}


def out_of_scope(entry: Entry, version: str | None) -> str | None:
    key = entry.key
    if entry.reason and entry.reason != "unvalued":
        return entry.reason
    if key.kind == "stock" and eligible(key):
        return None
    if version in SECURITIES_ONLY or key.kind == "fx" or key.kind in DERIVATIVES and not entry.contract:
        return UNSUPPORTED.get(key.kind, "unsupported_instrument")
    if key.kind == "cash":
        return None if key == DOLLARS or eligible(key) else "unsupported_currency"
    return None if eligible(key) else "unsupported_instrument"


def contributions(accounts: dict[str, dict], account: str, benchmark: Benchmark, estimates: Estimates,
                  minute: datetime) -> list[dict]:
    rows = []
    version = estimates.basis(minute)[0]
    for entry in entries(accounts, account, version):
        key, value = entry.key, entry.value
        row = {"account": entry.account, "kind": key.kind, "venue": key.venue, "symbol": key.symbol, "value": value,
               "contract": entry.contract, "beta": None, "exposure": None, "reason": out_of_scope(entry, version)}
        row["supported"] = row["reason"] is None
        rows.append(row)
        if not row["supported"]:
            continue
        if key == DOLLARS:
            row |= {"reason": "unvalued"} if value is None else {"beta": 0.0, "exposure": ZERO}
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
    nav = accounts[account].get("nav")
    if nav is None or Decimal(nav) <= 0:
        return None
    found = components(accounts, account, estimates, minute)
    return portfolio_volatility([(c.value / Decimal(nav), c.returns) for c in found if c.returns is not None],
                                estimates.horizon)


def portfolio_volatility(parts: list[tuple[Decimal, list[float]]], horizon: str) -> float | None:
    if not parts or len({len(r) for _, r in parts if r}) > 1:
        return None
    weighted = [[float(w) * v for v in r] for w, r in parts if r]
    if not weighted:
        return 0.0
    total = volatility([fsum(row) for row in zip(*weighted)], horizon)
    return total if total > ROUNDING * fsum(volatility(p, horizon) for p in weighted) else 0.0


@dataclass
class Component:
    key: InstrumentKey
    contract: bool
    value: Decimal
    reason: str | None
    supported: bool
    found: dict
    returns: list[float] | None
    unvalued: int = 0
    gross: Decimal = ZERO


def components(accounts: dict[str, dict], account: str, estimates: Estimates, minute: datetime) -> list[Component]:
    version, merged = estimates.basis(minute)[0], {}
    for entry in entries(accounts, account, version):
        scope = out_of_scope(entry, version)
        found = merged.get((entry.key, entry.contract, scope))
        if found is None:
            estimate = estimates.at(entry.key, minute) if scope is None and entry.key != DOLLARS else {}
            reason = scope or estimate.get("reason")
            found = merged[entry.key, entry.contract, scope] = Component(
                entry.key, entry.contract, ZERO, reason, scope is None, estimate,
                None if reason else usd_returns(estimate) if estimate else [])
        found.value += entry.value or ZERO
        found.gross += abs(entry.value or ZERO)
        found.unvalued += entry.value is None
    return list(merged.values())


def unattributed(accounts: dict[str, dict], account: str) -> tuple[Decimal, bool]:
    total, material = ZERO, False
    for name, payload in accounts.items():
        if name == "*" or account not in ("*", name) or payload.get("nav") is None:
            continue
        values = [e.value for e in entries({name: payload}, name) if not e.contract]
        if None in values:
            material = True
            continue
        nav = Decimal(payload["nav"])
        gap = nav - sum(values, ZERO)
        total += gap
        material |= abs(gap) > abs(nav) * PROVIDER_REL_TOLERANCE
    return total, material


def undetermined(parts: list[tuple], nav: Decimal | None, material: bool) -> bool:
    edge = abs(nav or ZERO) * PROVIDER_REL_TOLERANCE
    net, left = {}, ZERO
    for key, value, known, varies in parts:
        if value is None:
            material = True
        elif not known:
            left += abs(value)
        elif varies:
            net[key] = net.get(key, ZERO) + value
    return (material or left > edge) and all(abs(v) <= edge for v in net.values())


def summarize(rows: list[dict], accounts: dict[str, dict], account: str, modeled: float | None = None) -> dict:
    payload = accounts[account]
    supported = [r for r in rows if r["supported"]]
    counted = [r for r in supported if r["exposure"] is not None]
    risky = [r for r in counted if "benchmarks" in r]
    nav = Decimal(payload["nav"]) if payload.get("nav") is not None else None
    material = unattributed(accounts, account)[1]
    unknown = undetermined([((r["kind"], r["venue"], r["symbol"], r["contract"]), r["value"], r["exposure"] is not None,
                             "benchmarks" in r) for r in rows], nav, material)
    if unknown:
        counted = []
    capital = sum((abs(r["value"]) for r in counted if not r["contract"]), ZERO)
    gross = sum((abs(r["value"]) for r in supported if r["value"] is not None), ZERO)
    covered = sum((abs(r["value"]) for r in counted), ZERO)
    exposure = sum((r["exposure"] for r in counted), ZERO) if counted or not (supported or unknown) else None
    defined = nav is not None and nav > 0 and payload["status"] == "ok"
    reasons = {r["reason"] for r in rows if r["exposure"] is None}
    beta = exposure / nav if defined and exposure is not None else None
    sigma = risky[0]["benchmark_volatility"] if len({r["benchmarks"] for r in risky}) == 1 else None
    fitted = abs(float(beta)) * sigma if beta is not None and sigma is not None else None
    return {"reason": None if exposure is not None else reasons.pop() if len(reasons) == 1 else "no_estimate",
            "exposure": exposure, "beta": beta, "r2": min(1.0, (fitted / modeled) ** 2) if fitted is not None and modeled else None,
            "benchmark_volatility_pct": None if sigma is None else sigma * 100,
            "volatility_exposure_pct": None if fitted is None else fitted * 100,
            "supported": len(supported), "estimated": len(counted), "supported_value": gross, "covered_value": covered,
            "coverage_pct": covered / gross * 100 if gross else None,
            "nav_coverage_pct": capital / nav * 100 if defined else None,
            "complete": not material and all(r["exposure"] is not None for r in rows)}


def excluded(rows: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in rows:
        if not r["supported"]:
            found = out.setdefault(r["reason"], {"count": 0, "value": ZERO})
            found["count"] += 1
            found["value"] += abs(r["value"] or ZERO)
    return out
