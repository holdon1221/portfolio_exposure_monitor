import asyncio
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from portfolio_monitor.classification.taxonomy import load_taxonomy
from portfolio_monitor.etf.importer import main as etf_main
from portfolio_monitor.etf.rebalance import AnnouncementError, constituent_change, evaluate, expand_rules, load_rules, \
    maintain, nth_weekday, observe_changes, parse_announcement, record_announcement, rule_estimates, status_of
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
                 "effective_at": "2026-12-21T14:30:00Z", "source_url": "https://x.invalid/a"}).encode(), "no changes"),
    (json.dumps({"subject": "S&P 500", "announced_at": "2026-12-05T00:00:00Z", "effective_at": "2026-12-21T14:30:00Z",
                 "source_url": "https://x.invalid/a", "additions": [{"instrument": "AAPL"}]}).encode(),
     "kind:VENUE:SYMBOL"),
    (json.dumps({"subject": "S&P 500", "announced_at": "2026-12-05T00:00:00Z", "effective_at": "2026-12-21T14:30:00Z",
                 "source_url": "https://x.invalid/a", "weights": [{"instrument": "stock:US:A", "weight": 5}]}).encode(),
     "fraction"),
    (json.dumps({"subject": "S&P 500", "announced_at": "2026-12-05T00:00:00Z", "effective_at": "2026-12-21T14:30:00Z",
                 "source_url": "http://x", "additions": [{"name": "A"}]}).encode(), "https"),
    (json.dumps({"subject": "S&P 500", "announced_at": "2026-12-05T00:00:00Z", "effective_at": "2026-12-21T14:30:00Z",
                 "source_url": "https:///path", "additions": [{"name": "A"}]}).encode(), "host"),
    (json.dumps({"subject": "S&P 500", "announced_at": "2026-12-05T00:00:00Z", "effective_at": "2026-12-21T14:30:00Z",
                 "additions": [{"name": "A"}]}).encode(), "https"),
    (json.dumps({"subject": "S&P 500", "announced_at": "2026-12-05T00:00:00Z", "effective_at": "2026-12-21T14:30:00Z",
                 "source_url": "https://a b", "additions": [{"name": "A"}]}).encode(), "https"),
    (json.dumps({"subject": "S&P 500", "announced_at": "2026-12-05T00:00:00Z", "effective_at": "2026-12-21T14:30:00Z",
                 "source_url": "https://[::1/x", "additions": [{"name": "A"}]}).encode(), "https"),
    (json.dumps({"subject": "S&P 500", "announced_at": 5, "effective_at": "2026-12-21T14:30:00Z"}).encode(), "ISO"),
    (json.dumps({"subject": "S&P 500", "announced_at": "0001-01-01T00:00:00+14:00",
                 "effective_at": "2026-12-21T14:30:00Z"}).encode(), "announced_at"),
])
def test_announcement_validation(body, message):
    with pytest.raises(AnnouncementError, match=message):
        parse_announcement(body)


def test_announcement_links_to_nearby_scheduled_event(conn):
    expand_rules(conn, load_rules(), NOW)
    record_announcement(conn, announcement(additions=[{"instrument": "stock:US:CCC"}]), NOW + timedelta(days=5))
    assert statuses(conn, NOW + timedelta(days=6))[("S&P 500", "scheduled", iso(ESTIMATE))] == "announced"
    assert statuses(conn, EFFECTIVE)[("S&P 500", "scheduled", iso(ESTIMATE))] == "effective_announced"
    for effective in ("2027-01-29T14:30:00Z", "2027-02-01T14:30:00Z"):
        far = announcement(effective_at=effective, additions=[{"name": "Someone"}])
        assert record_announcement(conn, far, NOW + timedelta(days=5))[1]
    st = statuses(conn, NOW + timedelta(days=6))
    assert ("S&P 500", "unscheduled", "2027-01-29T14:30:00.000000Z") in st
    assert ("S&P 500", "unscheduled", "2027-02-01T14:30:00.000000Z") in st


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
    assert conn.execute("SELECT COUNT(*) FROM rebalance_observations WHERE kind = 'confirmed'").fetchone()[0] == 0
    version(conn, date(2026, 12, 22), ["CCC"], kind="partial", weights={"CCC": D("0.1")})
    evaluate(conn, datetime(2026, 12, 23, tzinfo=timezone.utc))
    assert conn.execute("SELECT COUNT(*) FROM rebalance_observations WHERE kind = 'confirmed'").fetchone()[0] == 0
    version(conn, date(2026, 12, 23), ["AAA", "CCC"])
    evaluate(conn, datetime(2026, 12, 24, tzinfo=timezone.utc))
    row = conn.execute("SELECT evidence FROM rebalance_observations WHERE kind = 'confirmed'").fetchone()
    assert json.loads(row["evidence"])["matched"] == ["add:stock:US:CCC", "delete:stock:US:BBB"]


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


