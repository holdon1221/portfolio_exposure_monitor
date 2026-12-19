from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient

from portfolio_monitor.api import create_app
from portfolio_monitor.auth import hash_password
from portfolio_monitor.etf.importer import COLUMNS, HoldingsFileError, import_file, main, parse_holdings
from portfolio_monitor.etf.versions import Composer, Holding, Parsed, store_version
from portfolio_monitor.exposure.valuation import Market
from portfolio_monitor.market.book import QuoteBook
from portfolio_monitor.snapshot import compute_snapshot, write_snapshot
from portfolio_monitor.models import InstrumentKey as K, iso
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.db import connect, migrate

HEADER = ",".join(COLUMNS)
FUND = K("stock", "US", "FUND")
T0 = datetime(2026, 12, 1, 22, 0, tzinfo=timezone.utc)
OPEN = datetime(2026, 12, 2, 14, 30, tzinfo=timezone.utc)
GOOD = (f"{HEADER}\n"
        "AAA,security,stock:US:AAA,,0.6,,,50,USD,,Alpha Inc\n"
        "USD,cash,,,0.1,,,,USD,,Cash\n"
        "SW,derivative,,,,5,-200,,USD,,Swap\n"
        "BBB,security,stock:US:BBB,,0.29,,,20,USD,,\n")


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "e.db")
    migrate(c)
    return c


def test_parses_normalized_csv():
    rows = parse_holdings(("\ufeff" + GOOD).encode())
    assert [h.component_key for h in rows] == ["AAA", "USD", "SW", "BBB"]
    assert rows[0] == Holding("AAA", "security", K("stock", "US", "AAA"), None, D("0.6"), None, None, D(50), "USD",
                              None, "Alpha Inc")
    assert rows[2].notional == D(-200) and rows[2].instrument is None and rows[3].raw_name is None


@pytest.mark.parametrize("body, message", [
    ("a,b\n1,2\n", "header"),
    (f"{HEADER}\nAAA,security,,x,,,,,,,\n", "quantity is not a plain decimal"),
    (f"{HEADER}\nAAA,security,,NaN,,,,,,,\n", "plain decimal"),
    (f"{HEADER}\nAAA,security,,1E+9999,,,,,,,\n", "plain decimal"),
    (f"{HEADER}\nAAA,security,,1_000,,,,,,,\n", "plain decimal"),
    ('"component_key,kind\n', "double quotes"),
    (f'{HEADER}\nAAA,security,,,0.5,,,,,,Al"pha\n', "double quotes"),
    (f"{HEADER}\nAAA,security,,,60,,,,,,\n", "fraction"),
    (f"{HEADER}\nAAA,security,US-AAA,,0.5,,,,,,\n", "kind:VENUE:SYMBOL"),
    (f"{HEADER}\nAAA,security,,,0.5,,,,,\n", "wrong number of fields"),
    (f"{HEADER}\nAAA,security,,,0.5,,,,,,,extra\n", "wrong number of fields"),
    (f"{HEADER}\nAAA,bond,,,0.5,,,,,,\n", "kind must be"),
    (f"{HEADER}\nA;A,security,,,0.5,,,,,,\n", "component_key"),
    (f"{HEADER}\nAAA,security,,,0.5,,,,usd,,\n", "currency"),
])
def test_rejects_malformed_rows(body, message):
    with pytest.raises(HoldingsFileError, match=message):
        parse_holdings(body.encode())


def test_rejects_non_utf8():
    with pytest.raises(HoldingsFileError, match="UTF-8"):
        parse_holdings(HEADER.encode() + b"\n\xff\xfe,security,,,1,,,,,,\n")


def test_import_round_trip_uses_covering_calendar(conn, tmp_path):
    path = tmp_path / "h.csv"
    path.write_text(GOOD)
    late = [[iso(OPEN + timedelta(days=d)), iso(OPEN + timedelta(days=d, hours=7))] for d in (14, 15, 16)]
    repo.insert_calendar_version(conn, "US", late, T0 - timedelta(hours=1))
    assert import_file(conn, FUND, path, date(2026, 12, 1), "issuer_full", T0, fund_net_assets=D(1000),
                       currency="USD") == (None, "deferred")
    repo.insert_calendar_version(conn, "US", [[iso(OPEN - timedelta(days=1)), iso(OPEN - timedelta(hours=17))],
                                              [iso(OPEN), iso(OPEN + timedelta(hours=7))]], T0 - timedelta(days=2))
    ending = [[iso(OPEN - timedelta(days=2)), iso(OPEN - timedelta(days=2) + timedelta(hours=7))],
              [iso(OPEN - timedelta(days=1)), iso(OPEN - timedelta(hours=17))]]
    repo.insert_calendar_version(conn, "US", ending, T0 - timedelta(minutes=30))
    version, status = import_file(conn, FUND, path, date(2026, 12, 1), "issuer_full", T0, fund_net_assets=D(1000),
                                  currency="USD")
    assert status == "new"
    assert conn.execute("SELECT effective_at FROM etf_versions").fetchone()[0] == iso(OPEN)
    comp = Composer(conn, Market({}, {"KRW": D(1)}), OPEN, OPEN)(FUND)
    assert {c.key.symbol: c.weight for c in comp.components} == {"AAA": D("0.6"), "USD": D("0.1"), "SW": D("-0.2"),
                                                                "BBB": D("0.29")}
    assert comp.coverage == D(1)


