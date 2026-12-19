from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from portfolio_monitor.auth import COOKIE_NAME, SESSION_SECONDS, LoginLimiter, Sessions, verify_password
from portfolio_monitor.exposure.aggregate import DIMENSIONS
from portfolio_monitor.models import iso, minute_floor, parse_iso, utc_now
from portfolio_monitor.storage.db import connect
from portfolio_monitor.storage.repo import unpack

RESOLUTIONS = {"1m": 1, "5m": 5, "15m": 15, "1h": 60, "1d": 1440}
MAX_POINTS = 5000
MAX_RANGE = timedelta(days=366)
ACCOUNT_KEY = r"^(\*|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"
TOTAL_FIELDS = ("nav_krw", "usd_krw", "cash", "stablecoins", "long", "short", "net", "gross")
LEVEL = "^(" + "|".join(DIMENSIONS) + ")$"


class Login(BaseModel):
    password: str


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
        return parse_iso(value)
    except ValueError:
        raise HTTPException(400, f"{name} must be an ISO-8601 timestamp with offset") from None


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
            "stale_sources": json.loads(row["stale_sources"])}


def _payload(conn: sqlite3.Connection, snapshot_id: int, account: str) -> dict:
    row = conn.execute("SELECT payload FROM exposure_snapshots WHERE snapshot_id = ? AND account_key = ?",
                       (snapshot_id, account)).fetchone()
    if row is None:
        raise HTTPException(404, "no exposure data for this account at this time")
    return unpack(row["payload"])


def _range(start: str, end: str, resolution: str) -> tuple[datetime, datetime, int]:
    a, b = _time(start, "from"), _time(end, "to")
    if b <= a or b - a > MAX_RANGE:
        raise HTTPException(400, "range must be positive and at most 366 days")
    step = RESOLUTIONS[resolution]
    if (b - a).total_seconds() / 60 / step > MAX_POINTS:
        raise HTTPException(400, f"too many points; use a coarser resolution (max {MAX_POINTS})")
    return a, b, step