def test_corrected_filing_repeats_no_observation(conn):
    def store(day, names, revision, hours):
        at = datetime(2027, 2, 3, tzinfo=timezone.utc) + timedelta(hours=hours)
        rows = [Holding(n, "security", K("stock", "US", n), weight=D(1) / len(names)) for n in names]
        assert store_version(conn, FUND, Parsed(day, "issuer_full", rows, effective_at=at, parser_revision=revision),
                             None, at, [], at)[1] in ("new", "correction")
        observe_changes(conn, at)
        return [json.loads(r["evidence"])["added"] for r in conn.execute(
            "SELECT evidence FROM rebalance_observations WHERE kind = 'observed_change' ORDER BY observation_id")]
    first, second = date(2027, 1, 4), date(2027, 2, 1)
    assert store(first, ["AAA", "BBB"], "r1", 0) == store(first, ["AAA", "BBB"], "r2", 1) == []
    for hours, revision in enumerate(("r2", "r3", "r4"), 2):
        assert store(second, ["AAA", "CCC"], revision, hours) == [["stock:US:CCC"]]
    assert store(first, ["AAA", "BBB"], "r4", 5) == [["stock:US:CCC"]]
    assert store(second, ["AAA", "DDD"], "r5", 6) == [["stock:US:CCC"], ["stock:US:DDD"]]


def test_only_constituents_count_as_observed_changes(conn):
    stock = Holding("US0000000001", "security", K("stock", "US", "AAA"), weight=D("0.9"))
    unresolved = Holding("US0000000001", "security", None, weight=D("0.9"))
    bond, other = (Holding(name, "security", None, weight=D("0.1")) for name in ("PRIVATE CO#7", "OTHER CO#7"))
    moved = Holding("PRIVATE CO#9", "security", None, weight=D("0.1"))
    future, rolled = (Holding(name, "derivative", None, notional=D(1), market_value=D(0))
                      for name in ("S&P FUTURE#3", "S&P FUTURE#4"))
    receivable = Holding("other-assets", "cash", None, weight=D(0))

    def store(day, *rows):
        at = datetime(2027, 1, day, 12, tzinfo=timezone.utc)
        assert store_version(conn, FUND, Parsed(date(2027, 1, day), "issuer_full", list(rows), D(1000),
                                                effective_at=at), None, at, [], at)[1] == "new"
        observe_changes(conn, at)
        return [(e["added"], e["removed"]) for e in (json.loads(r["evidence"]) for r in conn.execute(
            "SELECT evidence FROM rebalance_observations WHERE kind = 'observed_change' ORDER BY observation_id"))]
    assert store(4, stock, bond, future) == []
    assert store(5, stock, moved, rolled, receivable) == []
    assert store(6, unresolved, moved, future) == []
    replaced = (["unresolved:OTHER CO"], ["unresolved:PRIVATE CO"])
    assert store(7, stock, other, future) == [replaced]
    renamed = Holding("US0000000003", "security", K("stock", "US", "BBB"), weight=D("0.9"))
    assert store(8, renamed, other, future) == [replaced, (["stock:US:BBB"], ["stock:US:AAA"])]


