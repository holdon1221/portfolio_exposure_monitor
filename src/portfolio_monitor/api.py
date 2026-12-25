from __future__ import annotations

import argparse
import ipaddress
import json
import os
import math
import shutil
import sqlite3
import sys
import threading
import uuid
import zlib
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Path as PathParam, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from portfolio_monitor.auth import COOKIE_NAME, SESSION_SECONDS, LoginLimiter, Sessions, verify_password
from portfolio_monitor.exposure.aggregate import CATEGORY, DIMENSIONS, INDEX_GROUP, buckets_at
from portfolio_monitor.etf.rebalance import status_of
from portfolio_monitor.etf.versions import version_at
from portfolio_monitor.risk.clock import HORIZONS
from portfolio_monitor.risk.estimate import load_benchmarks
from portfolio_monitor.risk.exposure import Estimates, contributions, entries as risk_entries, excluded, load_days, \
    modeled_volatility, summarize
from portfolio_monitor.risk.portfolio import market_volatility, portfolio_view
from portfolio_monitor.models import InstrumentKey, dumps, iso, minute_floor, parse_iso, utc_now
from portfolio_monitor.ohlc import INTERVALS, bucket_start, build_bars, minutes_in
from portfolio_monitor.storage.db import connect

RESOLUTIONS = {"1m": 1, "5m": 5, "15m": 15, "1h": 60, "1d": 1440}
MAX_POINTS = 5000
MAX_EXPOSURE_POINTS = 1000
MAX_PAYLOAD_BYTES = 8 * 1024 * 1024
MAX_REQUEST_DECOMPRESSED = 256 * 1024 * 1024
MAX_BODY = 4096
LOOPBACK = frozenset({"127.0.0.1", "::1"})
TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
EARLIEST = datetime(2000, 1, 1).astimezone()
LATEST = datetime(2100, 1, 1).astimezone()
MAX_RANGE = timedelta(days=366)
MAX_CALENDAR_RANGE = timedelta(days=3660)
MAX_BARS = 10000
MARKET = "SP500"
LOGOUT_MARKER = "pem_logout"
ACCOUNT_KEY = r"^(\*|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"
TOTAL_FIELDS = ("nav_krw", "usd_krw", "cash", "stablecoins", "long", "short", "net", "gross")
LEVEL = "^(" + "|".join(DIMENSIONS + (CATEGORY, INDEX_GROUP)) + ")$"
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self'; worker-src 'self'; manifest-src 'self'; object-src 'none'; base-uri 'none'; "
       "frame-ancestors 'none'; form-action 'self'")


class Login(BaseModel):
    password: str = Field(min_length=1, max_length=256)


def unpack_limited(blob: bytes, budget: list[int]) -> dict:
    inflater = zlib.decompressobj()
    data = inflater.decompress(blob, MAX_PAYLOAD_BYTES + 1)
    if len(data) > MAX_PAYLOAD_BYTES or inflater.unconsumed_tail:
        raise HTTPException(413, "stored payload exceeds the size limit")
    budget[0] -= len(data)
    if budget[0] < 0:
        raise HTTPException(413, "request exceeds the decompression budget")
    return json.loads(data.decode("utf-8"))


def client_address(request: Request, proxies: frozenset[str]) -> str:
    host = request.client.host if request.client else "unknown"
    forwarded = ",".join(request.headers.getlist("x-forwarded-for"))
    if host in proxies and forwarded:
        return forwarded.split(",")[-1].strip()[:64] or host
    return host


def from_tailnet(request: Request, proxies: frozenset[str]) -> bool:
    name = request.headers.get("host", "").partition(":")[0].lower()
    if request.client is None or request.client.host not in proxies or not name.endswith(".ts.net"):
        return False
    try:
        address = ipaddress.ip_address(client_address(request, proxies))
    except ValueError:
        return False
    return any(address in network for network in TAILNET)