def _bucketed(conn: sqlite3.Connection, a: datetime, b: datetime, step: int, revision: str) -> list[sqlite3.Row]:
    pick = "MIN(revision)" if revision == "timely" else "MAX(revision)"
    rows = conn.execute(f"""SELECT p.* FROM portfolio_snapshots p JOIN (
                              SELECT minute, {pick} AS rev FROM portfolio_snapshots WHERE minute >= ? AND minute < ?
                              GROUP BY minute) s ON p.minute = s.minute AND p.revision = s.rev
                            ORDER BY p.minute""", (iso(a), iso(b))).fetchall()
    out: dict[int, sqlite3.Row] = {}
    for row in rows:
        out[int(parse_iso(row["minute"]).timestamp() // 60 // step)] = row
    return list(out.values())


def create_app(db_path: Path, password_hash: str, session_key: str, static_dir: Path | None = None,
               sessions: Sessions | None = None) -> FastAPI:
    app = FastAPI(title="Portfolio Exposure Monitor", docs_url=None, redoc_url=None, openapi_url=None)
    sessions = sessions or Sessions(session_key)
    limiter = LoginLimiter()

    @app.middleware("http")
    async def no_store(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/v1/"):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Pragma"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def db():
        conn = connect(db_path, readonly=True)
        try:
            yield conn
        finally:
            conn.close()

    def user(request: Request) -> None:
        if not sessions.valid(request.cookies.get(COOKIE_NAME)):
            raise HTTPException(401, "login required")

    @app.post("/v1/login")
    def login(body: Login, request: Request) -> JSONResponse:
        client = request.client.host if request.client else "unknown"
        if not limiter.allowed(client):
            raise HTTPException(429, "too many failed logins; try again later")
        if not verify_password(body.password, password_hash):
            limiter.failed(client)
            raise HTTPException(401, "invalid password")
        limiter.succeeded(client)
        response = JSONResponse({"ok": True})
        response.set_cookie(COOKIE_NAME, sessions.issue(), max_age=SESSION_SECONDS, httponly=True, secure=True,
                            samesite="strict", path="/")
        return response

    @app.post("/v1/logout")
    def logout() -> JSONResponse:
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE_NAME, path="/", secure=True, httponly=True, samesite="strict")
        return response

    @app.get("/v1/portfolio/latest", dependencies=[Depends(user)])
    def latest(revision: Literal["latest", "timely"] = "latest", conn=Depends(db)) -> dict:
        row = _snapshot_row(conn, revision, None)
        payload = _payload(conn, row["snapshot_id"], "*")
        return jsonable({**_envelope(row), "totals": {f: row[f] for f in TOTAL_FIELDS},
                         "totals_pct": {"gross": payload["totals"]["gross_pct"], "net": payload["totals"]["net_pct"]},
                         "ratios_defined": payload.get("ratios_defined"), "coverage": payload["coverage"],
                         "accounts": payload.get("accounts", {}), "asset_class": payload["dimensions"]["asset_class"]})

    @app.get("/v1/portfolio/history", dependencies=[Depends(user)])
    def history(start: str = Query(alias="from"), end: str = Query(alias="to"),
                resolution: Literal["1m", "5m", "15m", "1h", "1d"] = "1m",
                revision: Literal["latest", "timely"] = "latest", conn=Depends(db)) -> dict:
        a, b, step = _range(start, end, resolution)
        rows = _bucketed(conn, a, b, step, revision)
        gaps = [dict(r) for r in conn.execute(
            "SELECT from_minute, to_minute, reason FROM collection_gaps WHERE to_minute >= ? AND from_minute < ?",
            (iso(a), iso(b)))]
        points = [{"as_of": r["minute"], "revision": r["revision"], "quality": r["nav_quality"],
                   "completeness": r["completeness"], **{f: r[f] for f in ("nav_krw", "gross", "net", "long", "short")}}
                  for r in rows]
        return {"from": iso(a), "to": iso(b), "resolution": resolution, "revision": revision, "points": points,
                "gaps": gaps}

    @app.get("/v1/exposures", dependencies=[Depends(user)])
    def exposures(level: str = Query("sector", pattern=LEVEL), account: str = Query("*", pattern=ACCOUNT_KEY),
                  at: str | None = None, revision: Literal["latest", "timely"] = "latest", conn=Depends(db)) -> dict:
        row = _snapshot_row(conn, revision, _time(at, "at"))
        payload = _payload(conn, row["snapshot_id"], account)
        return jsonable({**_envelope(row), "account": account, "level": level, "status": payload.get("status"),
                         "totals": payload.get("totals"), "coverage": payload.get("coverage"),
                         "ratios_defined": payload.get("ratios_defined"),
                         "buckets": payload.get("dimensions", {}).get(level, {})})

    @app.get("/v1/exposures/history", dependencies=[Depends(user)])
    def exposure_history(entity: str = Query(min_length=1, max_length=300), level: str = Query("sector", pattern=LEVEL),
                         account: str = Query("*", pattern=ACCOUNT_KEY), start: str = Query(alias="from"),
                         end: str = Query(alias="to"), resolution: Literal["1m", "5m", "15m", "1h", "1d"] = "1h",
                         revision: Literal["latest", "timely"] = "latest", conn=Depends(db)) -> dict:
        a, b, step = _range(start, end, resolution)
        points = []
        for row in _bucketed(conn, a, b, step, revision):
            stored = conn.execute("SELECT payload FROM exposure_snapshots WHERE snapshot_id = ? AND account_key = ?",
                                  (row["snapshot_id"], account)).fetchone()
            bucket = unpack(stored["payload"]).get("dimensions", {}).get(level, {}).get(entity) if stored else None
            points.append({"as_of": row["minute"], "revision": row["revision"], "quality": row["nav_quality"],
                           "bucket": bucket})
        return {"entity": entity, "level": level, "account": account, "resolution": resolution, "points": points}

    @app.get("/v1/accounts", dependencies=[Depends(user)])
    def accounts(conn=Depends(db)) -> dict:
        try:
            row = _snapshot_row(conn, "latest", None)
            states = _payload(conn, row["snapshot_id"], "*").get("accounts", {})
            envelope = _envelope(row)
        except HTTPException:
            states, envelope = {}, {}
        out = []
        for acc in conn.execute("SELECT account_id, provider, account_type, label, ref_mask, enabled FROM accounts"):
            last = conn.execute("""SELECT status, error_code, requested_at FROM collection_runs WHERE account_id = ?
                                   ORDER BY requested_at DESC LIMIT 1""", (acc["account_id"],)).fetchone()
            ok = conn.execute("""SELECT observed_at FROM collection_runs WHERE account_id = ? AND status = 'ok'
                                 ORDER BY observed_at DESC LIMIT 1""", (acc["account_id"],)).fetchone()
            out.append({**dict(acc), "enabled": bool(acc["enabled"]), "state": states.get(acc["account_id"]),
                        "last_attempt": dict(last) if last else None, "last_success": ok["observed_at"] if ok else None})
        return jsonable({**envelope, "accounts": out})

    @app.get("/v1/accounts/{account_id}/positions", dependencies=[Depends(user)])
    def positions(account_id: str, conn=Depends(db)) -> dict:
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
                                 p.price, p.market_value, p.notional FROM position_snapshots p
                               JOIN instruments i USING (instrument_id) WHERE p.run_id = ? ORDER BY p.position_key""",
                            (run["run_id"],)).fetchall()
        return {"account_id": account_id, "as_of": run["observed_at"], "nav_quality": snap["nav_quality"],
                "cash": json.loads(snap["cash"]), "cash_quality": snap["cash_quality"],
                "liabilities": json.loads(snap["liabilities"]), "positions": [dict(r) for r in rows]}

    @app.get("/v1/etfs", dependencies=[Depends(user)])
    def etfs(conn=Depends(db)) -> dict:
        rows = conn.execute("""SELECT i.instrument_id, i.kind, i.venue, i.symbol, i.name, m.issuer, m.index_id,
                                 m.leverage, m.source_kind, m.rebalance_rule FROM etf_metadata m
                               JOIN instruments i USING (instrument_id) ORDER BY i.symbol""").fetchall()
        return {"etfs": [dict(r) for r in rows]}

    @app.get("/v1/etfs/{etf_id}/holdings", dependencies=[Depends(user)])
    def holdings(etf_id: int, limit: int = Query(500, ge=1, le=5000), offset: int = Query(0, ge=0),
                 conn=Depends(db)) -> dict:
        version = conn.execute("""SELECT * FROM etf_versions WHERE etf_id = ? AND completeness != 'failed'
                                  ORDER BY effective_at DESC, recorded_at DESC LIMIT 1""", (etf_id,)).fetchone()
        if version is None:
            raise HTTPException(404, "no holdings version for this ETF")
        rows = conn.execute("""SELECT component_key, kind, quantity, weight, market_value, notional, raw_name
                               FROM etf_holdings WHERE version_id = ? ORDER BY component_key LIMIT ? OFFSET ?""",
                            (version["version_id"], limit, offset)).fetchall()
        return {"version": dict(version), "holdings": [dict(r) for r in rows], "limit": limit, "offset": offset}

    @app.get("/v1/rebalance-events", dependencies=[Depends(user)])
    def rebalance_events(limit: int = Query(200, ge=1, le=2000), conn=Depends(db)) -> dict:
        events = conn.execute("SELECT * FROM rebalance_events ORDER BY scheduled_at_estimate DESC LIMIT ?",
                              (limit,)).fetchall()
        out = []
        for e in events:
            obs = conn.execute("""SELECT observed_at, recorded_at, kind, announced_at, effective_at, source_url
                                  FROM rebalance_observations WHERE event_id = ? ORDER BY recorded_at""",
                               (e["event_id"],)).fetchall()
            out.append({**dict(e), "observations": [dict(o) for o in obs]})
        return {"events": out}

    @app.get("/v1/health", dependencies=[Depends(user)])
    def health(conn=Depends(db)) -> dict:
        now = utc_now()
        beat = conn.execute("SELECT at FROM heartbeats WHERE component = 'collector'").fetchone()
        last = conn.execute("SELECT MAX(minute) AS m FROM portfolio_snapshots").fetchone()["m"]
        streaks = {}
        for acc in conn.execute("SELECT account_id FROM accounts WHERE enabled = 1"):
            streak = 0
            for run in conn.execute("""SELECT status FROM collection_runs WHERE account_id = ?
                                       ORDER BY requested_at DESC LIMIT 100""", (acc["account_id"],)):
                if run["status"] == "ok":
                    break
                streak += 1
            streaks[acc["account_id"]] = streak
        alerts = [dict(r) for r in conn.execute(
            "SELECT alert_key, severity, message, first_at, last_at, count FROM alerts WHERE resolved_at IS NULL")]
        disk = shutil.disk_usage(Path(db_path).parent)
        backups = sorted(Path(db_path).parent.glob("backups/*.enc"))
        return {"now": iso(now), "heartbeat_age_seconds": None if beat is None else
                int((now - parse_iso(beat["at"])).total_seconds()),
                "last_snapshot": last, "error_streaks": streaks, "open_alerts": alerts,
                "db_bytes": os.path.getsize(db_path), "disk_free_bytes": disk.free,
                "last_backup": iso(datetime.fromtimestamp(backups[-1].stat().st_mtime).astimezone())
                if backups else None}

    if static_dir is not None:
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="web")
    return app


def main(argv: list[str] | None = None) -> int:
    import uvicorn

    from portfolio_monitor.config import ConfigError, load_secrets, load_settings

    parser = argparse.ArgumentParser(prog="pem-api")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.config)
        app_secrets = load_secrets(settings.secrets_file)["app"]
        web = Path(__file__).with_name("web")
        app = create_app(settings.db_path, app_secrets["password_hash"], app_secrets["session_key"],
                         web if web.is_dir() else None)
    except (ConfigError, KeyError, OSError, ValueError) as exc:
        print(f"api error: {exc}", file=sys.stderr)
        return 2
    uvicorn.run(app, host="127.0.0.1", port=args.port, proxy_headers=False, access_log=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
