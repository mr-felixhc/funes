"""Archive files are private from the moment they exist; backups never collide."""

import json
import os
import sqlite3
import stat

import pytest

from funes import archiver


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture(autouse=True)
def common_umask():
    old = os.umask(0o022)  # the usual default, which would make new files 0644
    yield
    os.umask(old)


@pytest.fixture
def roots(tmp_path):
    roots = {"personal": tmp_path / "personal", "work": tmp_path / "work"}
    for root in roots.values():
        root.mkdir()
    project = roots["personal"] / "-proj"
    project.mkdir()
    line = {"type": "user", "timestamp": "2026-06-01T10:00:00Z", "message": {"content": "funes el memorioso"}}
    (project / "s1.jsonl").write_text(json.dumps(line) + "\n")
    return roots


def test_a_new_archive_and_its_wal_files_are_private_from_creation(tmp_path, roots, monkeypatch):
    db = tmp_path / "data" / "funes.db"
    seen = {}
    real = sqlite3.connect

    def connect(target, *a, **kw):  # the moment SQLite first opens the file
        if str(target) == str(db) and "first" not in seen:
            seen["first"] = _mode(db) if db.exists() else None
        return real(target, *a, **kw)

    monkeypatch.setattr(sqlite3, "connect", connect)
    conn = archiver.connect(db)
    try:
        conn.execute("INSERT INTO meta VALUES ('probe', 'x')")
        conn.commit()  # WAL holds the write while this connection stays open
        assert seen["first"] == 0o600
        assert _mode(tmp_path / "data") == 0o700
        for path in (db, f"{db}-wal", f"{db}-shm"):
            assert _mode(path) == 0o600, path
    finally:
        conn.close()


def test_an_existing_archive_with_open_modes_is_made_private(tmp_path, roots):
    db = tmp_path / "funes.db"
    archiver.sync(db, roots)
    holder = sqlite3.connect(db)  # keeps the WAL files in place
    holder.execute("SELECT 1 FROM sessions").fetchall()
    os.chmod(db, 0o644)
    for sidecar in (f"{db}-wal", f"{db}-shm"):
        if os.path.exists(sidecar):
            os.chmod(sidecar, 0o644)
    try:
        archiver.connect(db).close()
        for path in (db, f"{db}-wal", f"{db}-shm"):
            if os.path.exists(path):
                assert _mode(path) == 0o600, path
    finally:
        holder.close()


def test_an_existing_directory_keeps_its_mode(tmp_path, roots):
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    archiver.sync(shared / "funes.db", roots)
    assert _mode(shared) == 0o755


def test_backups_land_in_a_private_directory_and_never_collide(tmp_path, roots):
    db = tmp_path / "funes.db"
    archiver.sync(db, roots)
    backup_dir = tmp_path / "backups"
    first = archiver.backup(db, backup_dir, keep=5)
    second = archiver.backup(db, backup_dir, keep=5)  # same second, real clock
    assert first != second and first.exists() and second.exists()
    assert _mode(backup_dir) == 0o700
    for path in backup_dir.iterdir():
        assert _mode(path) == 0o600, path.name


def _open_wal_archive(tmp_path, roots, name="funes.db"):
    """A synced archive, closed (no sidecars left), whose file was made 0644 by hand."""
    db = tmp_path / name
    archiver.sync(db, roots)
    assert not os.path.exists(f"{db}-wal")
    os.chmod(db, 0o644)
    return db


OPENERS = {
    "sync": lambda db, roots: archiver.sync(db, roots),
    "search": lambda db, roots: archiver.search(db, "memorioso"),
    "backup": lambda db, roots: archiver.backup(db, db.parent / "backups"),
}


@pytest.mark.parametrize("opener", OPENERS.values(), ids=OPENERS.keys())
def test_a_permissive_archive_is_private_before_sqlite_first_opens_it(tmp_path, roots, monkeypatch, opener):
    db = _open_wal_archive(tmp_path, roots)
    seen = []
    real = sqlite3.connect

    def connect(target, *a, **kw):
        if "immutable=1" not in str(target) and str(db) in str(target):
            seen.append({p: _mode(p) for p in (db, f"{db}-wal", f"{db}-shm") if os.path.exists(p)})
        return real(target, *a, **kw)

    monkeypatch.setattr(sqlite3, "connect", connect)
    opener(db, roots)
    assert seen and all(m == 0o600 for modes in seen for m in modes.values()), seen
    for path in (db, f"{db}-wal", f"{db}-shm"):
        if os.path.exists(path):
            assert _mode(path) == 0o600, path


def test_a_permissive_foreign_database_keeps_its_mode(tmp_path):
    db = tmp_path / "other.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE ledger (x)")
    conn.commit()
    conn.close()
    os.chmod(db, 0o644)
    with pytest.raises(ValueError):
        archiver.search(db, "x")
    with pytest.raises(ValueError):
        archiver.connect(db)
    assert _mode(db) == 0o644