def test_reparsed_filing_with_an_earlier_style_observation_records_nothing(conn):
    def store(day, revision, *names):
        rows = [Holding(n, "security", K("stock", "US", n), weight=D(1) / len(names)) for n in names]
        rows.append(Holding(f"FUTURE#{day}", "derivative", None, notional=D(1), market_value=D(0)))
        at = datetime(2027, 1, 20, day, tzinfo=timezone.utc)
        return store_version(conn, FUND, Parsed(date(2027, 1, day), "issuer_full", rows, D(1000), effective_at=at,
                                                parser_revision=revision), None, at, [], at)[0]
    first, second = store(4, "r1", "AAA", "BBB"), store(5, "r1", "AAA", "CCC")
    at = datetime(2027, 2, 1, tzinfo=timezone.utc)
    observe_changes(conn, at)
    old = {"version_id": second, "previous_version_id": first, "added": ["stock:US:CCC", "unresolved:FUTURE#5"],
           "removed": ["stock:US:BBB", "unresolved:FUTURE#4"]}
    event = conn.execute("SELECT event_id FROM rebalance_observations WHERE kind = 'observed_change'").fetchone()[0]
    conn.execute("""INSERT INTO rebalance_observations (event_id, observed_at, recorded_at, kind, evidence)
                    VALUES (?, ?, ?, 'observed_change', ?)""", (event, iso(at), iso(at), json.dumps(old)))
    count = "SELECT COUNT(*) FROM rebalance_observations"
    before = conn.execute(count).fetchone()[0]
    store(4, "r2", "AAA", "BBB"), store(5, "r2", "AAA", "CCC")
    observe_changes(conn, at)
    assert conn.execute(count).fetchone()[0] == before


@pytest.mark.parametrize("before, after, expected", [
    ([("1", "AAA")], [("1", "CCC")], (["stock:US:CCC"], ["stock:US:AAA"])),
    ([("US0000000001", "OLD")], [("US0000000001", "NEW")], ([], [])),
    ([("US0000000001", None)], [("US0000000001~2", "AAA")], ([], [])),
    ([("LOAN CO#1", None)], [("LOAN CO#4", None), ("LOAN CO#9", None)], (["unresolved:LOAN CO (2)"], [])),
])
def test_constituents_are_matched_by_identifier_or_instrument(conn, before, after, expected):
    ids = []
    for day, rows in ((4, before), (5, after)):
        holdings = [Holding(key, "security", K("stock", "US", symbol) if symbol else None, weight=D(1) / len(rows))
                    for key, symbol in rows]
        at = datetime(2027, 1, day, tzinfo=timezone.utc)
        ids.append(store_version(conn, FUND, Parsed(date(2027, 1, day), "issuer_full", holdings, effective_at=at), None,
                                 at, [], at)[0])
    assert constituent_change(conn, *ids) == expected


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


def test_holdings_before_effective_close_do_not_count(conn):
    late = announcement(effective_at="2026-12-21T22:30:00Z", additions=[{"instrument": "stock:US:CCC"}])
    record_announcement(conn, late, NOW)
    version(conn, date(2026, 12, 21), ["AAA", "CCC"])
    evaluate(conn, datetime(2026, 12, 22, 1, 0, tzinfo=timezone.utc))
    assert conn.execute("SELECT COUNT(*) FROM rebalance_observations WHERE kind = 'confirmed'").fetchone()[0] == 0
    version(conn, date(2026, 12, 22), ["AAA", "CCC"])
    evaluate(conn, datetime(2026, 12, 23, 1, 0, tzinfo=timezone.utc))
    assert conn.execute("SELECT COUNT(*) FROM rebalance_observations WHERE kind = 'confirmed'").fetchone()[0] == 1


def test_unresolved_weights_block_confirmation(conn):
    record_announcement(conn, announcement(additions=[{"instrument": "stock:US:CCC"}],
                                           weights=[{"name": "New Co", "weight": "0.1"}]), NOW)
    version(conn, date(2026, 12, 21), ["AAA", "CCC"])
    at = datetime(2026, 12, 22, tzinfo=timezone.utc)
    evaluate(conn, at)
    assert list(statuses(conn, at).values()) == ["effective_unverifiable"]


