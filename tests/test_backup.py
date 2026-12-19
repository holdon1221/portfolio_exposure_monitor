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


def test_retention_keeps_last_day_then_one_per_day(tmp_path):
    d = tmp_path / "backups"
    d.mkdir()
    stamps = [NOW - timedelta(hours=h) for h in range(0, 24 * 20, 6)]
    for when in stamps:
        (d / f"{when.strftime('%Y%m%dT%H%M%SZ')}.enc").write_bytes(b"x")
    (d / "notes.enc").write_bytes(b"x")
    prune_backups(d, NOW)
    kept = sorted(datetime.strptime(p.stem, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
                  for p in d.glob("2*.enc"))
    recent = [k for k in kept if NOW - k <= timedelta(days=1)]
    older = [k for k in kept if NOW - k > timedelta(days=1)]
    assert len(recent) == 5
    assert all(NOW - k <= timedelta(days=14) for k in older)
    assert len({k.date() for k in older}) == len(older) == 13
    only_old = tmp_path / "old"
    only_old.mkdir()
    (only_old / "20250101T000000Z.enc").write_bytes(b"x")
    assert prune_backups(only_old, NOW) == []


def test_restore_does_not_replace_a_target_created_meanwhile(db, key, tmp_path, monkeypatch):
    made = create_backup(db, tmp_path / "backups", key, NOW)
    target = tmp_path / "late.db"
    real = backup.decrypt_file

    def racing(source, out, k):
        real(source, out, k)
        target.write_bytes(b"other process")

    monkeypatch.setattr(backup, "decrypt_file", racing)
    with pytest.raises(BackupError):
        restore_backup(made, target, key)
    assert target.read_bytes() == b"other process"
    assert not list(tmp_path.glob(".late.db.*"))


def test_staging_file_is_private_from_creation(db, key, tmp_path, monkeypatch):
    made = create_backup(db, tmp_path / "backups", key, NOW)
    seen = []
    real = backup.decrypt_file

    def check(source, out, k):
        seen.append(oct(os.fstat(out.fileno()).st_mode)[-3:])
        real(source, out, k)

    monkeypatch.setattr(backup, "decrypt_file", check)
    old = os.umask(0o022)
    try:
        restore_backup(made, tmp_path / "private.db", key)
    finally:
        os.umask(old)
    assert seen == ["600"]


def test_corrupt_chunk_length_rejected(db, key, tmp_path):
    made = create_backup(db, tmp_path / "backups", key, NOW)
    data = bytearray(made.read_bytes())
    header = len(backup.MAGIC) + 16
    data[header:header + 4] = (2 ** 31).to_bytes(4, "big")
    bad = tmp_path / "len.enc"
    bad.write_bytes(bytes(data))
    with pytest.raises(BackupError, match="chunk length"):
        restore_backup(bad, tmp_path / "len.db", key)


def test_reader_works_after_writer_closed(db):
    reader = connect(db, readonly=True)
    assert reader.execute("SELECT COUNT(*) FROM heartbeats").fetchone()[0] == 1
    reader.close()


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
                      "CapabilityBoundingSet=", "UMask=0007" if unit == "pem-api.service" else "UMask=0077"):
        assert directive in text, (unit, directive)
    assert "User=root" not in text


def test_brokers_are_isolated():
    mcp = (UNITS / "pem-mcp@.service").read_text()
    egress = (UNITS / "pem-egress@.service").read_text()
    collector = (UNITS / "pem-collector.service").read_text()
    assert "Group=pem-%i-sock" in mcp and "pem-bridge" not in mcp
    assert "User=pem-egress-%i" in egress and "/var/lib/pem-egress-%i" in egress
    assert "SupplementaryGroups=pem-shinhansec-sock pem-miraeasset-sock" in collector


def test_loopback_only_where_required():
    for unit in ("pem-api.service", "pem-mcp@.service"):
        text = (UNITS / unit).read_text()
        assert "IPAddressDeny=any" in text and "IPAddressAllow=localhost" in text
    assert "--listen-host 127.0.0.1" in (UNITS / "pem-egress@.service").read_text()
    assert "IPAddressDeny=any" in (UNITS / "pem-backup.service").read_text()


def test_bridge_firewall_check_accepts_names_and_numeric_uids():
    import re
    import subprocess
    line = next(l for l in (UNITS / "pem-mcp@.service").read_text().splitlines() if l.startswith("ExecStartPre="))
    script = line.split("-c '", 1)[1].rsplit("'", 1)[0].replace("$$", "$").replace("%i", "shinhansec")
    pattern = re.search(r'grep -Eq "(.*)"', script).group(1).replace("$u", "1234")
    for listing in ('meta skuid "pem-shinhansec" drop', "meta skuid pem-shinhansec drop", "meta skuid 1234 drop"):
        assert re.search(pattern, listing)
    assert not re.search(pattern, "meta skuid 99 drop")
    assert subprocess.run(["sh", "-n", "-c", script]).returncode == 0


def test_backup_dir_must_be_private_and_status_is_written(db, key, tmp_path):
    from portfolio_monitor.storage.backup import write_status
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o770)
    os.chmod(shared, 0o770)
    with pytest.raises(BackupError):
        create_backup(db, shared, key, NOW)
    write_status(tmp_path, "20261201T000000Z.enc", NOW)
    status = tmp_path / "backup-status.json"
    assert oct(status.stat().st_mode)[-3:] == "640"
    assert '"at": "2026-12-01T00:00:00.000000Z"' in status.read_text()