def test_an_archive_reached_through_a_link_has_private_sidecars(tmp_path, roots):
    real_db = tmp_path / "real.db"
    archiver.sync(real_db, roots)
    holder = sqlite3.connect(real_db)  # keeps the sidecars in place
    holder.execute("SELECT 1 FROM sessions").fetchall()
    for sidecar in (f"{real_db}-wal", f"{real_db}-shm"):
        os.chmod(sidecar, 0o644)
    link = tmp_path / "link.db"
    link.symlink_to(real_db)
    try:
        archiver.sync(link, roots)
        for path in (real_db, f"{real_db}-wal", f"{real_db}-shm"):
            assert _mode(path) == 0o600, path
    finally:
        holder.close()


def test_a_dangling_link_creates_a_private_target(tmp_path, roots):
    target = tmp_path / "elsewhere" / "funes.db"
    link = tmp_path / "funes.db"
    link.symlink_to(target)
    archiver.sync(link, roots)
    assert _mode(target) == 0o600
    assert _mode(target.parent) == 0o700


def test_every_missing_parent_is_created_private(tmp_path, roots):
    db = tmp_path / "a" / "b" / "data" / "funes.db"
    archiver.sync(db, roots)
    for directory in (tmp_path / "a", tmp_path / "a" / "b", tmp_path / "a" / "b" / "data"):
        assert _mode(directory) == 0o700, directory
    backups = tmp_path / "x" / "y" / "backups"
    archiver.backup(db, backups)
    for directory in (tmp_path / "x", tmp_path / "x" / "y", backups):
        assert _mode(directory) == 0o700, directory


@pytest.mark.parametrize("argv", [["stats"], ["schema"], ["sql", "SELECT COUNT(*) FROM sessions"]], ids=lambda a: a[0])
def test_cli_readers_secure_a_permissive_archive_before_opening_it(tmp_path, roots, monkeypatch, capsys, argv):
    from funes import cli

    db = _open_wal_archive(tmp_path, roots)
    seen = []
    real = sqlite3.connect

    def connect(target, *a, **kw):
        if "immutable=1" not in str(target) and str(db) in str(target):
            seen.append({p: _mode(p) for p in (db, f"{db}-wal", f"{db}-shm") if os.path.exists(p)})
        return real(target, *a, **kw)

    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.setattr("sys.argv", ["funes", *argv])
    cli.main()
    assert seen and all(m == 0o600 for modes in seen for m in modes.values()), seen


def _uncheckpointed_copy(tmp_path, roots, with_wal=True):
    """A copy of an archive whose schema is still only in its WAL.

    With ``with_wal`` the WAL is copied too and left 0644; without it, only the
    main file is copied (an incomplete manual copy), left 0644.
    """
    db = tmp_path / "live.db"
    holder = archiver.connect(db)  # the schema stays in the WAL while this is open
    try:
        archiver.sync(db, roots)
        copy = tmp_path / "copy.db"
        copy.write_bytes(db.read_bytes())
        wal = tmp_path / "copy.db-wal"
        if with_wal:
            os.chmod(copy, 0o600)
            wal.write_bytes(open(f"{db}-wal", "rb").read())
            os.chmod(wal, 0o644)
        else:
            os.chmod(copy, 0o644)
    finally:
        holder.close()
    probe = sqlite3.connect(f"{copy.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    assert probe.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0, "precondition"
    probe.close()
    return copy, wal


def test_a_permissive_wal_that_hides_the_schema_is_refused_until_fixed(tmp_path, roots):
    copy, wal = _uncheckpointed_copy(tmp_path, roots)
    with pytest.raises(archiver.ArchiveError, match="chmod 600"):
        archiver.search(copy, "memorioso")
    with pytest.raises(archiver.BackupError, match="chmod 600"):
        archiver.backup(copy, tmp_path / "backups")
    with pytest.raises(archiver.ArchiveError, match="chmod 600"):
        archiver.connect(copy)
    assert _mode(wal) == 0o644  # not ours to change until it is known to be an archive
    os.chmod(wal, 0o600)
    assert len(archiver.search(copy, "memorioso")) == 1


def test_a_permissive_wal_mode_copy_without_its_wal_is_refused(tmp_path, roots):
    from funes import cli

    copy, wal = _uncheckpointed_copy(tmp_path, roots, with_wal=False)
    for attempt in (lambda: archiver.search(copy, "x"), lambda: archiver.connect(copy), lambda: cli._connect_ro(copy)):
        with pytest.raises(archiver.ArchiveError, match="chmod 600"):
            attempt()
    assert not wal.exists() and not os.path.exists(f"{copy}-shm")
    assert _mode(copy) == 0o644


def test_a_permissive_foreign_database_in_rollback_mode_is_left_to_the_usual_refusal(tmp_path):
    db = tmp_path / "other.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE ledger (x)")
    conn.commit()
    conn.close()
    os.chmod(db, 0o644)
    with pytest.raises(archiver.ArchiveError, match="not a funes archive"):
        archiver.search(db, "x")