def test_knowledge_cutoff_and_reimport(conn):
    ann = announcement(additions=[{"instrument": "stock:US:CCC"}])
    record_announcement(conn, ann, datetime(2026, 12, 23, tzinfo=timezone.utc))
    version(conn, date(2026, 12, 21), ["AAA", "CCC"])
    evaluate(conn, datetime(2026, 12, 22, 12, tzinfo=timezone.utc))
    assert conn.execute("SELECT COUNT(*) FROM rebalance_observations WHERE kind = 'confirmed'").fetchone()[0] == 0
    evaluate(conn, datetime(2026, 12, 23, 1, tzinfo=timezone.utc))
    assert record_announcement(conn, ann, datetime(2026, 12, 23, 2, tzinfo=timezone.utc))[1] is False
    at = datetime(2026, 12, 23, 3, tzinfo=timezone.utc)
    evaluate(conn, at)
    assert list(statuses(conn, at).values()) == ["confirmed"]
    assert conn.execute("SELECT COUNT(*) FROM rebalance_observations WHERE kind = 'confirmed'").fetchone()[0] == 1


def test_session_revisions_count_once_and_early_close_estimate(conn):
    record_announcement(conn, announcement(additions=[{"instrument": "stock:US:CCC"}]), NOW)
    early = datetime(2026, 12, 22, 14, 30, tzinfo=timezone.utc)
    repo.insert_calendar_version(conn, "US", [[iso(early), iso(early + timedelta(hours=3))],
                                              session(23)], NOW + timedelta(days=1))
    evaluate(conn, datetime(2026, 12, 23, 22, 0, tzinfo=timezone.utc))
    assert list(statuses(conn, datetime(2026, 12, 23, 22, tzinfo=timezone.utc)).values()) == ["pending_data"]
    repo.insert_calendar_version(conn, "US", [[iso(datetime(2027, 3, 19, 13, 30, tzinfo=timezone.utc)),
                                               iso(datetime(2027, 3, 19, 17, 0, tzinfo=timezone.utc))]], NOW)
    expand_rules(conn, [r for r in load_rules() if r.index_id == "S&P 500"], NOW + timedelta(days=2))
    estimates = {r[0] for r in conn.execute("SELECT scheduled_at_estimate FROM rebalance_events WHERE kind = "
                                            "'scheduled'")}
    assert "2027-03-19T17:00:00.000000Z" in estimates


def test_observed_change_with_unresolved_components(conn):
    for day, name in ((17, "OLD"), (18, "NEW")):
        rows = [Holding(name, "security", None, weight=D(1))]
        at = datetime(2026, 12, day, 23, tzinfo=timezone.utc)
        store_version(conn, FUND, Parsed(date(2026, 12, day), "issuer_full", rows, effective_at=at), None, at, [],
                      at)
    observe_changes(conn, datetime(2026, 12, 19, tzinfo=timezone.utc))
    row = conn.execute("SELECT observed_at, evidence FROM rebalance_observations WHERE kind = 'observed_change'"
                       ).fetchone()
    assert json.loads(row["evidence"])["added"] == ["unresolved:NEW"]
    assert row["observed_at"] == "2026-12-18T23:00:00.000000Z"


def test_carried_forward_holdings_are_estimated(conn):
    from portfolio_monitor.etf.rebalance import carried_forward
    from portfolio_monitor.etf.versions import Composer
    from portfolio_monitor.exposure.lookthrough import Classification, expand
    from portfolio_monitor.exposure.valuation import Market, Quote

    rows = [Holding("AAA", "security", K("stock", "US", "AAA"), quantity=D(100), weight=D(1), price=D(50),
                    currency="USD")]
    at = datetime(2026, 12, 17, 23, tzinfo=timezone.utc)
    store_version(conn, FUND, Parsed(date(2026, 12, 17), "issuer_full", rows, shares_outstanding=D(1000),
                                     effective_at=at), None, at, [], at)
    record_announcement(conn, announcement(additions=[{"instrument": "stock:US:CCC"}]), NOW)
    later = datetime(2026, 12, 23, 22, tzinfo=timezone.utc)
    evaluate(conn, later)
    market = Market({K("stock", "US", "AAA"): Quote(D(60), "USD", "fresh")}, {"KRW": D(1), "USD": D(1000)})

    def run(knowledge):
        comp = Composer(conn, market, knowledge, knowledge, lambda e: carried_forward(conn, e, knowledge, knowledge))
        leaves = expand("a", FUND, D(60000), "exact", lambda k: Classification("Equity", entity="x"), comp,
                        shares=D(10)).leaves
        return [(leaf.exposure, leaf.quality) for leaf in leaves], comp.flags

    assert run(datetime(2026, 12, 21, tzinfo=timezone.utc)) == ([(D(60000), "exact")], set())
    assert run(later) == ([(D(60000), "estimated")], {"holdings_carried_forward:stock:US:FUND"})


