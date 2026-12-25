from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient

from portfolio_monitor import auth
from portfolio_monitor.api import create_app
from portfolio_monitor.auth import COOKIE_NAME, Sessions, hash_password, verify_password
from portfolio_monitor.config import AccountConfig
from portfolio_monitor.market.book import QuoteBook
from portfolio_monitor.models import AccountFetch, CashQuality, FetchStatus, InstrumentKey, NavQuality, Position
from portfolio_monitor.snapshot import compute_snapshot, write_snapshot
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate

M = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
A1 = AccountConfig(id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", provider="kiwoom", type="general", label="K", secret="k")
A2 = AccountConfig(id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", provider="toss", type="brokerage", label="T", secret="t")
KEY = "s" * 48
PASSWORD = "correct horse battery"
HASH = hash_password(PASSWORD)


def fetch(account_id, cash, at, positions=()):
    return AccountFetch(account_id=account_id, status=FetchStatus.OK, requested_at=at, received_at=at,
                        cash={"KRW": D(cash)}, cash_quality=CashQuality.EXACT, nav_quality=NavQuality.EXACT,
                        positions=list(positions))


def populate(conn):
    for a in (A1, A2):
        repo.register_account(conn, a, M)
    for i in range(3):
        minute = M + timedelta(minutes=i)
        at = minute + timedelta(seconds=10)
        repo.record_fetch(conn, fetch(A1.id, 1000 + i, at, [Position("KR:005930", InstrumentKey("stock", "XKRX", "005930"),
                                                                     D(1), "KRW", D(500), D(500))]), minute, 0, at)
        if i != 1:
            repo.record_fetch(conn, fetch(A2.id, 3000, at), minute, 0, at)
        boundary = minute + timedelta(seconds=50)
        snap = compute_snapshot(conn, [A1, A2], QuoteBook(), minute, boundary, boundary, lambda k: None,
                                timedelta(seconds=60), timedelta(seconds=60))
        write_snapshot(conn, snap, "timely", boundary, boundary)


@pytest.fixture
def client(tmp_path):
    db = tmp_path / "m.db"
    conn = connect(db)
    migrate(conn)
    populate(conn)
    conn.close()
    app = create_app(db, HASH, KEY)
    return TestClient(app, base_url="https://testserver", client=("127.0.0.1", 50000))


def login(client):
    r = client.post("/v1/login", json={"password": PASSWORD})
    assert r.status_code == 200
    return r


def test_password_hashing():
    assert verify_password(PASSWORD, HASH) and not verify_password("wrong", HASH)
    assert not verify_password(PASSWORD, "plain$1$2$3$4$5") and not verify_password(PASSWORD, "garbage")
    assert hash_password(PASSWORD) != HASH


def test_sessions_sign_and_expire():
    clock = {"t": 1_000_000.0}
    s = Sessions(KEY, clock=lambda: clock["t"])
    token = s.issue()
    assert s.valid(token)
    assert not s.valid(token[:-2] + "xx") and not s.valid(None) and not s.valid("a.b.c")
    assert not Sessions("o" * 48, clock=lambda: clock["t"]).valid(token)
    clock["t"] += auth.SESSION_SECONDS + 1
    assert not s.valid(token)
    with pytest.raises(ValueError):
        Sessions("short")


def test_endpoints_require_login(client):
    for path in ("/v1/portfolio/latest", "/v1/accounts", "/v1/health", "/v1/exposures", "/v1/etfs",
                 "/v1/rebalance-events", f"/v1/accounts/{A1.id}/positions"):
        r = client.get(path)
        assert r.status_code == 401 and r.headers["cache-control"] == "no-store"


def test_login_cookie_flags_and_logout(client):
    r = login(client)
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=strict" in cookie and "Path=/" in cookie
    assert client.get("/v1/portfolio/latest").status_code == 200
    out = client.post("/v1/logout")
    assert out.status_code == 200 and 'pem_session=""' in out.headers["set-cookie"]
    assert client.get("/v1/portfolio/latest").status_code == 401
    assert client.post("/v1/logout").status_code == 200


def test_rate_limited_login(client):
    for _ in range(auth.MAX_FAILURES):
        assert client.post("/v1/login", json={"password": "nope"}).status_code == 401
    assert client.post("/v1/login", json={"password": PASSWORD}).status_code == 429


def test_latest_contract(client):
    login(client)
    body = client.get("/v1/portfolio/latest").json()
    assert body["as_of"] == "2026-12-01T00:02:00.000000Z" and body["revision"] == 0
    assert body["completeness"] == "complete" and body["missing_accounts"] == []
    assert body["totals"]["nav_krw"] == "4502" and body["totals"]["gross"] == "500"
    assert set(body) >= {"retrieved_at", "quality", "stale_sources", "accounts", "coverage", "totals_pct"}


def test_partial_nav_is_labelled(client):
    login(client)
    body = client.get("/v1/exposures", params={"at": "2026-12-01T00:01:30Z"}).json()
    assert body["as_of"] == "2026-12-01T00:01:00.000000Z"
    assert body["completeness"] == "partial" and body["missing_accounts"] == [A2.id]
    assert body["ratios_defined"] is False and body["totals"]["gross_pct"] is None
    missing = client.get("/v1/exposures", params={"account": A2.id, "at": "2026-12-01T00:01:30Z"}).json()
    assert missing["status"] == "missing" and missing["totals"] is None


def test_history_buckets_and_validation(client):
    login(client)
    r = client.get("/v1/portfolio/history", params={"from": "2026-12-01T00:00:00Z", "to": "2026-12-01T00:03:00Z"})
    points = r.json()["points"]
    assert [p["as_of"][11:16] for p in points] == ["00:00", "00:01", "00:02"]
    assert points[1]["completeness"] == "partial"
    r = client.get("/v1/portfolio/history", params={"from": "2026-12-01T00:00:00Z", "to": "2026-12-01T00:03:00Z",
                                                     "resolution": "1h"})
    assert [p["as_of"][11:16] for p in r.json()["points"]] == ["00:02"]
    for params in ({"from": "x", "to": "2026-12-01T00:03:00Z"},
                   {"from": "2026-12-01T00:03:00Z", "to": "2026-12-01T00:00:00Z"},
                   {"from": "2026-01-01T00:00:00Z", "to": "2026-12-01T00:00:00Z"},
                   {"from": "2026-12-01T00:00:00Z", "to": "2026-12-01T00:03:00Z", "resolution": "2m"}):
        assert client.get("/v1/portfolio/history", params=params).status_code in (400, 422)


def test_exposure_history_and_level_validation(client):
    login(client)
    r = client.get("/v1/exposures/history", params={"entity": "Unknown data", "level": "sector",
                                                     "from": "2026-12-01T00:00:00Z", "to": "2026-12-01T00:03:00Z",
                                                     "resolution": "1m"})
    points = r.json()["points"]
    assert len(points) == 3 and points[0]["bucket"]["long"] == "500"
    assert client.get("/v1/exposures", params={"level": "planet"}).status_code == 422
    assert client.get("/v1/exposures", params={"account": "drop table"}).status_code == 422


def test_accounts_positions_and_health(client):
    login(client)
    accounts = client.get("/v1/accounts").json()["accounts"]
    assert {a["account_id"] for a in accounts} == {A1.id, A2.id}
    assert all(a["last_success"] for a in accounts)
    pos = client.get(f"/v1/accounts/{A1.id}/positions").json()
    assert pos["positions"][0]["symbol"] == "005930" and pos["cash"] == {"KRW": "1002"}
    assert client.get("/v1/accounts/not-a-uuid/positions").status_code == 400
    health = client.get("/v1/health").json()
    assert health["last_snapshot"] == "2026-12-01T00:02:00.000000Z" and health["error_streaks"][A2.id] == 0
    assert client.get("/v1/etfs").json()["etfs"] == []
    assert client.get("/v1/etfs/1/holdings").status_code == 404
    assert client.get("/v1/rebalance-events").json()["events"] == []


def test_no_write_endpoints(client):
    login(client)
    for method in ("put", "patch", "delete"):
        assert getattr(client, method)("/v1/portfolio/latest").status_code == 405
    assert client.post("/v1/accounts").status_code == 405


def test_forwarded_clients_get_separate_buckets_and_global_limit(client):
    for i in range(auth.MAX_FAILURES):
        client.post("/v1/login", json={"password": "x"}, headers={"x-forwarded-for": "100.64.0.1"})
    assert client.post("/v1/login", json={"password": PASSWORD},
                       headers={"x-forwarded-for": "100.64.0.1"}).status_code == 429
    assert client.post("/v1/login", json={"password": PASSWORD},
                       headers={"x-forwarded-for": "100.64.0.2"}).status_code == 200


@pytest.fixture
def tailnet_app(client, tmp_path):
    return create_app(tmp_path / "m.db", "", KEY, tailscale_login=True)


NAS = "https://nas.example.ts.net:8443"


def test_tailscale_login_covers_every_data_endpoint(tailnet_app):
    paths = [r.path.format(account_id=A1.id, etf_id=1, benchmark="SP500") for r in tailnet_app.routes
             if "GET" in getattr(r, "methods", ()) and r.path != "/v1/session"]
    assert len(paths) >= 10
    through_serve = TestClient(tailnet_app, base_url=NAS, client=("127.0.0.1", 1), headers={"x-forwarded-for": "100.101.102.103"})
    direct = TestClient(tailnet_app, base_url=NAS, client=("192.168.1.5", 1), headers={"x-forwarded-for": "100.101.102.103"})
    for path in paths:
        assert through_serve.get(path).status_code != 401 and direct.get(path).status_code == 401, path


@pytest.mark.parametrize("peer, forwarded, allowed", [
    ("127.0.0.1", ["100.64.0.1"], True), ("::1", ["fd7a:115c:a1e0::9"], True),
    ("127.0.0.1", [], False), ("127.0.0.1", [""], False), ("127.0.0.1", ["not an address"], False),
    ("127.0.0.1", ["203.0.113.7"], False), ("127.0.0.1", ["192.168.1.5"], False),
    ("127.0.0.1", ["100.128.0.1"], False), ("127.0.0.1", ["127.0.0.1"], False),
    ("127.0.0.1", ["100.64.0.1, 203.0.113.7"], False), ("127.0.0.1", ["100.64.0.1", "203.0.113.7"], False),
    ("192.168.1.5", ["100.64.0.1"], False), ("100.64.0.1", [], False), ("100.64.0.1", ["100.64.0.1"], False),
])
def test_tailscale_login_needs_the_proxy_and_a_tailnet_address(tailnet_app, peer, forwarded, allowed):
    client = TestClient(tailnet_app, base_url=NAS, client=(peer, 1), cookies={"pem_logout": "1"})
    headers = [("x-forwarded-for", f) for f in forwarded] + [("tailscale-user-login", "someone@example.com")]
    assert client.get("/v1/session", headers=headers).json() == {"authenticated": allowed, "password": False}
    assert client.get("/v1/portfolio/latest", headers=headers).status_code == (200 if allowed else 401)
    assert client.post("/v1/login", headers=headers, json={"password": "x"}).status_code == 403


@pytest.mark.parametrize("host, status", [
    ("nas.example.ts.net:8443", 200), ("NAS.Example.TS.net", 200), ("evil.example:8787", 401), ("100.64.0.9:8787", 401),
    ("nas.example.ts.net.evil.example", 401), ("evilts.net", 401), ("[fd7a:115c:a1e0::9]:8787", 401), ("", 401),
])
def test_tailscale_login_refuses_rebound_host_names(tailnet_app, host, status):
    client = TestClient(tailnet_app, client=("127.0.0.1", 1))
    headers = {"host": host, "x-forwarded-for": "100.64.0.1", "x-forwarded-host": "nas.example.ts.net"}
    assert client.get("/v1/portfolio/latest", headers=headers).status_code == status


def test_tailnet_address_alone_does_not_replace_the_password(client):
    headers = {"x-forwarded-for": "100.64.0.1"}
    assert client.get("/v1/session", headers=headers).json() == {"authenticated": False, "password": True}
    assert client.get("/v1/portfolio/latest", headers=headers).status_code == 401


def test_limiter_reserves_atomically_under_concurrency():
    import threading
    limiter = auth.LoginLimiter()
    granted = []

    def attempt():
        if limiter.reserve("c") is not None:
            granted.append(1)

    threads = [threading.Thread(target=attempt) for _ in range(50)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(granted) == auth.MAX_FAILURES


def test_body_and_input_limits(client):
    r = client.post("/v1/login", content=b'{"password": "' + b"x" * 5000 + b'"}',
                    headers={"content-type": "application/json"})
    assert r.status_code == 413 and r.headers["cache-control"] == "no-store"
    r = client.post("/v1/login", json={"password": "y" * 300})
    assert r.status_code == 422 and "yyy" not in r.text
    login(client)
    assert client.get("/v1/exposures", params={"at": "9999-12-31T23:59:59Z"}).status_code == 400
    assert client.get("/v1/etfs/99999999999999999999/holdings").status_code == 422


def test_cross_origin_login_refused(client):
    r = client.post("/v1/login", json={"password": PASSWORD}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403


def test_malformed_cookie_is_401(client):
    assert not Sessions(KEY).valid("abc.\u00e9\u00e9")
    client.cookies.set(COOKIE_NAME, "abc.%C3%A9")
    assert client.get("/v1/portfolio/latest").status_code == 401


def test_envelopes_measure_and_revision_kind(client):
    login(client)
    pos = client.get(f"/v1/accounts/{A1.id}/positions").json()
    assert pos["as_of"] == "2026-12-01T00:02:00.000000Z" and "missing_accounts" in pos
    health = client.get("/v1/health").json()
    assert health["revision"] == 0 and health["last_success"][A1.id].startswith("2026-12-01T00:02")
    exp = client.get("/v1/exposures", params={"measure": "long"}).json()
    assert exp["measure"] == "long" and exp["buckets"][0]["value"] == "500"
    hist = client.get("/v1/portfolio/history", params={"from": "2026-12-01T00:00:00Z",
                                                        "to": "2026-12-01T00:03:00Z"}).json()
    assert hist["points"][0]["revision_kind"] == "timely" and hist["as_of"] is not None


def test_proxied_same_origin_login_and_logout(client):
    headers = {"origin": "https://monitor.example.ts.net", "host": "monitor.example.ts.net",
               "sec-fetch-site": "same-origin"}
    assert client.post("/v1/login", json={"password": PASSWORD}, headers=headers).status_code == 200
    assert client.post("/v1/logout", headers=headers).status_code == 200


def test_success_releases_only_its_reservation():
    limiter = auth.LoginLimiter()
    tickets = [limiter.reserve("c") for _ in range(auth.MAX_FAILURES)]
    assert limiter.reserve("c") is None
    limiter.succeeded("c", tickets[0])
    assert limiter.reserve("c") is not None
    assert limiter.reserve("c") is None


def test_history_envelope_is_range_scoped(client):
    login(client)
    body = client.get("/v1/portfolio/history", params={"from": "2026-12-01T00:00:00Z",
                                                        "to": "2026-12-01T00:02:00Z"}).json()
    assert body["as_of"] == "2026-12-01T00:01:00.000000Z" and body["revision"] == 0
    assert body["revision_mode"] == "latest" and body["completeness"] == "partial"
    empty = client.get("/v1/portfolio/history", params={"from": "2026-11-01T00:00:00Z",
                                                         "to": "2026-11-01T01:00:00Z"}).json()
    assert empty["as_of"] is None and empty["points"] == [] and empty["quality"] == "unavailable"


def test_backup_time_reads_status_file(tmp_path):
    from portfolio_monitor import api
    status = tmp_path / "backup-status.json"
    assert api._backup_time(status) is None
    status.write_text('{"at": "2026-12-01T06:17:00.000000Z", "file": "x.enc"}')
    assert api._backup_time(status) == datetime(2026, 12, 1, 6, 17, tzinfo=timezone.utc)
    status.write_text("not json")
    assert api._backup_time(status) is None


def test_exposure_rate_and_flow_metric_eligibility(client):
    login(client)
    exp = client.get("/v1/exposures").json()
    assert "usd_krw" in exp
    hist = client.get("/v1/portfolio/history", params={"from": "2026-12-01T00:00:00Z",
                                                        "to": "2026-12-01T00:03:00Z"}).json()
    assert hist["cash_flows_complete"] is False and "cash-flow" in hist["metrics_reason"]
    assert "usd_krw" in hist["points"][0]


def test_exposure_shares_and_denominators(client):
    login(client)
    for level in ("sector", "sub_industry", "entity"):
        data = client.get("/v1/exposures", params={"level": level}).json()
        d = data["denominators"]
        assert D(d["bucket_gross_sum"]) == D(d["gross"]) == D(data["totals"]["gross"])
        assert abs(D(d["share_sum_pct"]) - 100) < D("1e-20")
        assert d["nav_ratios_defined"] is True and D(d["nav"]) > 0
        for b in data["buckets"]:
            assert D(b["share_of_gross_pct"]) == D(b["gross"]) / D(d["gross"]) * 100


def test_share_denominators_require_positive_nav():
    from portfolio_monitor.api import _shares
    buckets = {"a": {"gross": "60"}, "b": {"gross": "40"}}
    shares, d = _shares({"nav": "-1", "ratios_defined": True, "totals": {"gross": "100"}}, buckets)
    assert d["nav_ratios_defined"] is False and shares == {"a": D(60), "b": D(40)} and d["share_sum_pct"] == 100
    shares, d = _shares({"nav": "50", "ratios_defined": True, "totals": {"gross": "0"}}, {})
    assert d["nav_ratios_defined"] is True and d["share_sum_pct"] is None and d["gross"] == 0
    shares, d = _shares({}, {})
    assert d["nav"] is None and d["gross"] is None and d["nav_ratios_defined"] is False


def test_ohlc_skips_partial_minutes_and_validates(client):
    login(client)
    r = client.get("/v1/portfolio/ohlc", params={"from": "2026-12-01T00:00:00Z", "to": "2026-12-01T00:03:00Z",
                                                  "interval": "1m"})
    bars = r.json()["bars"]
    assert [b["start"][11:16] for b in bars] == ["00:00", "00:02"]
    r = client.get("/v1/portfolio/ohlc", params={"from": "2026-12-01T00:01:00Z", "to": "2026-12-01T00:02:00Z",
                                                  "interval": "1h"})
    body = r.json()
    assert body["from"].startswith("2026-12-01T00:01") and body["to"].startswith("2026-12-01T00:02")
    assert body["bars"] == [] and body["excluded_minutes"] == 1
    r = client.get("/v1/portfolio/ohlc", params={"from": "2026-12-01T00:00:00Z", "to": "2026-12-01T00:03:00Z",
                                                  "interval": "1h"})
    body = r.json()
    bar = body["bars"][0]
    assert body["from"].startswith("2026-12-01T00:00") and body["to"].startswith("2026-12-01T00:03")
    assert bar["start"].startswith("2026-12-01T00:00") and bar["end"].startswith("2026-12-01T01:00")
    assert bar["samples"] == 2 and bar["low"] == bar["open"] and D(bar["close"]) - D(bar["open"]) == 2
    assert body["excluded_minutes"] == 1 and body["earliest"].startswith("2026-12-01T00:00")
    late = client.get("/v1/portfolio/ohlc", params={"from": "2026-12-01T00:02:00Z", "to": "2026-12-01T00:03:00Z",
                                                     "interval": "1y"}).json()
    assert [b["samples"] for b in late["bars"]] == [1] and late["bars"][0]["open"] == late["bars"][0]["close"]
    day = client.get("/v1/portfolio/ohlc", params={"from": "2026-12-01T00:00:00Z", "to": "2026-12-02T00:00:00Z",
                                                    "interval": "1m"})
    assert day.status_code == 200 and len(day.json()["bars"]) == 2 and day.json()["excluded_minutes"] == 1
    for params in ({"from": "2026-12-01T00:00:00Z", "to": "2026-12-07T22:41:00Z", "interval": "1m"},
                   {"from": "2016-01-01T00:00:00Z", "to": "2026-12-01T00:00:00Z", "interval": "1y"},
                   {"from": "2025-01-01T00:00:00Z", "to": "2026-12-01T00:00:00Z", "interval": "1h"},
                   {"from": "2026-12-01T00:00:00Z", "to": "2026-12-01T00:03:00Z", "interval": "2h"}):
        assert client.get("/v1/portfolio/ohlc", params=params).status_code in (400, 422)
    assert client.get("/v1/portfolio/ohlc", params={"from": "2017-01-01T00:00:00Z", "to": "2026-12-01T00:00:00Z",
                                                     "interval": "1y"}).status_code == 200


def test_ohlc_reads_one_snapshot(client, monkeypatch, tmp_path):
    import portfolio_monitor.api as api_module

    original = api_module._common

    def read_then_write(conn):
        result = original(conn)
        writer = connect(tmp_path / "m.db")
        writer.execute("""INSERT INTO portfolio_snapshots (minute, revision, kind, valuation_at, knowledge_at, computed_at,
            inputs_sha256, nav_quality, completeness, missing_accounts, stale_sources, calculation_version)
            VALUES ('2026-12-01T00:04:00.000000Z', 0, 'timely', 'x', 'x', 'x', 'x', 'partial', 'partial', '[]', '[]',
            'test')""")
        writer.close()
        return result

    login(client)
    monkeypatch.setattr(api_module, "_common", read_then_write)
    body = client.get("/v1/portfolio/ohlc", params={"from": "2026-12-01T00:00:00Z", "to": "2026-12-01T01:00:00Z",
                                                     "interval": "1h"}).json()
    assert body["excluded_minutes"] == 1
    monkeypatch.setattr(api_module, "_common", original)
    after = client.get("/v1/portfolio/ohlc", params={"from": "2026-12-01T00:00:00Z", "to": "2026-12-01T01:00:00Z",
                                                      "interval": "1h"}).json()
    assert after["excluded_minutes"] == 2


def test_category_level_cash_total_and_history(client):
    login(client)
    body = client.get("/v1/exposures", params={"level": "category"}).json()
    assert body["buckets"]
    assert sum(D(b["gross"]) for b in body["buckets"]) == D(body["denominators"]["gross"])
    latest = client.get("/v1/portfolio/latest").json()
    totals = latest["totals"]
    assert D(latest["cash_total"]) == D(totals["cash"]) + D(totals["stablecoins"]) + D(latest["cash_equivalents"] or 0)
    key = body["buckets"][0]["key"]
    r = client.get("/v1/exposures/history", params={"entity": key, "level": "category",
                                                     "from": "2026-12-01T00:00:00Z", "to": "2026-12-01T00:03:00Z",
                                                     "resolution": "1m"})
    assert r.status_code == 200
    assert any(p["bucket"] is not None for p in r.json()["points"])
    assert client.get("/v1/exposures", params={"level": "sub_industryx"}).status_code in (400, 422)


def test_index_groups_sum_to_the_exact_index_view(client):
    login(client)
    exact, grouped = (client.get("/v1/exposures", params={"level": level}).json() for level in ("index", "index_group"))
    for f in ("long", "short", "net", "gross"):
        assert sum(D(b[f]) for b in grouped["buckets"]) == sum(D(b[f]) for b in exact["buckets"]) == D(exact["totals"][f])
    assert grouped["denominators"] == exact["denominators"] and grouped["totals"] == exact["totals"]
    points = client.get("/v1/exposures/history", params={
        "entity": grouped["buckets"][0]["key"], "level": "index_group", "from": "2026-12-01T00:00:00Z",
        "to": "2026-12-01T00:03:00Z", "resolution": "1m"}).json()["points"]
    assert any(p["bucket"] is not None for p in points)


def test_session_probe_reports_only_login_state(client):
    assert client.get("/v1/session").json()["authenticated"] is False
    login(client)
    assert client.get("/v1/session").json()["authenticated"] is True
    assert client.post("/v1/logout").status_code == 200
    assert client.get("/v1/session").json()["authenticated"] is False
    client.cookies.set(COOKIE_NAME, "forged.token")
    assert client.get("/v1/session").json()["authenticated"] is False


def test_cash_total_treats_missing_cash_equivalents_in_legacy_snapshots_as_zero(client, tmp_path):
    conn = connect(tmp_path / "m.db")
    payload = {"nav": D(120), "ratios_defined": True, "status": "fresh", "accounts": {},
               "totals": {"gross": D(0), "net": D(0), "gross_pct": D(0), "net_pct": D(0)},
               "coverage": {"ratio": None, "unvalued_positions": 0, "unknown_abs": D(0)},
               "dimensions": {"asset_class": {}}}
    totals = {"nav_krw": D(120), "cash": D(100), "stablecoins": D(20), "nav_quality": "exact", "completeness": "complete"}
    at = M + timedelta(minutes=10)
    repo.write_portfolio_revision(conn, at, "timely", at, at, at, totals, [("t", "1")], {"*": payload}, "calc-2026.1")
    conn.close()
    login(client)
    body = client.get("/v1/portfolio/latest").json()
    assert D(body["cash_total"]) == 120 and body["cash_equivalents"] is None


def test_ohlc_returns_recorded_collection_gaps(client, tmp_path):
    conn = connect(tmp_path / "m.db")
    conn.execute("INSERT INTO collection_gaps VALUES ('2026-12-01T00:01:00.000000Z', '2026-12-01T00:01:00.000000Z', "
                 "'test', '2026-12-01T00:02:00.000000Z')")
    conn.close()
    login(client)
    body = client.get("/v1/portfolio/ohlc", params={"from": "2026-12-01T00:00:00Z", "to": "2026-12-01T01:00:00Z",
                                                     "interval": "5m"}).json()
    assert [g["from_minute"][11:16] for g in body["gaps"]] == ["00:01"]
    later = client.get("/v1/portfolio/ohlc", params={"from": "2026-12-01T00:30:00Z", "to": "2026-12-01T01:00:00Z",
                                                      "interval": "5m"}).json()
    assert later["gaps"] == []


def test_ohlc_returns_every_overlapping_gap(client, tmp_path):
    conn = connect(tmp_path / "m.db")
    start = datetime(2026, 11, 30, tzinfo=timezone.utc)
    conn.executemany("INSERT INTO collection_gaps VALUES (?, ?, 'test', ?)",
                     [((start + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%S.000000Z"),) * 3 for i in range(1001)])
    conn.close()
    login(client)
    body = client.get("/v1/portfolio/ohlc", params={"from": "2026-11-30T00:00:00Z", "to": "2026-12-01T00:00:00Z",
                                                     "interval": "1h"}).json()
    assert len(body["gaps"]) == 1001


def test_logout_marker_ends_the_session_without_the_server_at_logout_time(client):
    login(client)
    client.cookies.set("pem_logout", "1", domain="testserver.local")
    assert client.get("/v1/session").json()["authenticated"] is False
    assert client.get("/v1/portfolio/latest").status_code == 401
    r = login(client)
    assert "pem_logout" in r.headers.get("set-cookie", "") and "pem_logout" not in client.cookies
    assert client.get("/v1/portfolio/latest").status_code == 200
    client.cookies.clear()
    assert client.post("/v1/logout").status_code == 200


def test_snapshots_record_the_currency_configuration(client, tmp_path):
    from portfolio_monitor.models import currency_config_digest
    conn = connect(tmp_path / "m.db")
    kinds = dict(repo.unpack(conn.execute("SELECT inputs FROM portfolio_snapshots").fetchone()[0]))
    conn.close()
    assert kinds.get("currencies") == currency_config_digest()
