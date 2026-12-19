import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from portfolio_monitor.classification.taxonomy import load_taxonomy
from portfolio_monitor.etf.importer import main as etf_main
from portfolio_monitor.etf.rebalance import AnnouncementError, evaluate, expand_rules, load_rules, maintain, \
    nth_weekday, observe_changes, parse_announcement, record_announcement, rule_estimates, status_of
from portfolio_monitor.etf.versions import Holding, Parsed, load_registry, store_version, sync_registry
from portfolio_monitor.models import InstrumentKey as K, iso
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
FUND = K("stock", "US", "FUND")
EFFECTIVE = datetime(2026, 12, 21, 14, 30, tzinfo=timezone.utc)
ESTIMATE = datetime(2026, 12, 18, 21, 0, tzinfo=timezone.utc)


def session(day: int) -> list[str]:
    start = datetime(2026, 12, day, 14, 30, tzinfo=timezone.utc)
    return [iso(start), iso(start + timedelta(hours=6, minutes=30))]


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "r.db")
    migrate(c)
    registry = tmp_path / "reg.toml"
    registry.write_text('[[etf]]\nkind="stock"\nvenue="US"\nsymbol="FUND"\nissuer="i"\nsource="s"\nsource_ref="r"\n'
                        'index_id="S&P 500"\n')
    sync_registry(c, load_registry(registry), load_taxonomy(), NOW)
    repo.insert_calendar_version(c, "US", [session(d) for d in (17, 18, 21, 22, 23, 24)], NOW)
    return c


def version(conn, as_of, names, kind="issuer_full", recorded=None, weights=None):
    weights = weights or {n: D(1) / len(names) for n in names}
    rows = [Holding(n, "security", K("stock", "US", n), weight=weights[n]) for n in names]
    at = recorded or datetime.combine(as_of, datetime.min.time(), timezone.utc) + timedelta(hours=23)
    return store_version(conn, FUND, Parsed(as_of, kind, rows, effective_at=at), None, at, [], at)[0]


def announcement(**changes):
    body = {"subject": "S&P 500", "announced_at": "2026-12-05T22:00:00Z", "effective_at": iso(EFFECTIVE),
            "source_url": "https://example.invalid/notice", "additions": [], "deletions": [], "weights": []}
    body.update(changes)
    return parse_announcement(json.dumps(body).encode())


def statuses(conn, at):
    out = {}
    for e in conn.execute("SELECT * FROM rebalance_events ORDER BY event_id"):
        obs = conn.execute("SELECT * FROM rebalance_observations WHERE event_id = ? ORDER BY recorded_at, "
                           "observation_id", (e["event_id"],)).fetchall()
        out[(e["subject_id"], e["kind"], e["scheduled_at_estimate"])] = status_of(obs, at)
    return out


def test_calendar_rules():
    assert nth_weekday(2027, 3, 4, 3) == date(2027, 3, 19)
    assert nth_weekday(2026, 12, 4, -1) == date(2026, 12, 25)
    assert nth_weekday(2027, 6, 3, 2) == date(2027, 6, 10)
    sp = next(r for r in load_rules() if r.index_id == "S&P 500")
    estimates = rule_estimates(sp, NOW)
    assert estimates[:2] == [ESTIMATE, datetime(2027, 3, 19, 20, 0, tzinfo=timezone.utc)]
    assert len(estimates) == 5 and estimates[-1] == datetime(2027, 12, 17, 21, 0, tzinfo=timezone.utc)
    kospi = next(r for r in load_rules() if r.index_id == "KOSPI 200")
    assert rule_estimates(kospi, NOW)[0] == datetime(2026, 12, 10, 6, 30, tzinfo=timezone.utc)


def test_rules_expand_once(conn):
    expand_rules(conn, load_rules(), NOW)
    expand_rules(conn, load_rules(), NOW + timedelta(hours=1))
    events = conn.execute("SELECT COUNT(*) FROM rebalance_events").fetchone()[0]
    assert events == conn.execute("SELECT COUNT(*) FROM rebalance_observations").fetchone()[0] == 5 + 5 + 3
    assert statuses(conn, NOW)[("S&P 500", "scheduled", iso(ESTIMATE))] == "scheduled_estimate"


