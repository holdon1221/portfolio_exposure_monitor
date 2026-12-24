from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from portfolio_monitor.classification.resolver import classifier_at
from portfolio_monitor.config import AccountConfig
from portfolio_monitor.etf.rebalance import carried_forward
from portfolio_monitor.etf.versions import Composer, component_keys
from portfolio_monitor.exposure.aggregate import aggregate, index_evidence
from portfolio_monitor.exposure.valuation import AccountValuation, add_known, value_account
from portfolio_monitor.market.book import QuoteBook
from portfolio_monitor.risk.exposure import account_payload
from portfolio_monitor.models import InstrumentKey, currency_config_digest, iso, parse_iso
from portfolio_monitor.storage import repo

CALCULATION_VERSION = "calc-2026.13"
QUALITY_ORDER = ("exact", "proxy", "stale")


@dataclass
class Snapshot:
    minute: datetime
    totals: dict
    exposures: dict[str, dict]
    inputs: list[tuple[str, str]]
    accounts: dict[str, dict] = field(default_factory=dict)
    knowledge_used: datetime | None = None
    identity: list[tuple[str, str]] = field(default_factory=list)
    risk: dict[str, dict] = field(default_factory=dict)


def _price_keys(fetches) -> list[InstrumentKey]:
    keys = set()
    for fetch in fetches:
        for p in fetch.positions:
            keys.add(p.instrument)
            if p.instrument.kind == "swap":
                spec = p.extra.get("spec") if isinstance(p.extra.get("spec"), dict) else {}
                for code in (p.currency, spec.get("settleCcy"), spec.get("ctValCcy")):
                    if isinstance(code, str) and code:
                        keys.add(InstrumentKey("asset", "CRYPTO", code))
    return sorted(keys, key=lambda k: (k.kind, k.venue, k.symbol))


def merge_currencies(valuations: dict, states: dict) -> tuple[dict, bool]:
    included = {a for a, s in states.items()
                if s.get("nav_krw") is not None and s.get("nav_quality") != "indeterminate"}
    currencies: dict[str, dict] = {}
    for account, v in valuations.items():
        excluded = account not in included
        for key, row in v.currencies.items():
            merged = currencies.setdefault(f"{key}|excluded" if excluded else key,
                                           {**row, "native": None, "krw": None, "native_partial": False,
                                            "krw_partial": False, "excluded": excluded})
            for field_name in ("krw", "native") if row["kind"] != "unattributed" else ("krw",):
                add_known(merged, field_name, row[field_name], row.get(f"{field_name}_partial", False))
    complete = included == set(states) and all(valuations[a].currency_complete for a in included)
    return currencies, complete


