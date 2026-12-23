import json
import sqlite3
import zlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest
from test_okx_margin import INVERSE, LINEAR, account, leg, row

from portfolio_monitor import restate as module
from portfolio_monitor.config import AccountConfig, Settings
from portfolio_monitor.market.book import QuoteBook
from portfolio_monitor.market.feeds import Batch, Entry
from portfolio_monitor.models import AccountFetch, CashQuality, FetchStatus, NavQuality
from portfolio_monitor.restate import ROW_CHECK, main, restate
from portfolio_monitor.snapshot import compute_snapshot, write_snapshot
from portfolio_monitor.storage import repo
from portfolio_monitor.storage.backup import create_key, load_key, restore_backup
from portfolio_monitor.storage.db import connect, migrate
from portfolio_monitor.storage.replica import publish_replica

START = datetime(2026, 12, 1, tzinfo=timezone.utc)
NOW = START + timedelta(hours=2)
OKX = AccountConfig(id="33333333-3333-4333-8333-333333333333", provider="okx", type="main", label="X", secret="x",
                    nav_confirmed=True)
BANK = AccountConfig(id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", provider="kiwoom", type="general", label="K", secret="k")
MINUTES = 3


def as_recorded_before_the_fix(fetch):
    return replace(fetch, nav_quality=NavQuality.INDETERMINATE,
                   positions=[p for p in fetch.positions if p.extra.get("wallet") != "isolated_margin"],
                   detail={**fetch.detail, "row_mismatches": ["USDT"],
                           "reconciliation": {**fetch.detail["reconciliation"], ROW_CHECK: False}})


def isolated_account(case=LINEAR, side="short"):
    legs = [leg(case, "isolated", side)]
    return account([row(case, legs)], legs)


def fill(path, change=as_recorded_before_the_fix, source=isolated_account):
    conn = connect(path)
    migrate(conn)
    for a in (OKX, BANK):
        repo.register_account(conn, a, START)
    book = QuoteBook()
    for i in range(MINUTES):
        minute = START + timedelta(minutes=i)
        at, boundary = minute + timedelta(seconds=5), minute + timedelta(seconds=50)
        repo.record_fetch(conn, change(replace(source(), requested_at=at, received_at=at)), minute, 0, at)
        repo.record_fetch(conn, AccountFetch(account_id=BANK.id, status=FetchStatus.OK, requested_at=at,
                                             received_at=at, cash={"KRW": D(5_000_000)},
                                             cash_quality=CashQuality.EXACT, nav_quality=NavQuality.EXACT),
                          minute, 0, at)
        for currency, rate, feed in (("USDT", D(1350 + i), "upbit"), ("USD", D(1340), "toss")):
            book.record(conn, Batch("fx", feed, at, {currency: Entry(rate, "KRW", at)}), at)
        snap = compute_snapshot(conn, [OKX, BANK], book, minute, boundary, boundary, None, timedelta(minutes=3),
                                timedelta(days=1))
        write_snapshot(conn, snap, "timely", boundary, boundary)
    return conn


@pytest.fixture
def env(tmp_path):
    (tmp_path / "s.toml").write_text("")
    conn = fill(tmp_path / "monitor.db")
    yield conn, Settings(data_dir=tmp_path, secrets_file=tmp_path / "s.toml", accounts=(OKX, BANK)), tmp_path
    conn.close()


def dump(conn):
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY rowid")] for t in tables}


def test_affected_minutes_get_a_corrected_revision_and_originals_stay(env):
    conn, settings, tmp_path = env
    publish_replica(tmp_path / "monitor.db", make_dir(tmp_path / "replica"))
    before = dump(conn)
    assert {r[0] for r in conn.execute("SELECT nav_quality FROM portfolio_snapshots")} == {"partial"}
    assert restate(conn, settings, NOW, apply=False) == {
        "repairable": 3, "first": "2026-12-01T00:00", "last": "2026-12-01T00:02"}
    assert dump(conn) == before
    assert restate(conn, settings, NOW, apply=True)["restated"] == 3
    after = dump(conn)
    changed = {t for t in before if before[t] != after[t]}
    assert changed == {"portfolio_snapshots", "exposure_snapshots", "nav_history"}
    assert all(after[t][:len(before[t])] == before[t] for t in changed)
    rows = conn.execute("SELECT * FROM portfolio_snapshots WHERE revision = 1 ORDER BY minute").fetchall()
    equity = LINEAR["cash"] + LINEAR["upl"]
    for i, r in enumerate(rows):
        rate = D(1350 + i)
        assert (r["kind"], r["nav_quality"], r["missing_accounts"]) == ("restatement", "exact", "[]")
        assert D(r["nav_krw"]) == equity * rate + 5_000_000
        assert abs(D(r["short"])) == LINEAR["exposure_usd"] * rate and D(r["net"]) < 0 and D(r["long"]) == 0
        assert D(r["stablecoins"]) == LINEAR["cash"] * rate
        assert "rebuilt" in {kind for kind, _ in repo.unpack(r["inputs"])}
    assert len(rows) == 3 and restate(conn, settings, NOW, apply=True) == {}
    publish_replica(tmp_path / "monitor.db", tmp_path / "replica", rebuild=False)
    copy = sqlite3.connect(tmp_path / "replica" / "monitor.db")
    assert copy.execute("SELECT COUNT(*), SUM(revision) FROM portfolio_snapshots").fetchone() == (6, 3)
    assert copy.execute("SELECT COUNT(*) FROM nav_history").fetchone() == (3,)
    copy.close()


def make_dir(path):
    path.mkdir()
    return path


def real_mismatch():
    legs = [leg(LINEAR, "isolated", "short")]
    return account([row(LINEAR, legs, equity=LINEAR["cash"] + D(50))], legs)


def unconfirmed(fetch):
    fetch = as_recorded_before_the_fix(fetch)
    return replace(fetch, detail={**fetch.detail, "nav_rule_confirmed": False})


def other_check_failed(fetch):
    fetch = as_recorded_before_the_fix(fetch)
    checks = {**fetch.detail["reconciliation"], "valuation_components_sum": False}
    return replace(fetch, detail={**fetch.detail, "reconciliation": checks})


def without_raw(fetch):
    return replace(as_recorded_before_the_fix(fetch), raw=[])


@pytest.mark.parametrize(("change", "source"), [
    (lambda f: f, real_mismatch), (unconfirmed, isolated_account), (other_check_failed, isolated_account),
    (without_raw, isolated_account),
])
def test_readings_that_cannot_be_proven_are_left_alone(tmp_path, change, source):
    conn = fill(tmp_path / "monitor.db", change, source)
    settings = Settings(data_dir=tmp_path, secrets_file=tmp_path / "s.toml", accounts=(OKX, BANK))
    before = dump(conn)
    assert restate(conn, settings, NOW, apply=True) == {"not_repairable": 3}
    assert dump(conn) == before


def test_minutes_whose_accounts_cannot_be_reproduced_are_left_alone(env):
    conn, settings, _ = env
    before = dump(conn)
    assert restate(conn, replace(settings, accounts=(OKX,)), NOW, apply=True) == {"values_differ": 3}
    assert dump(conn) == before


def test_a_damaged_minute_is_counted_and_the_others_continue(env, monkeypatch):
    conn, settings, _ = env
    damaged, quotes_used = [], module.quotes_used

    def fail_once(*args):
        if not damaged:
            damaged.append(True)
            raise zlib.error("damaged")
        return quotes_used(*args)

    monkeypatch.setattr(module, "quotes_used", fail_once)
    result = restate(conn, settings, NOW, apply=True)
    assert (result["unreadable"], result["restated"]) == (1, 2)


def test_recent_minutes_and_minutes_with_a_newer_revision_are_left_to_the_collector(env, monkeypatch):
    conn, settings, _ = env
    assert restate(conn, settings, START + timedelta(minutes=10), apply=True) == {}
    stale = list(module.affected(conn, NOW))
    assert restate(conn, settings, NOW, apply=True)["restated"] == 3
    before = dump(conn)
    monkeypatch.setattr(module, "affected", lambda *_: stale)
    assert restate(conn, settings, NOW, apply=True) == {"changed_meanwhile": 3}
    assert dump(conn) == before


def test_command_is_a_dry_run_until_applied_and_backs_up_first(tmp_path, capsys, monkeypatch):
    data = make_dir(tmp_path / "data")
    fill(data / "monitor.db").close()
    create_key(tmp_path / "backup.key")
    secrets = tmp_path / "s.toml"
    secrets.write_text(f'[app]\nhash_key = "{"h" * 32}"\nbackup_key_file = "{tmp_path / "backup.key"}"\n')
    secrets.chmod(0o600)
    settings = Settings(data_dir=data, secrets_file=secrets, accounts=(OKX, BANK))
    monkeypatch.setattr(module, "load_settings", lambda _: settings)
    monkeypatch.setattr(module, "utc_now", lambda: NOW)
    assert main(["--config", "c.toml"]) == 0
    assert json.loads(capsys.readouterr().out)["repairable"] == 3 and not (data / "backups").exists()
    assert main(["--config", "c.toml", "--apply"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["restated"] == 3
    restore_backup(data / "backups" / result["backup"], tmp_path / "r.db", load_key(tmp_path / "backup.key"))
    restored = sqlite3.connect(tmp_path / "r.db")
    assert restored.execute("SELECT COUNT(*) FROM portfolio_snapshots").fetchone() == (3,)
    restored.close()


def test_coin_margined_positions_are_restated_too(tmp_path):
    conn = fill(tmp_path / "monitor.db", source=lambda: isolated_account(INVERSE, "long"))
    fetch = module.rebuilt_fetch(conn, conn.execute(
        "SELECT run_id FROM collection_runs WHERE account_id = ?", (OKX.id,)).fetchone()[0])
    assert fetch.nav_quality is NavQuality.EXACT
    assert {p.quantity for p in fetch.positions if p.extra.get("wallet") == "isolated_margin"} == {INVERSE["margin"]}