def test_holdings_closing_after_evaluation_time_do_not_count(conn):
    record_announcement(conn, announcement(additions=[{"instrument": "stock:US:CCC"}]), NOW)
    version(conn, date(2026, 12, 21), ["AAA", "CCC"], kind="pcf", recorded=datetime(2026, 12, 21, 14, 45,
                                                                                    tzinfo=timezone.utc))
    evaluate(conn, datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc))
    assert conn.execute("SELECT COUNT(*) FROM rebalance_observations WHERE kind = 'confirmed'").fetchone()[0] == 0


def test_reimport_after_rule_expansion_is_deduplicated(conn):
    ann = announcement(additions=[{"instrument": "stock:US:CCC"}])
    first, created = record_announcement(conn, ann, NOW)
    assert created
    expand_rules(conn, load_rules(), NOW)
    assert record_announcement(conn, ann, NOW + timedelta(hours=1)) == (first, False)
    assert conn.execute("SELECT COUNT(*) FROM rebalance_observations WHERE kind = 'announced'").fetchone()[0] == 1


def test_holiday_and_revised_estimates(conn):
    sp = [r for r in load_rules() if r.index_id == "S&P 500"]
    march = [[iso(datetime(2027, 3, d, 13, 30, tzinfo=timezone.utc)),
              iso(datetime(2027, 3, d, 20, tzinfo=timezone.utc))] for d in (17, 18, 22)]
    repo.insert_calendar_version(conn, "US", march, NOW)
    expand_rules(conn, sp, NOW)
    estimates = {r[0] for r in conn.execute("SELECT scheduled_at_estimate FROM rebalance_events")}
    assert "2027-03-18T20:00:00.000000Z" in estimates and iso(ESTIMATE) in estimates
    early = datetime(2026, 12, 18, 14, 30, tzinfo=timezone.utc)
    repo.insert_calendar_version(conn, "US", [[iso(early), iso(early + timedelta(hours=3, minutes=30))]],
                                 NOW + timedelta(hours=1))
    expand_rules(conn, sp, NOW + timedelta(hours=2))
    expand_rules(conn, sp, NOW + timedelta(hours=3))
    rows = conn.execute("""SELECT o.effective_at, o.evidence FROM rebalance_observations o JOIN rebalance_events e
                           USING (event_id) WHERE e.scheduled_at_estimate = ? ORDER BY o.observation_id""",
                        (iso(ESTIMATE),)).fetchall()
    assert [r["effective_at"] for r in rows] == [iso(ESTIMATE), "2026-12-18T18:00:00.000000Z"]
    assert json.loads(rows[1]["evidence"])["revised_from"] == iso(ESTIMATE)


def test_observed_change_time_covers_backfilled_previous_version(conn):
    late = datetime(2026, 12, 20, tzinfo=timezone.utc)
    for day, name, at in ((17, "OLD", late), (18, "NEW", datetime(2026, 12, 18, 23, tzinfo=timezone.utc))):
        rows = [Holding(name, "security", K("stock", "US", name), weight=D(1))]
        store_version(conn, FUND, Parsed(date(2026, 12, day), "issuer_full", rows,
                                         effective_at=datetime(2026, 12, day, 23, tzinfo=timezone.utc)),
                      None, at, [], at)
    observe_changes(conn, datetime(2026, 12, 21, tzinfo=timezone.utc))
    assert conn.execute("SELECT observed_at FROM rebalance_observations WHERE kind = 'observed_change'"
                        ).fetchone()[0] == iso(late)


def test_superseded_versions_are_not_evidence(conn):
    record_announcement(conn, announcement(additions=[{"instrument": "stock:US:CCC"}]), NOW)
    version(conn, date(2026, 12, 21), ["AAA", "CCC"], recorded=datetime(2026, 12, 21, 23, tzinfo=timezone.utc))
    version(conn, date(2026, 12, 21), ["AAA", "DDD"], recorded=datetime(2026, 12, 21, 23, 30, tzinfo=timezone.utc))
    evaluate(conn, datetime(2026, 12, 22, tzinfo=timezone.utc))
    assert conn.execute("SELECT COUNT(*) FROM rebalance_observations WHERE kind = 'confirmed'").fetchone()[0] == 0