def test_cli_reports_errors_without_traceback(tmp_path, capsys):
    assert main(["import", "--config", str(tmp_path / "missing.toml"), "--etf", "stock:US:FUND", "--file",
                 str(tmp_path / "x.csv"), "--as-of", "2026-12-01", "--source-kind", "issuer_full"]) == 2
    assert "import error" in capsys.readouterr().err
    assert main(["import", "--config", "c", "--etf", "bad", "--file", "x", "--as-of", "2026-12-01",
                 "--source-kind", "issuer_full"]) == 2


def test_holdings_api_uses_point_in_time_selection(tmp_path):
    db = tmp_path / "m.db"
    conn = connect(db)
    migrate(conn)
    now = datetime.now(timezone.utc)

    def put(kind, effective, symbol):
        held = [Holding(symbol, "security", K("stock", "US", symbol), weight=D(1), price=D(5), currency="USD")]
        return store_version(conn, FUND, Parsed(effective.date(), kind, held, effective_at=effective), None,
                             now - timedelta(days=1), [], now - timedelta(days=1))

    put("issuer_full", now - timedelta(days=2), "OLD")
    put("pcf", now - timedelta(hours=1), "PCF")
    put("issuer_full", now + timedelta(days=2), "FUT")
    minute = (now - timedelta(hours=2)).replace(second=0, microsecond=0)
    boundary = minute + timedelta(seconds=50)
    snap = compute_snapshot(conn, [], QuoteBook(), minute, boundary, boundary, lambda k: None, timedelta(minutes=5),
                            timedelta(minutes=30))
    write_snapshot(conn, snap, "timely", boundary, boundary)
    newer = [Holding("NEW", "security", K("stock", "US", "NEW"), weight=D(1))]
    store_version(conn, FUND, Parsed(minute.date(), "issuer_full", newer, effective_at=minute - timedelta(hours=1)),
                  None, now - timedelta(minutes=30), [], now - timedelta(minutes=30))
    conn.close()
    client = TestClient(create_app(db, hash_password("pw pw pw pw"), "k" * 48), base_url="https://testserver",
                        client=("127.0.0.1", 50000))
    assert client.post("/v1/login", json={"password": "pw pw pw pw"}).status_code == 200
    body = client.get("/v1/etfs/1/holdings").json()
    assert body["as_of"] == iso(minute) and body["revision"] == 0
    assert body["version"]["source_kind"] == "issuer_full"
    assert [h["component_key"] for h in body["holdings"]] == ["OLD"]
    assert body["holdings"][0]["price"] == "5" and body["holdings"][0]["currency"] == "USD"
    assert client.get("/v1/etfs/2/holdings").status_code == 404
    assert client.get("/v1/etfs/999/holdings").status_code == 404


def test_repeated_failed_import_stays_failed(conn, tmp_path):
    path = tmp_path / "bad.csv"
    path.write_text(f"{HEADER}\nAAA,security,,,0.5,,,,,,\n")
    when = datetime(2026, 12, 1, tzinfo=timezone.utc)
    first = import_file(conn, FUND, path, date(2026, 12, 1), "issuer_full", T0, effective_at=when)
    second = import_file(conn, FUND, path, date(2026, 12, 1), "issuer_full", T0, effective_at=when)
    assert first[1].startswith("failed:") and second == (first[0], "failed: unchanged")


def test_size_limit_enforced_while_reading(tmp_path, monkeypatch):
    import portfolio_monitor.etf.importer as importer
    monkeypatch.setattr(importer, "MAX_BYTES", 10)
    path = tmp_path / "big.csv"
    path.write_bytes(b"x" * 1000)
    with pytest.raises(HoldingsFileError, match="too large"):
        importer.read_limited(path)
