from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from math import fsum, sqrt

from portfolio_monitor.exposure.valuation import PROVIDER_REL_TOLERANCE
from portfolio_monitor.risk.estimate import PERIODS, volatility
from portfolio_monitor.risk.exposure import DOLLARS, SECURITIES_ONLY, ZERO, Component, Estimates, components, entries, \
    portfolio_volatility

MATRIX_SIZE = 12


def _centered(values: list[float]) -> list[float]:
    mean = fsum(values) / len(values)
    return [v - mean for v in values]


def euler(parts: list[tuple[Decimal, list[float]]], horizon: str) -> tuple[float | None, list[tuple | None]]:
    total = portfolio_volatility(parts, horizon)
    if not total:
        return total, [None] * len(parts)
    weights = [float(w) for w, _ in parts]
    moves = [_centered(r) if r else [] for _, r in parts]
    periods = max(len(m) for m in moves)
    portfolio = [fsum(w * m[t] for w, m in zip(weights, moves) if m) for t in range(periods)]
    variance = fsum(v * v for v in portfolio)
    out = []
    for w, m in zip(weights, moves):
        share = fsum(a * b for a, b in zip(m, portfolio)) / variance
        out.append((share * total, w * share * total, w * share))
    return total, out


def correlation(rows: list[list[float]]) -> list[list[float]]:
    units = []
    for row in rows:
        centered = _centered(row)
        norm = sqrt(fsum(v * v for v in centered))
        units.append([v / norm for v in centered])
    return [[1.0 if a is b else max(-1.0, min(1.0, fsum(x * y for x, y in zip(a, b)))) for b in units] for a in units]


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


def portfolio_view(accounts: dict[str, dict], account: str, estimates: Estimates, minute: datetime) -> dict:
    version = estimates.basis(minute)[0]
    if version is None or version in SECURITIES_ONLY or any(
            "contracts" not in p for name, p in accounts.items() if name != "*"):
        return {"reason": "estimate_pending", "components": [], "coverage": None, "correlation": None,
                "volatility_pct": None}
    payload = accounts[account]
    nav = Decimal(payload["nav"]) if payload.get("nav") is not None else None
    defined = nav is not None and nav > 0 and payload["status"] == "ok"
    found = components(accounts, account, estimates, minute)
    modeled = [c for c in found if c.returns is not None and (c.value or not c.unvalued)]
    gap, material = unattributed(accounts, account)
    left_out = material or any(c.unvalued or c.returns is None and c.value for c in found)
    if left_out and not any(c.returns and c.value for c in modeled):
        modeled = []
    total, shares = euler([(c.value / nav, c.returns) for c in modeled], estimates.horizon) if defined else (None, [])
    split = {id(c): share for c, share in zip(modeled, shares)}
    rows = sorted((_row(c, nav if defined else None, split.get(id(c)), estimates.horizon) for c in found),
                  key=lambda r: (r["risk_pct"] is None, -abs(r["risk_pct"] or 0), -abs(r["value"])))
    coverage = {side: _coverage([c for c in found if c.contract == contract])
                for side, contract in (("capital", False), ("contracts", True))}
    complete = not material and all(c.returns is not None and not c.unvalued for c in found)
    listed = sorted((c for c in modeled if c.returns and split.get(id(c)) and volatility(c.returns, estimates.horizon) > 0),
                    key=lambda c: -abs(split[id(c)][2]))[:MATRIX_SIZE]
    return {"reason": "incomplete_nav" if not defined else "no_estimate" if total is None else
            "no_variation" if total == 0 else None,
            "volatility_pct": None if total is None else total * 100, "components": rows,
            "coverage": coverage | {"unattributed": gap, "complete": complete},
            "periods_per_year": PERIODS[estimates.horizon],
            "correlation": {"labels": [{"kind": c.key.kind, "symbol": c.key.symbol, "contract": c.contract} for c in listed],
                            "rows": correlation([c.returns for c in listed])}}


def _coverage(found: list[Component]) -> dict:
    gross = sum((c.gross for c in found), ZERO)
    modeled = sum((c.gross for c in found if c.returns is not None), ZERO)
    return {"gross": gross, "net": sum((c.value for c in found), ZERO), "modeled": modeled,
            "modeled_pct": modeled / gross * 100 if gross else None, "count": len(found),
            "modeled_count": sum(c.returns is not None for c in found)}


def _row(c: Component, nav: Decimal | None, share: tuple | None, horizon: str) -> dict:
    weight = c.value / nav * 100 if nav else None
    days = c.found.get("days") or [None]
    return {"kind": c.key.kind, "venue": c.key.venue, "symbol": c.key.symbol, "contract": c.contract, "value": c.value,
            "capital_pct": None if c.contract else weight, "exposure_pct": weight,
            "volatility_pct": None if c.returns is None else volatility(c.returns, horizon) * 100 if c.returns else 0.0,
            "marginal_pct": share[0] * 100 if share else None, "contribution_pct": share[1] * 100 if share else None,
            "risk_pct": share[2] * 100 if share else None, "reason": c.reason or ("unvalued" if c.unvalued else None),
            "constant": c.key == DOLLARS, "available": c.found.get("available"), "provider": c.found.get("provider"),
            "convention": c.found.get("convention"), "window_start": days[0], "window_last": days[-1]}