@pytest.mark.parametrize("body, message", [
    (b"\xff", "UTF-8 JSON"),
    (b"[]", "unexpected"),
    (json.dumps({"subject": "S&P 500", "announced_at": "2026-12-05", "effective_at": "x"}).encode(), "ISO"),
    (json.dumps({"subject": "S&P 500", "announced_at": "2026-12-05T00:00:00Z",
                 "effective_at": "2026-12-21T14:30:00Z"}).encode(), "no changes"),
    (json.dumps({"subject": "S&P 500", "announced_at": "2026-12-05T00:00:00Z", "effective_at": "2026-12-21T14:30:00Z",
                 "additions": [{"instrument": "AAPL"}]}).encode(), "kind:VENUE:SYMBOL"),
    (json.dumps({"subject": "S&P 500", "announced_at": "2026-12-05T00:00:00Z", "effective_at": "2026-12-21T14:30:00Z",
                 "weights": [{"instrument": "stock:US:A", "weight": 5}]}).encode(), "fraction"),
    (json.dumps({"subject": "S&P 500", "announced_at": "2026-12-05T00:00:00Z", "effective_at": "2026-12-21T14:30:00Z",
                 "source_url": "http://x", "additions": [{"name": "A"}]}).encode(), "https"),
])
def test_announcement_validation(body, message):
    with pytest.raises(AnnouncementError, match=message):
        parse_announcement(body)


def test_announcement_links_to_nearby_scheduled_event(conn):
    expand_rules(conn, load_rules(), NOW)
    record_announcement(conn, announcement(additions=[{"instrument": "stock:US:CCC"}]), NOW + timedelta(days=5))
    assert statuses(conn, NOW + timedelta(days=6))[("S&P 500", "scheduled", iso(ESTIMATE))] == "announced"
    assert statuses(conn, EFFECTIVE)[("S&P 500", "scheduled", iso(ESTIMATE))] == "effective_announced"
    far = parse_announcement(json.dumps({"subject": "S&P 500", "announced_at": "2026-12-05T22:00:00Z",
                                         "effective_at": "2027-01-29T14:30:00Z",
                                         "additions": [{"name": "Someone"}]}).encode())
    record_announcement(conn, far, NOW + timedelta(days=5))
    assert ("S&P 500", "unscheduled", "2027-01-29T14:30:00.000000Z") in statuses(conn, NOW)


def test_pending_stale_then_confirmed(conn):
    version(conn, date(2026, 12, 17), ["AAA", "BBB"])
    record_announcement(conn, announcement(additions=[{"instrument": "stock:US:CCC"}],
                                           deletions=[{"instrument": "stock:US:BBB"}],
                                           weights=[{"instrument": "stock:US:CCC", "weight": "0.1"}]), NOW)
    key = ("S&P 500", "unscheduled", iso(EFFECTIVE))
    evaluate(conn, EFFECTIVE + timedelta(hours=2))
    assert statuses(conn, EFFECTIVE + timedelta(hours=2))[key] == "effective_announced"
    day22 = datetime(2026, 12, 22, 22, 0, tzinfo=timezone.utc)
    evaluate(conn, day22)
    evaluate(conn, day22 + timedelta(minutes=5))
    assert statuses(conn, day22)[key] == "pending_data"
    assert conn.execute("SELECT COUNT(*) FROM rebalance_observations WHERE kind = 'pending_data'").fetchone()[0] == 1
    day24 = datetime(2026, 12, 24, 22, 0, tzinfo=timezone.utc)
    version(conn, date(2026, 12, 21), ["AAA", "BBB"], recorded=day24 - timedelta(hours=1))
    evaluate(conn, day24)
    assert statuses(conn, day24)[key] == "stale"
    v = version(conn, date(2026, 12, 22), ["AAA", "CCC"], recorded=day24 + timedelta(hours=1),
                weights={"AAA": D("0.9"), "CCC": D("0.1")})
    evaluate(conn, day24 + timedelta(hours=2))
    assert statuses(conn, day24 + timedelta(hours=2))[key] == "confirmed"
    evidence = json.loads(conn.execute("SELECT evidence FROM rebalance_observations WHERE kind = 'confirmed'")
                          .fetchone()[0])
    assert evidence["version_id"] == v
    assert evidence["matched"] == ["add:stock:US:CCC", "delete:stock:US:BBB", "weight:stock:US:CCC"]
    evaluate(conn, day24 + timedelta(hours=3))
    assert conn.execute("SELECT COUNT(*) FROM rebalance_observations WHERE kind = 'confirmed'").fetchone()[0] == 1


def test_partial_source_cannot_prove_deletion(conn):
    record_announcement(conn, announcement(additions=[{"instrument": "stock:US:CCC"}],
                                           deletions=[{"instrument": "stock:US:BBB"}]), NOW)
    version(conn, date(2026, 12, 21), ["CCC", "BBB"], kind="partial", weights={"CCC": D("0.1"), "BBB": D("0.1")})
    evaluate(conn, datetime(2026, 12, 22, tzinfo=timezone.utc))
    row = conn.execute("SELECT kind, evidence FROM rebalance_observations WHERE kind = 'confirmed'").fetchone()
    assert json.loads(row["evidence"])["unverified"] == ["delete:stock:US:BBB"]


