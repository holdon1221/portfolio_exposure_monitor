import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from portfolio_monitor.storage import backup
from portfolio_monitor.storage.backup import BackupError, create_backup, create_key, load_key, prune_backups, \
    restore_backup
from portfolio_monitor.storage.db import connect, migrate

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
UNITS = Path(__file__).resolve().parents[1] / "deploy/systemd"


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "monitor.db"
    conn = connect(path)
    migrate(conn)
    conn.execute("INSERT INTO heartbeats (component, at) VALUES ('collector', 'x')")
    conn.close()
    return path


@pytest.fixture
def key(tmp_path):
    path = tmp_path / "backup.key"
    create_key(path)
    return load_key(path)


def test_round_trip_and_integrity(db, key, tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "CHUNK", 4096)
    made = create_backup(db, tmp_path / "backups", key, NOW)
    assert made.name == "20261201T000000Z.enc" and oct(made.stat().st_mode)[-3:] == "600"
    assert b"heartbeats" not in made.read_bytes()
    target = tmp_path / "restored.db"
    restore_backup(made, target, key)
    assert sqlite3.connect(target).execute("SELECT component FROM heartbeats").fetchone()[0] == "collector"


def test_tampering_truncation_and_wrong_key(db, key, tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "CHUNK", 4096)
    made = create_backup(db, tmp_path / "backups", key, NOW)
    data = bytearray(made.read_bytes())
    for name, mutate in (("flip", lambda d: d.__setitem__(len(d) // 2, d[len(d) // 2] ^ 1)),
                         ("truncate", lambda d: d.__delitem__(slice(len(d) - 100, len(d)))),
                         ("drop_last_chunk", None), ("extra", lambda d: d.extend(b"x"))):
        copy = bytearray(data)
        if mutate:
            mutate(copy)
        else:
            copy = copy[: len(copy) - 4500]
        bad = tmp_path / f"{name}.enc"
        bad.write_bytes(bytes(copy))
        with pytest.raises(BackupError):
            restore_backup(bad, tmp_path / f"{name}.db", key)
        assert not (tmp_path / f"{name}.db").exists()
    with pytest.raises(BackupError):
        restore_backup(made, tmp_path / "wrongkey.db", os.urandom(32))


def test_restore_refuses_existing_target(db, key, tmp_path):
    made = create_backup(db, tmp_path / "backups", key, NOW)
    with pytest.raises(BackupError):
        restore_backup(made, db, key)


def test_retention_keeps_latest_and_recent(tmp_path):
    d = tmp_path / "backups"
    d.mkdir()
    for days in (30, 20, 13, 1):
        (d / f"{(NOW - timedelta(days=days)).strftime('%Y%m%dT%H%M%SZ')}.enc").write_bytes(b"x")
    (d / "notes.enc").write_bytes(b"x")
    removed = prune_backups(d, NOW)
    assert sorted(p.name[:8] for p in removed) == ["20261101", "20261111"]
    assert len(list(d.glob("*.enc"))) == 3
    only_old = tmp_path / "old"
    only_old.mkdir()
    (only_old / "20250101T000000Z.enc").write_bytes(b"x")
    assert prune_backups(only_old, NOW) == []


def test_key_file_rules(tmp_path):
    path = tmp_path / "k"
    create_key(path)
    with pytest.raises(FileExistsError):
        create_key(path)
    os.chmod(path, 0o644)
    with pytest.raises(BackupError):
        load_key(path)
    short = tmp_path / "short"
    short.write_bytes(b"x" * 16)
    os.chmod(short, 0o600)
    with pytest.raises(BackupError):
        load_key(short)


@pytest.mark.parametrize("unit", ["pem-collector.service", "pem-api.service", "pem-backup.service",
                                  "pem-egress@.service", "pem-mcp@.service"])
def test_units_are_hardened(unit):
    text = (UNITS / unit).read_text()
    for directive in ("NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes",
                      "CapabilityBoundingSet=", "UMask=0077"):
        assert directive in text, (unit, directive)
    assert "User=root" not in text


def test_loopback_only_where_required():
    for unit in ("pem-api.service", "pem-mcp@.service"):
        text = (UNITS / unit).read_text()
        assert "IPAddressDeny=any" in text and "IPAddressAllow=localhost" in text
    assert "--listen-host 127.0.0.1" in (UNITS / "pem-egress@.service").read_text()
    assert "IPAddressDeny=any" in (UNITS / "pem-backup.service").read_text()