def compute_snapshot(conn: sqlite3.Connection, accounts: list[AccountConfig], book: QuoteBook, minute: datetime,
                     boundary: datetime, knowledge: datetime, compose, stale_after: timedelta,
                     drop_after: timedelta, products=None, corrected: dict | None = None) -> Snapshot:
    states: dict[str, dict] = {}
    fetches = {}
    inputs: list[tuple[str, str]] = [("calculation", CALCULATION_VERSION), ("currencies", currency_config_digest())]
    recorded: list[datetime] = []
    for account in (a for a in accounts if a.enabled):
        run = repo.latest_successful_run(conn, account.id, boundary, knowledge)
        age = None if run is None else boundary - parse_iso(run["observed_at"])
        if run is None or age > drop_after:
            states[account.id] = {"status": "missing", "observed_at": run["observed_at"] if run else None}
            continue
        states[account.id] = {"status": "fresh" if age <= stale_after else "stale", "observed_at": run["observed_at"],
                              "age_seconds": int(age.total_seconds())}
        rebuilt = (corrected or {}).get(run["run_id"])
        fetches[account.id] = rebuilt or repo.load_fetch(conn, run["run_id"])
        inputs.append(("run", run["run_id"]))
        if rebuilt is not None:
            inputs.append(("rebuilt", run["run_id"]))
        recorded.append(parse_iso(run["recorded_at"]))
    keys = _price_keys(fetches.values())
    if compose is None:
        extra = component_keys(conn, set(keys), boundary, knowledge)
        keys = sorted(set(keys) | extra, key=lambda k: (k.kind, k.venue, k.symbol))
    market, refs, stale_quotes, quotes_recorded = book.market(keys, boundary, knowledge)
    inputs.extend(refs)
    if compose is None:
        compose = Composer(conn, market, boundary, knowledge,
                           lambda version: carried_forward(conn, version, boundary, knowledge))
    if quotes_recorded is not None:
        recorded.append(quotes_recorded)
    classify = classifier_at(conn, boundary, knowledge)
    valuations: dict[str, AccountValuation] = {}
    lookup = products(knowledge) if products else None
    for account_id, fetch in fetches.items():
        valuation = value_account(fetch, market, classify, compose, lookup)
        valuations[account_id] = valuation
        state = states[account_id]
        state["nav_krw"] = valuation.nav_krw
        state["nav_quality"] = valuation.nav_quality if valuation.nav_krw is not None else "indeterminate"
        state["unvalued"] = valuation.unvalued
        state["flags"] = valuation.flags
        state["residual_krw"] = sum((r for _, r in valuation.residuals), Decimal(0))
        state["residuals"] = [{"path": "/".join(path), "krw": r} for path, r in valuation.residuals]
    inputs.extend(("classification", ref) for ref in sorted(classify.used))
    inputs.extend(("product", ref) for ref in sorted({r for v in valuations.values() for r in v.products}
                                                       | (lookup.used if lookup is not None else set())))
    if lookup is not None and lookup.recorded is not None:
        recorded.append(lookup.recorded)
    if isinstance(compose, Composer):
        inputs.extend(("etf_version", ref) for ref in sorted(compose.used, key=int))
        inputs.extend(("isin", ref) for ref in sorted(compose.isins_used))
        recorded.append(compose.recorded)
    recorded.append(repo.latest_classification_recorded(conn, knowledge))
    missing = sorted(a for a, s in states.items() if s["status"] == "missing")
    indeterminate = sorted(a for a, s in states.items() if s.get("nav_quality") == "indeterminate")
    ratios_defined = not missing and not indeterminate
    known = [s["nav_krw"] for s in states.values() if s.get("nav_krw") is not None
             and s.get("nav_quality") != "indeterminate"]
    nav = sum(known, Decimal(0)) if known else None
    if not ratios_defined:
        nav_quality = "partial"
    elif any(s["status"] == "stale" for s in states.values()):
        nav_quality = "stale"
    else:
        nav_quality = max((s["nav_quality"] for s in states.values()), key=QUALITY_ORDER.index, default="exact")
    complete = ratios_defined and nav_quality == "exact"
    leaves = [leaf for v in valuations.values() for leaf in v.leaves]
    unvalued = [f"{a}:{u}" for a, v in valuations.items() for u in v.unvalued]
    derivatives = [{**d, "account": a} for a, v in valuations.items() for d in v.derivatives]
    inputs_exact = all(v.nav_inputs_exact for v in valuations.values())
    currencies, currency_complete = merge_currencies(valuations, states)
    fx_legs = [{**leg, "account": a} for a, v in valuations.items() for leg in v.fx_legs]
    evidence = index_evidence(leaves)
    portfolio = aggregate(leaves, nav, ratios_defined, unvalued, derivatives, complete and inputs_exact, not missing,
                          currencies=currencies, fx_legs=fx_legs, currency_complete=currency_complete, evidence=evidence)
    portfolio["accounts"] = states
    portfolio["unvalued"] = unvalued
    portfolio["nav_complete"] = complete
    portfolio["ratios_defined"] = ratios_defined
    portfolio["etf_flags"] = sorted(compose.flags) if isinstance(compose, Composer) else []
    exposures = {"*": portfolio}
    for account_id, state in states.items():
        if account_id not in valuations:
            exposures[account_id] = {"status": "missing", "nav": None, "totals": None, "dimensions": {}}
            continue
        v = valuations[account_id]
        own_complete = v.nav_krw is not None and state["nav_quality"] != "indeterminate"
        exposures[account_id] = aggregate(v.leaves, v.nav_krw, own_complete, v.unvalued, v.derivatives,
                                          state["nav_quality"] == "exact" and state["status"] == "fresh"
                                          and v.nav_inputs_exact, currencies=v.currencies, fx_legs=v.fx_legs,
                                          currency_complete=v.currency_complete, evidence=evidence)
        exposures[account_id]["status"] = state["status"]
    stale_sources = sorted([f"account:{a}" for a, s in states.items() if s["status"] == "stale"] + stale_quotes)
    t = portfolio["totals"]
    totals = {"nav_krw": nav, "usd_krw": market.fx.get("USD"), "cash": t["cash"], "stablecoins": t["stablecoins"],
              "long": t["long"], "short": t["short"], "net": t["net"], "gross": t["gross"], "nav_quality": nav_quality,
              "completeness": "complete" if complete else "partial", "missing_accounts": missing + indeterminate,
              "stale_sources": stale_sources}
    knowledge_used = max([boundary] + [r for r in recorded if r is not None])
    identity = [i for i in inputs if i[0] not in ("price", "fx")] + list(market.quotes)
    risk = {a: account_payload(valuations[a].holdings if a in valuations else [], s.get("nav_krw"),
                               s["status"] if s["status"] == "missing" else
                               "indeterminate" if s["nav_quality"] == "indeterminate" else "ok",
                               valuations[a].balances if a in valuations else [],
                               valuations[a].contracts if a in valuations else [])
            for a, s in states.items()}
    risk["*"] = {"nav": nav, "status": "ok" if ratios_defined else "indeterminate", "usd_krw": market.fx.get("USD")}
    return Snapshot(minute, totals, exposures, inputs, states, min(knowledge_used, knowledge), identity, risk)


def write_snapshot(conn: sqlite3.Connection, snap: Snapshot, kind: str, boundary: datetime,
                   now: datetime) -> tuple[int, int] | None:
    knowledge = boundary if kind == "timely" else snap.knowledge_used
    return repo.write_portfolio_revision(conn, snap.minute, kind, boundary, knowledge, now, snap.totals, snap.inputs,
                                         snap.exposures, CALCULATION_VERSION, snap.identity)


def describe(snap: Snapshot) -> str:
    return f"{iso(snap.minute)} {snap.totals['completeness']} {snap.totals['nav_quality']}"