def test_unresolved_names_are_effective_unverifiable(conn):
    record_announcement(conn, announcement(additions=[{"name": "New Co"}]), NOW)
    at = datetime(2026, 12, 22, tzinfo=timezone.utc)
    evaluate(conn, at)
    assert list(statuses(conn, at).values()) == ["effective_announced"]
    version(conn, date(2026, 12, 21), ["AAA"])
    evaluate(conn, at)
    assert list(statuses(conn, at).values()) == ["effective_unverifiable"]
    evidence = json.loads(conn.execute("SELECT evidence FROM rebalance_observations WHERE kind = "
                                       "'effective_unverifiable'").fetchone()[0])
    assert evidence["unresolved"] == ["New Co"]


def test_mismatch_never_confirms(conn):
    record_announcement(conn, announcement(additions=[{"instrument": "stock:US:CCC"}]), NOW)
    version(conn, date(2026, 12, 21), ["AAA"])
    evaluate(conn, datetime(2026, 12, 21, 23, 30, tzinfo=timezone.utc))
    assert conn.execute("SELECT COUNT(*) FROM rebalance_observations WHERE kind IN "
                        "('confirmed', 'effective_unverifiable')").fetchone()[0] == 0


def test_observed_changes_never_upgrade(conn):
    expand_rules(conn, load_rules(), NOW)
    version(conn, date(2026, 12, 17), ["AAA", "BBB"])
    version(conn, date(2026, 12, 18), ["AAA", "BBB"])
    version(conn, date(2026, 12, 21), ["AAA", "CCC"])
    version(conn, date(2027, 2, 2), ["AAA", "DDD"])
    at = datetime(2027, 2, 3, tzinfo=timezone.utc)
    observe_changes(conn, at)
    observe_changes(conn, at)
    rows = conn.execute("SELECT event_id, evidence FROM rebalance_observations WHERE kind = 'observed_change'"
                        " ORDER BY observation_id").fetchall()
    assert [json.loads(r["evidence"])["added"] for r in rows] == [["stock:US:CCC"], ["stock:US:DDD"]]
    assert json.loads(rows[0]["evidence"])["removed"] == ["stock:US:BBB"]
    st = statuses(conn, at)
    assert st[("S&P 500", "scheduled", iso(ESTIMATE))] == "scheduled_estimate"
    assert st[("S&P 500", "unscheduled", "2027-02-02T23:00:00.000000Z")] == "observed_change"


def test_collector_runs_maintenance_hourly(conn, tmp_path):
    from portfolio_monitor.collector import Collector
    from portfolio_monitor.config import Settings
    from portfolio_monitor.market.book import QuoteBook

    clock = {"t": NOW}
    c = Collector(Settings(data_dir=tmp_path, secrets_file=tmp_path / "s.toml", accounts=()), conn, {}, None, None,
                  QuoteBook(), clock=lambda: clock["t"])
    asyncio.run(c.refresh_market())
    assert conn.execute("SELECT COUNT(*) FROM rebalance_events").fetchone()[0] == 13
    maintain(conn, load_rules(), NOW)
    assert conn.execute("SELECT COUNT(*) FROM rebalance_observations").fetchone()[0] == 13


def test_announce_cli(conn, tmp_path, capsys):
    bad = tmp_path / "a.json"
    bad.write_text("{}")
    assert etf_main(["announce", "--config", str(tmp_path / "none.toml"), "--file", str(bad)]) == 2
    assert "announce error" in capsys.readouterr().err


def test_api_reports_derived_status(conn, tmp_path):
    from fastapi.testclient import TestClient

    from portfolio_monitor.api import create_app
    from portfolio_monitor.auth import hash_password

    record_announcement(conn, announcement(additions=[{"name": "New Co"}]), NOW)
    db = conn.execute("PRAGMA database_list").fetchone()["file"]
    client = TestClient(create_app(db, hash_password("pw pw pw pw"), "k" * 48), base_url="https://testserver",
                        client=("127.0.0.1", 50000))
    assert client.post("/v1/login", json={"password": "pw pw pw pw"}).status_code == 200
    [event] = client.get("/v1/rebalance-events").json()["events"]
    expected = "effective_announced" if datetime.now(timezone.utc) >= EFFECTIVE else "announced"
    assert event["status"] == expected and event["kind"] == "unscheduled"
    assert event["observations"][0]["announced_changes"]["additions"] == [{"name": "New Co"}]