def test_unresolved_rows_block_deletion_proof_and_duplicates_sum(conn):
    from portfolio_monitor.etf.rebalance import match_version
    full = {"version_id": 1, "source_kind": "issuer_full"}
    changes = {"additions": [], "deletions": [{"instrument": "stock:US:BBB"}],
               "weights": [{"instrument": "stock:US:AAA", "weight": "0.3"}]}
    held = {"stock:US:AAA": D("0.3"), "unresolved:BBB CORP": D("0.1")}
    assert match_version(changes, full, held)[0] == "incomplete"
    rows = [Holding("A1", "security", K("stock", "US", "AAA"), weight=D("0.5")),
            Holding("A2", "security", K("stock", "US", "AAA"), weight=D("0.5"))]
    at = datetime(2026, 12, 21, 23, tzinfo=timezone.utc)
    vid = store_version(conn, FUND, Parsed(date(2026, 12, 21), "issuer_full", rows, effective_at=at), None, at, [],
                        at)[0]
    from portfolio_monitor.etf.rebalance import holdings_of
    row = conn.execute("SELECT * FROM etf_versions WHERE version_id = ?", (vid,)).fetchone()
    assert holdings_of(conn, row) == {"stock:US:AAA": D(1)}


def test_carried_forward_uses_index_snapshot_of_version(conn):
    from portfolio_monitor.etf.rebalance import carried_forward
    at = datetime(2026, 12, 17, 23, tzinfo=timezone.utc)
    vid = version(conn, date(2026, 12, 17), ["AAA"], recorded=at)
    record_announcement(conn, announcement(additions=[{"instrument": "stock:US:CCC"}]), NOW)
    later = datetime(2026, 12, 23, 22, tzinfo=timezone.utc)
    evaluate(conn, later)
    row = conn.execute("SELECT * FROM etf_versions WHERE version_id = ?", (vid,)).fetchone()
    assert row["index_id"] == "S&P 500" and carried_forward(conn, row, later, later)
    conn.execute("UPDATE etf_metadata SET index_id = 'OTHER'")
    assert carried_forward(conn, row, later, later)


def test_contradicting_correction_withdraws_confirmation(conn):
    record_announcement(conn, announcement(additions=[{"instrument": "stock:US:CCC"}]), NOW)
    version(conn, date(2026, 12, 21), ["AAA", "CCC"], recorded=datetime(2026, 12, 21, 23, tzinfo=timezone.utc))
    evaluate(conn, datetime(2026, 12, 22, tzinfo=timezone.utc))
    at = datetime(2026, 12, 22, 2, tzinfo=timezone.utc)
    version(conn, date(2026, 12, 21), ["AAA", "DDD"], recorded=datetime(2026, 12, 22, 1, tzinfo=timezone.utc))
    evaluate(conn, at)
    kinds = [r[0] for r in conn.execute("SELECT kind FROM rebalance_observations ORDER BY observation_id")]
    assert "confirmed" in kinds and kinds[-1] == "evidence_withdrawn"
    assert list(statuses(conn, at).values()) == ["effective_announced"]


def test_cash_rows_do_not_block_deletion_proof():
    from portfolio_monitor.etf.rebalance import match_version
    changes = {"additions": [], "deletions": [{"instrument": "stock:US:BBB"}], "weights": []}
    held = {"stock:US:AAA": D("0.9"), "cash:USD": D("0.1")}
    assert match_version(changes, {"version_id": 1, "source_kind": "issuer_full"}, held)[0] == "confirmed"


def test_unknown_weight_is_incomplete_not_zero():
    from portfolio_monitor.etf.rebalance import match_version
    changes = {"additions": [], "deletions": [], "weights": [{"instrument": "stock:US:AAA", "weight": "0"}]}
    held = {"stock:US:AAA": None}
    assert match_version(changes, {"version_id": 1, "source_kind": "issuer_full"}, held)[0] == "incomplete"