def jsonable(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return iso(value)
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return value


def _time(value: str | None, name: str) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = parse_iso(value)
    except (ValueError, OverflowError):
        raise HTTPException(400, f"{name} must be an ISO-8601 timestamp with offset") from None
    if not EARLIEST <= parsed < LATEST:
        raise HTTPException(400, f"{name} must be between 2000 and 2100")
    return parsed


def _snapshot_row(conn: sqlite3.Connection, revision: str, at: datetime | None) -> sqlite3.Row:
    minute_filter = "minute <= ?" if at else "1 = 1"
    params = [iso(minute_floor(at))] if at else []
    order = "revision ASC" if revision == "timely" else "revision DESC"
    row = conn.execute(f"""SELECT * FROM portfolio_snapshots WHERE {minute_filter}
                           ORDER BY minute DESC, {order} LIMIT 1""", params).fetchone()
    if row is None:
        raise HTTPException(404, "no snapshot available")
    return row


def _envelope(row: sqlite3.Row) -> dict:
    return {"as_of": row["minute"], "retrieved_at": row["computed_at"], "revision": row["revision"],
            "revision_kind": row["kind"], "quality": row["nav_quality"], "completeness": row["completeness"],
            "missing_accounts": json.loads(row["missing_accounts"]),
            "stale_sources": json.loads(row["stale_sources"]), "calculation_version": row["calculation_version"]}


def _payload(conn: sqlite3.Connection, snapshot_id: int, account: str, budget: list[int] | None = None) -> dict:
    row = conn.execute("SELECT payload FROM exposure_snapshots WHERE snapshot_id = ? AND account_key = ?",
                       (snapshot_id, account)).fetchone()
    if row is None:
        raise HTTPException(404, "no exposure data for this account at this time")
    return unpack_limited(row["payload"], budget if budget is not None else [MAX_REQUEST_DECOMPRESSED])


def _shares(payload: dict, buckets: dict) -> tuple[dict, dict]:
    totals = payload.get("totals") or {}
    total = Decimal(str(totals["gross"])) if totals.get("gross") is not None else None
    grosses = {k: Decimal(str(v["gross"])) for k, v in buckets.items()}
    shares = {k: g / total * 100 if total else None for k, g in grosses.items()}
    nav = Decimal(str(payload["nav"])) if payload.get("nav") is not None else None
    defined = bool(payload.get("ratios_defined")) and nav is not None and nav > 0
    return shares, {"nav": nav, "nav_ratios_defined": defined, "gross": total,
                    "bucket_gross_sum": sum(grosses.values(), Decimal(0)),
                    "share_sum_pct": sum(shares.values(), Decimal(0)) if total else None}


def _position_row(r: sqlite3.Row) -> dict:
    row = dict(r)
    extra = json.loads(row.pop("extra") or "{}")
    if extra.get("quantity_reported") is False:
        row["quantity"] = None
    return row


def _common(conn: sqlite3.Connection) -> dict:
    return _envelope_or_empty(
        conn.execute("SELECT * FROM portfolio_snapshots ORDER BY minute DESC, revision DESC LIMIT 1").fetchone())


def _envelope_or_empty(row: sqlite3.Row | None) -> dict:
    if row is None:
        return {"as_of": None, "retrieved_at": None, "revision": None, "revision_kind": None,
                "quality": "unavailable", "completeness": "partial", "missing_accounts": [], "stale_sources": []}
    return _envelope(row)


def _range(start: str, end: str, resolution: str, cap: int = MAX_POINTS) -> tuple[datetime, datetime, int]:
    a, b = _time(start, "from"), _time(end, "to")
    if b <= a or b - a > MAX_RANGE:
        raise HTTPException(400, "range must be positive and at most 366 days")
    step = RESOLUTIONS[resolution]
    if math.ceil((b - a).total_seconds() / 60 / step) + 1 > cap:
        raise HTTPException(400, f"too many points; use a coarser resolution (max {cap})")
    return a, b, step


def _bucketed(conn: sqlite3.Connection, a: datetime, b: datetime, step: int, revision: str) -> list[sqlite3.Row]:
    pick = "MIN(revision)" if revision == "timely" else "MAX(revision)"
    return conn.execute(f"""
        WITH latest AS (
            SELECT MAX(minute) AS minute FROM portfolio_snapshots WHERE minute >= ? AND minute < ?
            GROUP BY CAST(strftime('%s', substr(minute, 1, 19)) AS INTEGER) / 60 / ?
        ), rev AS (
            SELECT p.minute, {pick} AS revision FROM portfolio_snapshots p JOIN latest USING (minute)
            GROUP BY p.minute
        )
        SELECT p.* FROM portfolio_snapshots p JOIN rev USING (minute, revision) ORDER BY p.minute""",
                        (iso(a), iso(b), step)).fetchall()


def _backup_time(path: Path) -> datetime | None:
    try:
        with path.open("rb") as fh:
            return parse_iso(json.loads(fh.read(4096))["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def create_app(db_path: Path, password_hash: str, session_key: str, static_dir: Path | None = None,
               sessions: Sessions | None = None, proxies: frozenset[str] = LOOPBACK,
               tailscale_login: bool = False) -> FastAPI:
    app = FastAPI(title="Portfolio Exposure Monitor", docs_url=None, redoc_url=None, openapi_url=None)
    sessions = sessions or Sessions(session_key)
    limiter = LoginLimiter()
    registry, benchmarks = load_benchmarks()
    market = next(b for b in benchmarks if b.id == MARKET)
    build = os.environ.get("PEM_BUILD") or None

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse({"detail": "invalid request", "fields": [".".join(map(str, e["loc"])) for e in exc.errors()]},
                            status_code=422)

    @app.exception_handler(Exception)
    async def crashed(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": "internal error"}, status_code=500, headers={"Cache-Control": "no-store"})

    @app.middleware("http")
    async def no_store(request: Request, call_next):
        if request.method == "POST":
            length = request.headers.get("content-length")
            if length is None or not length.isdigit() or int(length) > MAX_BODY:
                return JSONResponse({"detail": "request body missing or too large"}, status_code=413,
                                    headers={"Cache-Control": "no-store"})
        response = await call_next(request)
        if request.url.path.startswith("/v1/"):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Pragma"] = "no-cache"
        else:
            response.headers["Cache-Control"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    chart_turn = threading.Lock()

    def db():
        conn = connect(db_path, readonly=True)
        try:
            yield conn
        finally:
            conn.close()

    def signed_in(request: Request) -> bool:
        if tailscale_login:
            return from_tailnet(request, proxies)
        return LOGOUT_MARKER not in request.cookies and sessions.valid(request.cookies.get(COOKIE_NAME))

    def user(request: Request) -> None:
        if not signed_in(request):
            raise HTTPException(401, "login required")

    def same_origin(request: Request) -> None:
        origin = request.headers.get("origin")
        site = request.headers.get("sec-fetch-site")
        host = request.headers.get("host", "")
        if (origin is not None and origin not in (f"https://{host}", f"http://{host}")) or \
                (site is not None and site not in ("same-origin", "none")):
            raise HTTPException(403, "cross-origin request refused")

    @app.post("/v1/login", dependencies=[Depends(same_origin)])
    def login(body: Login, request: Request) -> JSONResponse:
        if tailscale_login:
            raise HTTPException(403, "password login is off")
        client = client_address(request, proxies)
        ticket = limiter.reserve(client)
        if ticket is None:
            raise HTTPException(429, "too many failed logins; try again later")
        if not verify_password(body.password, password_hash):
            raise HTTPException(401, "invalid password")
        limiter.succeeded(client, ticket)
        response = JSONResponse({"ok": True})
        response.set_cookie(COOKIE_NAME, sessions.issue(), max_age=SESSION_SECONDS, httponly=True, secure=True,
                            samesite="strict", path="/")
        response.delete_cookie(LOGOUT_MARKER, path="/", secure=True, samesite="strict")
        return response

    @app.get("/v1/session")
    def session(request: Request) -> dict:
        return {"authenticated": signed_in(request), "password": not tailscale_login}

    @app.post("/v1/logout", dependencies=[Depends(same_origin)])
    def logout() -> JSONResponse:
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE_NAME, path="/", secure=True, httponly=True, samesite="strict")
        return response

    @app.get("/v1/portfolio/latest", dependencies=[Depends(user)])
    def latest(revision: Literal["latest", "timely"] = "latest", conn=Depends(db)) -> dict:
        row = _snapshot_row(conn, revision, None)
        payload = _payload(conn, row["snapshot_id"], "*")
        parts = [row["cash"], row["stablecoins"], payload["totals"].get("cash_equivalents", 0)]
        cash_total = None if any(v is None for v in parts) else sum((Decimal(str(v)) for v in parts), Decimal(0))
        return jsonable({**_envelope(row), "totals": {f: row[f] for f in TOTAL_FIELDS}, "cash_total": cash_total,
                         "totals_pct": {"gross": payload["totals"]["gross_pct"], "net": payload["totals"]["net_pct"]},
                         "currencies": payload.get("currencies", {}), "fx_legs": payload.get("fx_legs", []),
                         "currency_complete": payload.get("currency_complete"),
                         "effective_leverage": payload.get("effective_leverage"),
                         "effective_leverage_complete": payload.get("effective_leverage_complete"),
                         "futures_gross": payload.get("futures_gross"),
                         "futures_complete": payload.get("futures_complete"),
                         "exposure_complete": payload.get("exposure_complete"),
                         "derivatives": payload.get("derivatives", []),
                         "cash_equivalents": payload["totals"].get("cash_equivalents"),
                         "etf_internal": {"cash": payload["totals"].get("etf_cash"),
                                          "unitemized": payload["totals"].get("etf_unitemized")},
                         "ratios_defined": payload.get("ratios_defined"), "coverage": payload["coverage"],
                         "build": build, "accounts": payload.get("accounts", {}), "asset_class": payload["dimensions"]["asset_class"]})

    @app.get("/v1/portfolio/history", dependencies=[Depends(user)])
    def history(start: str = Query(alias="from"), end: str = Query(alias="to"),
                resolution: Literal["1m", "5m", "15m", "1h", "1d"] = "1m",
                revision: Literal["latest", "timely"] = "latest", conn=Depends(db)) -> dict:
        a, b, step = _range(start, end, resolution)
        rows = _bucketed(conn, a, b, step, revision)
        gaps = [dict(r) for r in conn.execute(
            """SELECT from_minute, to_minute, reason FROM collection_gaps WHERE to_minute >= ? AND from_minute < ?
               ORDER BY from_minute LIMIT 1000""", (iso(a), iso(b)))]
        envelope = _envelope(rows[-1]) if rows else {**_common(conn), "as_of": None, "retrieved_at": None,
                                                       "revision": None, "revision_kind": None,
                                                       "quality": "unavailable"}
        points = [{"as_of": r["minute"], "retrieved_at": r["computed_at"], "revision": r["revision"],
                   "revision_kind": r["kind"], "quality": r["nav_quality"], "completeness": r["completeness"],
                   "missing_accounts": json.loads(r["missing_accounts"]),
                   "stale_sources": json.loads(r["stale_sources"]), "calculation_version": r["calculation_version"],
                   **{f: r[f] for f in ("nav_krw", "usd_krw", "gross", "net", "long", "short")}} for r in rows]
        enabled = conn.execute("SELECT COUNT(*) AS n FROM accounts WHERE enabled = 1").fetchone()["n"]
        with_flows = conn.execute("""SELECT COUNT(DISTINCT account_id) AS n FROM cash_flows WHERE occurred_at >= ?
                                     AND occurred_at < ?""", (iso(a), iso(b))).fetchone()["n"]
        flows_complete = False
        reason = ("cash-flow collection is not available for every account" if with_flows < enabled
                  else "cash-flow completeness cannot be confirmed for this range")
        return {**envelope, "from": iso(a), "to": iso(b), "resolution": resolution, "revision_mode": revision,
                "points": points, "gaps": gaps, "cash_flows_complete": flows_complete, "metrics_reason": reason}

    @app.get("/v1/portfolio/ohlc", dependencies=[Depends(user)])
    def ohlc(start: str = Query(alias="from"), end: str = Query(alias="to"),
             interval: Literal["1m", "3m", "5m", "15m", "1h", "4h", "1d", "1w", "1M", "1y"] = "1h",
             conn=Depends(db)) -> Response:
        a, b = _time(start, "from"), _time(end, "to")
        step = INTERVALS[interval]
        if b <= a or b - a > MAX_CALENDAR_RANGE:
            raise HTTPException(400, "range must be positive and at most 3660 days")
        a, b = minute_floor(a), minute_floor(b)
        if b <= a:
            raise HTTPException(400, "range must cover at least one minute")
        first, last = bucket_start(a, interval), bucket_start(b - timedelta(minutes=1), interval)
        if step and (last - first) / timedelta(minutes=step) + 1 > MAX_BARS:
            raise HTTPException(400, f"too many bars; use a longer interval (max {MAX_BARS})")
        with chart_turn:
            conn.execute("BEGIN")
            try:
                common = _common(conn)
                coarse, boundary = [], []

                def inside():
                    for r in conn.execute("SELECT * FROM nav_history WHERE samples > 0 AND bucket >= ? AND bucket < ? "
                                          "ORDER BY bucket", (iso(a - timedelta(minutes=4)), iso(b))):
                        begins = parse_iso(r["bucket"])
                        ends = begins + timedelta(minutes=r["span_minutes"])
                        if begins >= a and ends <= b:
                            if step and r["span_minutes"] > step:
                                coarse.append(r["samples"])
                            yield r
                        elif ends > a:
                            boundary.append(r)

                bars, omitted = build_bars(inside(), interval, utc_now())
                minutes = conn.execute("SELECT COUNT(DISTINCT minute) FROM portfolio_snapshots WHERE minute >= ? "
                                       "AND minute < ?", (iso(a), iso(b))).fetchone()[0]
                earliest = conn.execute("SELECT MIN(bucket) FROM nav_history WHERE samples > 0").fetchone()[0]
                gaps = [dict(r) for r in conn.execute(
                    """SELECT from_minute, to_minute, reason FROM collection_gaps WHERE to_minute >= ? AND from_minute < ?
                       ORDER BY from_minute""", (iso(a), iso(b)))]
            finally:
                conn.execute("COMMIT")
            drawn = sum(bar["samples"] for bar in bars)
            compacted = sum(coarse) + sum(minutes_in(r, a, b) for r in boundary)
            return Response(dumps({**common, "from": iso(a), "to": iso(b), "interval": interval,
                             "last_bar_at": bars[-1]["last_at"] if bars else None, "bars": bars,
                             "coarser_rows_omitted": omitted + len(boundary), "compacted_minutes_omitted": compacted,
                             "earliest": earliest, "gaps": gaps,
                             "excluded_minutes": max(0, minutes - drawn)}), media_type="application/json")

    @app.get("/v1/exposures", dependencies=[Depends(user)])
    def exposures(level: str = Query("sector", pattern=LEVEL), account: str = Query("*", pattern=ACCOUNT_KEY),
                  at: str | None = None, revision: Literal["latest", "timely"] = "latest",
                  measure: Literal["long", "short", "net", "gross"] = "gross", conn=Depends(db)) -> dict:
        row = _snapshot_row(conn, revision, _time(at, "at"))
        payload = _payload(conn, row["snapshot_id"], account)
        dimensions = payload.get("dimensions", {})
        buckets = buckets_at(dimensions, level)
        ordered = sorted(buckets.items(), key=lambda kv: abs(Decimal(str(kv[1][measure]))), reverse=True)
        shares, denominators = _shares(payload, buckets)
        return jsonable({**_envelope(row), "usd_krw": row["usd_krw"], "account": account, "level": level,
                         "measure": measure, "denominators": denominators,
                         "status": payload.get("status"), "totals": payload.get("totals"),
                         "coverage": payload.get("coverage"), "ratios_defined": payload.get("ratios_defined"),
                         "effective_leverage": payload.get("effective_leverage"),
                         "effective_leverage_complete": payload.get("effective_leverage_complete"),
                         "derivatives": payload.get("derivatives", []),
                         "buckets": [{"key": k, "value": v[measure], **v, "share_of_gross_pct": shares[k]}
                                     for k, v in ordered]})

    @app.get("/v1/exposures/history", dependencies=[Depends(user)])
    def exposure_history(entity: str = Query(min_length=1, max_length=300), level: str = Query("sector", pattern=LEVEL),
                         account: str = Query("*", pattern=ACCOUNT_KEY), start: str = Query(alias="from"),
                         end: str = Query(alias="to"), resolution: Literal["1m", "5m", "15m", "1h", "1d"] = "1h",
                         revision: Literal["latest", "timely"] = "latest", conn=Depends(db)) -> dict:
        a, b, step = _range(start, end, resolution, MAX_EXPOSURE_POINTS)
        budget = [MAX_REQUEST_DECOMPRESSED]
        points = []
        for row in _bucketed(conn, a, b, step, revision):
            stored = conn.execute("SELECT payload FROM exposure_snapshots WHERE snapshot_id = ? AND account_key = ?",
                                  (row["snapshot_id"], account)).fetchone()
            dimensions = unpack_limited(stored["payload"], budget).get("dimensions", {}) if stored else {}
            bucket = buckets_at(dimensions, level).get(entity)
            points.append({"as_of": row["minute"], "revision": row["revision"], "revision_kind": row["kind"],
                           "quality": row["nav_quality"], "completeness": row["completeness"],
                           "usd_krw": row["usd_krw"], "bucket": bucket})
        return jsonable({**_common(conn), "entity": entity, "level": level, "account": account,
                         "resolution": resolution, "points": points})

    @app.get("/v1/accounts", dependencies=[Depends(user)])
    def accounts(conn=Depends(db)) -> dict:
        envelope = _common(conn)
        try:
            states = _payload(conn, _snapshot_row(conn, "latest", None)["snapshot_id"], "*").get("accounts", {})
        except HTTPException:
            states = {}
        out = []
        for acc in conn.execute("""SELECT account_id, provider, account_type, label, ref_mask, enabled FROM accounts
                                   ORDER BY label LIMIT 200"""):
            last = conn.execute("""SELECT status, error_code, requested_at FROM collection_runs WHERE account_id = ?
                                   ORDER BY requested_at DESC LIMIT 1""", (acc["account_id"],)).fetchone()
            ok = conn.execute("""SELECT observed_at FROM collection_runs WHERE account_id = ? AND status = 'ok'
                                 ORDER BY observed_at DESC LIMIT 1""", (acc["account_id"],)).fetchone()
            out.append({**dict(acc), "enabled": bool(acc["enabled"]), "state": states.get(acc["account_id"]),
                        "last_attempt": dict(last) if last else None, "last_success": ok["observed_at"] if ok else None})
        return jsonable({**envelope, "accounts": out})

    @app.get("/v1/accounts/{account_id}/positions", dependencies=[Depends(user)])
    def positions(account_id: str, limit: int = Query(1000, ge=1, le=5000), offset: int = Query(0, ge=0, le=10 ** 6),
                  conn=Depends(db)) -> dict:
        try:
            uuid.UUID(account_id)
        except ValueError:
            raise HTTPException(400, "account id must be a UUID") from None
        run = conn.execute("""SELECT run_id, observed_at FROM collection_runs WHERE account_id = ? AND status = 'ok'
                              ORDER BY observed_at DESC LIMIT 1""", (account_id,)).fetchone()
        if run is None:
            raise HTTPException(404, "no successful fetch for this account")
        snap = conn.execute("SELECT * FROM account_snapshots WHERE run_id = ?", (run["run_id"],)).fetchone()
        rows = conn.execute("""SELECT p.position_key, i.kind, i.venue, i.symbol, i.name, p.quantity, p.currency,
                                 p.price, p.market_value, p.notional, p.extra FROM position_snapshots p
                               JOIN instruments i USING (instrument_id) WHERE p.run_id = ? ORDER BY p.position_key
                               LIMIT ? OFFSET ?""", (run["run_id"], limit, offset)).fetchall()
        return {**_common(conn), "account_id": account_id, "positions_as_of": run["observed_at"],
                "nav_quality": snap["nav_quality"], "cash": json.loads(snap["cash"]),
                "cash_quality": snap["cash_quality"], "liabilities": json.loads(snap["liabilities"]),
                "positions": [_position_row(r) for r in rows], "limit": limit, "offset": offset}

    @app.get("/v1/etfs", dependencies=[Depends(user)])
    def etfs(limit: int = Query(500, ge=1, le=2000), offset: int = Query(0, ge=0, le=10 ** 6),
             conn=Depends(db)) -> dict:
        rows = conn.execute("""SELECT i.instrument_id, i.kind, i.venue, i.symbol, i.name, m.issuer, m.index_id,
                                 m.leverage, m.source_kind, m.rebalance_rule FROM etf_metadata m
                               JOIN instruments i USING (instrument_id) ORDER BY i.symbol LIMIT ? OFFSET ?""",
                            (limit, offset)).fetchall()
        return {**_common(conn), "etfs": [dict(r) for r in rows], "limit": limit, "offset": offset}

    @app.get("/v1/etfs/{etf_id}/holdings", dependencies=[Depends(user)])
    def holdings(etf_id: int = PathParam(ge=1, le=2 ** 62), limit: int = Query(500, ge=1, le=5000),
                 offset: int = Query(0, ge=0, le=10 ** 6), conn=Depends(db)) -> dict:
        etf = conn.execute("SELECT kind, venue, symbol FROM instruments WHERE instrument_id = ?", (etf_id,)).fetchone()
        snap = conn.execute("SELECT * FROM portfolio_snapshots ORDER BY minute DESC, revision DESC LIMIT 1").fetchone()
        boundary, knowledge = (parse_iso(snap["valuation_at"]), parse_iso(snap["knowledge_at"])) if snap \
            else (utc_now(), utc_now())
        key = InstrumentKey(etf["kind"], etf["venue"], etf["symbol"]) if etf else None
        version = version_at(conn, key, boundary, knowledge) if key else None
        if version is None:
            raise HTTPException(404, "no holdings version for this ETF")
        rows = conn.execute("""SELECT component_key, kind, quantity, weight, market_value, notional, raw_name, price,
                                 currency, fx_rate FROM etf_holdings WHERE version_id = ?
                               ORDER BY component_key LIMIT ? OFFSET ?""",
                            (version["version_id"], limit, offset)).fetchall()
        return {**_envelope_or_empty(snap), "version": dict(version), "holdings": [dict(r) for r in rows],
                "limit": limit, "offset": offset}

    def risk_rows(conn: sqlite3.Connection, account: str, horizon: str, since: str | None = None):
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'risk_days'").fetchone() is None:
            return [], None
        days = [(minute, accounts) for minute, accounts in load_days(conn, since) if account in accounts]
        keys = {e.key for _, accounts in days for e in risk_entries(accounts, account)}
        return days, Estimates(conn, horizon, keys)

    def risk_envelope(conn: sqlite3.Connection, days: list, account: str, horizon: str, estimates) -> dict:
        minute, accounts = days[-1] if days else (None, {})
        version, window = estimates.basis(minute) if days else (None, None)
        payload = accounts.get(account) or {}
        return {**_common(conn), "as_of": minute, "account": account, "horizon": horizon,
                "observations_required": HORIZONS[horizon], "registry": registry, "nav": payload.get("nav"),
                "version": version, "window_end": window,
                "status": payload.get("status", "unavailable"), "usd_krw": (accounts.get("*") or {}).get("usd_krw")}

    def described(benchmark) -> dict:
        return {f: getattr(benchmark, f) for f in ("id", "group", "index", "label", "proxy")} \
            | {"valid_from": benchmark.valid_from.isoformat() if benchmark.valid_from else None}

    def known_benchmark(benchmark: str):
        found = next((b for b in benchmarks if b.id == benchmark), None)
        if found is None:
            raise HTTPException(404, "unknown benchmark")
        return found

    @app.get("/v1/risk", dependencies=[Depends(user)])
    def risk(account: str = Query("*", pattern=ACCOUNT_KEY), horizon: Literal["monthly", "weekly"] = "monthly",
             conn=Depends(db)) -> dict:
        days, estimates = risk_rows(conn, account, horizon)
        body = {**risk_envelope(conn, days, account, horizon, estimates), "benchmarks": [], "excluded": {}}
        if days:
            minute, accounts = days[-1]
            rows = {b.id: contributions(accounts, account, b, estimates, minute) for b in benchmarks}
            modeled = modeled_volatility(accounts, account, estimates, minute)
            body |= {"benchmarks": [described(b) | summarize(rows[b.id], accounts, account, modeled) for b in benchmarks],
                     "excluded": excluded(rows[benchmarks[0].id])}
        return jsonable(body)

    @app.get("/v1/risk/portfolio", dependencies=[Depends(user)])
    def risk_portfolio(account: str = Query("*", pattern=ACCOUNT_KEY), horizon: Literal["monthly", "weekly"] = "monthly",
                       conn=Depends(db)) -> dict:
        days, estimates = risk_rows(conn, account, horizon)
        body = {**risk_envelope(conn, days, account, horizon, estimates), "portfolio": None, "market": None}
        if days:
            minute, accounts = days[-1]
            body["portfolio"] = portfolio_view(accounts, account, estimates, minute)
            body["market"] = described(market) | market_volatility(body["portfolio"], accounts, account, estimates, minute,
                                                                    market.id)
        return jsonable(body)

    @app.get("/v1/risk/{benchmark}", dependencies=[Depends(user)])
    def risk_detail(benchmark: str = PathParam(max_length=40), account: str = Query("*", pattern=ACCOUNT_KEY),
                    horizon: Literal["monthly", "weekly"] = "monthly", conn=Depends(db)) -> dict:
        found = known_benchmark(benchmark)
        days, estimates = risk_rows(conn, account, horizon)
        body = {**risk_envelope(conn, days, account, horizon, estimates), "benchmark": described(found), "securities": []}
        if days:
            minute, accounts = days[-1]
            rows = contributions(accounts, account, found, estimates, minute)
            labels = {r["account_id"]: r["label"] for r in conn.execute("SELECT account_id, label FROM accounts")}
            modeled = modeled_volatility(accounts, account, estimates, minute)
            body |= {"summary": summarize(rows, accounts, account, modeled), "securities": sorted(
                ({**r, "account_label": labels.get(r["account"], r["account"])} for r in rows),
                key=lambda r: (r["exposure"] is None, -abs(r["exposure"] or 0), -abs(r["value"] or 0)))}
        return jsonable(body)

    @app.get("/v1/risk/{benchmark}/history", dependencies=[Depends(user)])
    def risk_history(benchmark: str = PathParam(max_length=40), account: str = Query("*", pattern=ACCOUNT_KEY),
                     horizon: Literal["monthly", "weekly"] = "monthly", days: int = Query(90, ge=1, le=366),
                     conn=Depends(db)) -> dict:
        found = known_benchmark(benchmark)
        stored, estimates = risk_rows(conn, account, horizon, iso(utc_now() - timedelta(days=days))[:10])
        points = []
        for minute, accounts in stored:
            summary = summarize(contributions(accounts, account, found, estimates, minute), accounts, account)
            points.append({"as_of": minute, "usd_krw": accounts["*"].get("usd_krw"),
                           "version": estimates.basis(minute)[0],
                           **{f: summary[f] for f in ("exposure", "beta", "coverage_pct", "complete")}})
        return jsonable({**risk_envelope(conn, stored, account, horizon, estimates), "benchmark": described(found),
                         "points": points})

    @app.get("/v1/rebalance-events", dependencies=[Depends(user)])
    def rebalance_events(limit: int = Query(200, ge=1, le=2000), conn=Depends(db)) -> dict:
        events = conn.execute("SELECT * FROM rebalance_events ORDER BY scheduled_at_estimate DESC LIMIT ?",
                              (limit,)).fetchall()
        out = []
        for e in events:
            obs = conn.execute("""SELECT observation_id, observed_at, recorded_at, kind, announced_at, effective_at,
                                    source_url,
                                    announced_changes, evidence FROM rebalance_observations WHERE event_id = ?
                                  ORDER BY recorded_at, observation_id""", (e["event_id"],)).fetchall()
            recent = [{**dict(o), "announced_changes": json.loads(o["announced_changes"] or "null"),
                       "evidence": json.loads(o["evidence"])} for o in obs[-100:]]
            out.append({**dict(e), "status": status_of(obs, utc_now()), "observations": recent[::-1]})
        return {**_common(conn), "events": out}

    @app.get("/v1/health", dependencies=[Depends(user)])
    def health(conn=Depends(db)) -> dict:
        now = utc_now()
        beat = conn.execute("SELECT at FROM heartbeats WHERE component = 'collector'").fetchone()
        last = conn.execute("SELECT MAX(minute) AS m FROM portfolio_snapshots").fetchone()["m"]
        streaks, successes = {}, {}
        for acc in conn.execute("SELECT account_id FROM accounts WHERE enabled = 1 ORDER BY account_id LIMIT 200"):
            ok = conn.execute("""SELECT MAX(observed_at) AS t FROM collection_runs WHERE account_id = ?
                                 AND status = 'ok'""", (acc["account_id"],)).fetchone()
            successes[acc["account_id"]] = ok["t"]
            streak = 0
            for run in conn.execute("""SELECT status FROM collection_runs WHERE account_id = ?
                                       ORDER BY requested_at DESC LIMIT 100""", (acc["account_id"],)):
                if run["status"] == "ok":
                    break
                streak += 1
            streaks[acc["account_id"]] = streak
        alerts = [dict(r) for r in conn.execute(
            """SELECT alert_key, severity, message, first_at, last_at, count FROM alerts WHERE resolved_at IS NULL
               ORDER BY last_at DESC LIMIT 200""")]
        disk = shutil.disk_usage(Path(db_path).parent)
        latest_backup = _backup_time(Path(db_path).parent / "backup-status.json")
        return {**_common(conn), "build": build, "now": iso(now), "last_success": successes,
                "heartbeat_age_seconds": None if beat is None else
                int((now - parse_iso(beat["at"])).total_seconds()),
                "last_snapshot": last, "error_streaks": streaks, "open_alerts": alerts,
                "db_bytes": os.path.getsize(db_path), "disk_free_bytes": disk.free,
                "last_backup": iso(latest_backup) if latest_backup else None}

    if static_dir is not None:
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="web")
    return app


def main(argv: list[str] | None = None) -> int:
    import uvicorn

    from portfolio_monitor.config import ConfigError, load_secrets, load_settings

    parser = argparse.ArgumentParser(prog="pem-api")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--replica", action="store_true")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--container-gateway", type=ipaddress.ip_address)
    parser.add_argument("--tailscale-login", action="store_true",
                        help="accept tailnet devices that arrive through tailscale serve instead of a password")
    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.config)
        app_secrets = load_secrets(settings.secrets_file)["app"]
        web = Path(__file__).with_name("web")
        if args.replica and Path(f"{settings.db_path}-wal").exists():
            raise ConfigError(f"{settings.db_path} has a live WAL; --replica needs the published replica")
        app = create_app(settings.db_path, "" if args.tailscale_login else app_secrets["password_hash"],
                         app_secrets["session_key"],
                         web if web.is_dir() else None,
                         proxies=frozenset({str(args.container_gateway)}) if args.container_gateway else LOOPBACK,
                         tailscale_login=args.tailscale_login)
    except (ConfigError, KeyError, OSError, ValueError) as exc:
        print(f"api error: {exc}", file=sys.stderr)
        return 2
    uvicorn.run(app, host="0.0.0.0" if args.container_gateway else "127.0.0.1", port=args.port, proxy_headers=False, access_log=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
