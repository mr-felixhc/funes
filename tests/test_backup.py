"""Verified backups, and backups that stay pending until one succeeds.

Every failure test starts from one good copy with keep=1, the setting where a
bad run used to delete the only valid backup, and checks that the copy
survives byte for byte, that no temp file is left, and that the error surfaces.
"""

import fcntl
import gzip
import hashlib
import json
import os
import sqlite3
import sys

import pytest

from funes import archiver, cli
from funes.archiver import (
    BackupError,
    backup,
    backup_pending,
    connect,
    list_backups,
    sync,
)


def _session(root, session_id, text, ts="2026-06-01T10:00:00Z"):
    project = root / "-proj"
    project.mkdir(parents=True, exist_ok=True)
    line = {
        "type": "user",
        "uuid": f"u-{session_id}",
        "parentUuid": None,
        "timestamp": ts,
        "cwd": "/tmp/proj",
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }
    (project / f"{session_id}.jsonl").write_text(json.dumps(line) + "\n")


@pytest.fixture
def roots(tmp_path):
    roots = {"personal": tmp_path / "personal", "work": tmp_path / "work"}
    for root in roots.values():
        root.mkdir()
    return roots


@pytest.fixture
def archive(tmp_path, roots):
    db = tmp_path / "funes.db"
    _session(roots["personal"], "aaaa-0001", "funes el memorioso")
    sync(db, roots)
    return db


@pytest.fixture
def good(archive, tmp_path):
    """One verified copy in tmp_path/backups, and its bytes."""
    backup_dir = tmp_path / "backups"
    copy = backup(archive, backup_dir, keep=1)
    return backup_dir, copy, copy.read_bytes()


def _assert_untouched(backup_dir, copy, data):
    assert [c.path for c in list_backups(backup_dir)] == [copy]
    assert copy.read_bytes() == data
    assert not list(backup_dir.glob("*.tmp"))


def _generation(db):
    conn = sqlite3.connect(db)
    try:
        return int(conn.execute("SELECT value FROM meta WHERE key = 'generation'").fetchone()[0])
    finally:
        conn.close()


# --- a failure in any phase keeps the previous copy ---------------------------


def test_copy_restores_to_a_working_archive(good, tmp_path):
    _, copy, _ = good
    restored = tmp_path / "restored.db"
    restored.write_bytes(gzip.decompress(copy.read_bytes()))
    conn = sqlite3.connect(restored)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    hits = conn.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'memorioso'")
    assert hits.fetchone()[0] == 1
    assert oct(copy.stat().st_mode & 0o777) == "0o600"


def test_missing_source_is_refused_and_not_created(good, tmp_path):
    backup_dir, copy, data = good
    wrong = tmp_path / "typo.db"
    with pytest.raises(BackupError, match="no archive"):
        backup(wrong, backup_dir, keep=1)
    assert not wrong.exists()
    _assert_untouched(backup_dir, copy, data)


def test_a_database_that_is_not_funes_is_refused(good, tmp_path):
    backup_dir, copy, data = good
    other = tmp_path / "other.db"
    sqlite3.connect(other).close()  # empty SQLite file
    with pytest.raises(BackupError, match="not a funes archive"):
        backup(other, backup_dir, keep=1)
    _assert_untouched(backup_dir, copy, data)


def test_an_unmigrated_archive_is_refused(good, archive):
    backup_dir, copy, data = good
    conn = sqlite3.connect(archive)
    conn.execute("PRAGMA user_version = 6")
    conn.commit()
    conn.close()
    with pytest.raises(BackupError, match="run `funes sync` first"):
        backup(archive, backup_dir, keep=1)
    _assert_untouched(backup_dir, copy, data)


def test_keep_below_one_is_refused(good, archive):
    backup_dir, copy, data = good
    with pytest.raises(BackupError, match="keep"):
        backup(archive, backup_dir, keep=0)
    _assert_untouched(backup_dir, copy, data)


def test_interrupted_snapshot_keeps_the_previous_copy(good, archive, monkeypatch):
    backup_dir, copy, data = good
    real = archiver._private_temp

    def occupied(*args):
        path = real(*args)
        path.write_bytes(b"partial")  # VACUUM INTO refuses a non-empty target
        return path

    monkeypatch.setattr(archiver, "_private_temp", occupied)
    with pytest.raises(BackupError, match="snapshot"):
        backup(archive, backup_dir, keep=1)
    _assert_untouched(backup_dir, copy, data)


def test_interrupted_compression_keeps_the_previous_copy(good, archive, monkeypatch):
    backup_dir, copy, data = good

    class DiskFull(gzip.GzipFile):
        def write(self, chunk):
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(archiver.gzip, "GzipFile", DiskFull)
    with pytest.raises(OSError, match="No space left"):
        backup(archive, backup_dir, keep=1)
    _assert_untouched(backup_dir, copy, data)


def test_compressed_copy_that_differs_is_not_published(good, archive, monkeypatch):
    backup_dir, copy, data = good

    class Garbling(gzip.GzipFile):
        def write(self, chunk):
            return super().write(bytes(len(chunk)))

    monkeypatch.setattr(archiver.gzip, "GzipFile", Garbling)
    with pytest.raises(BackupError, match="does not decompress"):
        backup(archive, backup_dir, keep=1)
    _assert_untouched(backup_dir, copy, data)


def test_truncated_compressed_copy_is_not_published(good, archive, monkeypatch):
    backup_dir, copy, data = good

    class Cut(gzip.GzipFile):
        def close(self):
            out = self.fileobj
            super().close()
            out.truncate(out.tell() - 20)  # drop the trailer: an interrupted write

    monkeypatch.setattr(archiver.gzip, "GzipFile", Cut)
    with pytest.raises(BackupError, match="truncated"):
        backup(archive, backup_dir, keep=1)
    _assert_untouched(backup_dir, copy, data)


def _flip_byte(f):
    f.seek(40)
    byte = f.read(1)
    f.seek(40)
    f.write(bytes([byte[0] ^ 0xFF]))


@pytest.mark.parametrize("damage", [lambda f: f.truncate(8), _flip_byte], ids=["truncated", "same-size"])
def test_gzip_changed_after_verification_is_not_acknowledged(good, archive, monkeypatch, damage):
    """Only the bytes that were verified get a manifest."""
    backup_dir, copy, data = good
    real = archiver._publish

    def damage_then_publish(gz_tmp, dest, manifest):
        with open(gz_tmp, "r+b") as f:
            damage(f)
        real(gz_tmp, dest, manifest)

    monkeypatch.setattr(archiver, "_publish", damage_then_publish)
    with pytest.raises(BackupError, match="changed after verification"):
        backup(archive, backup_dir, keep=1)
    _assert_untouched(backup_dir, copy, data)
    assert len(list(backup_dir.glob("funes-*.db.gz"))) == 1


def test_corrupt_snapshot_fails_verification(good, archive, monkeypatch):
    backup_dir, copy, data = good
    real = archiver._verify_snapshot

    def corrupt_then_verify(raw, db_id):
        size = raw.stat().st_size
        with open(raw, "r+b") as f:
            f.seek(size // 2)
            f.write(b"\xff" * 4096)
        return real(raw, db_id)

    monkeypatch.setattr(archiver, "_verify_snapshot", corrupt_then_verify)
    with pytest.raises(BackupError):
        backup(archive, backup_dir, keep=1)
    _assert_untouched(backup_dir, copy, data)


def _fake_copy(backup_dir, db_id, stamp, data=b"payload", state="0" * 16):
    """A copy with a manifest that matches it, as another run would leave it."""
    path = backup_dir / f"funes-{db_id}-{stamp}-g1.db.gz"
    path.write_bytes(data)
    manifest = {"db_id": db_id, "generation": 1, "state": state, "size": len(data), "sha256": "0" * 64,
                "snapshot_sha256": "0" * 64}
    (backup_dir / (path.name + ".ok")).write_text(json.dumps(manifest))
    manifest_sha256 = hashlib.sha256((backup_dir / (path.name + ".ok")).read_bytes()).hexdigest()
    (backup_dir / (path.name + ".verified")).write_text(json.dumps(
        {"verified_at": "2026-12-28T00:00:00Z", "sha256": "0" * 64, "manifest_sha256": manifest_sha256}
    ))
    return path


def test_rotation_touches_only_this_archives_verified_copies(good, archive, tmp_path):
    backup_dir, copy, _ = good
    db_id = list_backups(backup_dir)[0].db_id
    foreign = _fake_copy(backup_dir, "f" * 32, "20300101T000000000000Z")
    same_prefix = _fake_copy(backup_dir, db_id[:12] + "0" * 20, "20300101T000000000001Z")
    assert same_prefix.name != copy.name
    legacy = backup_dir / "funes-20200101T000000Z.db.gz"
    legacy.write_bytes(b"old scheme")
    leftover = backup_dir / ".funes-20200102T000000Z.db"
    leftover.write_bytes(b"interrupted, old scheme")
    newer = backup(archive, backup_dir, keep=1)
    assert not copy.exists() and not (backup_dir / (copy.name + ".ok")).exists()
    for kept in (newer, foreign, same_prefix, legacy, leftover):
        assert kept.exists()
    assert [p.name for p in archiver.legacy_backups(backup_dir)] == sorted([legacy.name, leftover.name])


def test_clock_set_back_never_rotates_out_the_new_copy(good, archive):
    backup_dir, copy, _ = good
    db_id = list_backups(backup_dir)[0].db_id
    future = _fake_copy(backup_dir, db_id, "20991231T235959999999Z")
    newer = backup(archive, backup_dir, keep=1)
    assert newer.exists()
    assert not future.exists() and not copy.exists()


def test_files_without_a_valid_manifest_are_not_copies(good, archive):
    backup_dir, copy, _ = good
    db_id = list_backups(backup_dir)[0].db_id
    empty = backup_dir / f"funes-{db_id}-20991231T235959999999Z-g99.db.gz"
    empty.write_bytes(b"")
    assert [c.path for c in list_backups(backup_dir)] == [copy]
    newer = backup(archive, backup_dir, keep=1)
    assert empty.exists()  # never counted, never deleted
    assert [c.path for c in list_backups(backup_dir)] == [newer]


def test_truncated_published_copy_no_longer_counts(good, archive):
    backup_dir, copy, data = good
    copy.write_bytes(data[: len(data) // 2])
    assert list_backups(backup_dir) == []
    assert backup_pending(archive, backup_dir)


def test_malformed_meta_is_refused(good, archive):
    backup_dir, copy, data = good
    conn = sqlite3.connect(archive)
    conn.execute("UPDATE meta SET value = '*' WHERE key = 'db_id'")
    conn.commit()
    conn.close()
    with pytest.raises(BackupError, match="invalid meta"):
        backup(archive, backup_dir, keep=1)
    _assert_untouched(backup_dir, copy, data)


def test_leftover_temp_of_this_archive_is_cleaned(good, archive):
    backup_dir, _, _ = good
    db_id = list_backups(backup_dir)[0].db_id
    stale = backup_dir / f".funes-{db_id}-abandoned.db.tmp"
    stale.write_bytes(b"x" * 10)
    backup(archive, backup_dir, keep=1)
    assert not stale.exists()


def test_concurrent_backup_is_refused(good, archive):
    backup_dir, copy, data = good
    fd = os.open(backup_dir / ".funes-backup.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(BackupError, match="another backup"):
            backup(archive, backup_dir, keep=1)
    finally:
        os.close(fd)
    _assert_untouched(backup_dir, copy, data)


# --- pending until a backup succeeds -----------------------------------------


def test_generation_moves_with_changes_only(archive, roots):
    before = _generation(archive)
    sync(archive, roots)
    assert _generation(archive) == before
    _session(roots["personal"], "aaaa-0002", "otro recuerdo")
    sync(archive, roots)
    assert _generation(archive) > before


def test_pending_follows_the_newest_copy(good, archive, roots):
    backup_dir, _, _ = good
    assert not backup_pending(archive, backup_dir)
    _session(roots["personal"], "aaaa-0002", "otro recuerdo")
    sync(archive, roots)
    assert backup_pending(archive, backup_dir)


def test_change_after_the_snapshot_stays_pending(good, archive, roots, monkeypatch):
    backup_dir, _, _ = good
    _session(roots["personal"], "aaaa-0002", "otro recuerdo")
    sync(archive, roots)
    real = archiver._verify_snapshot

    def change_meanwhile(raw, db_id):
        _session(roots["personal"], "aaaa-0003", "llega durante el backup")
        sync(archive, roots)
        return real(raw, db_id)

    monkeypatch.setattr(archiver, "_verify_snapshot", change_meanwhile)
    backup(archive, backup_dir, keep=1)
    assert backup_pending(archive, backup_dir)


def test_migrated_archive_is_pending_even_with_old_copies(tmp_path, roots):
    db = tmp_path / "funes.db"
    _session(roots["personal"], "aaaa-0001", "funes el memorioso")
    sync(db, roots)
    conn = sqlite3.connect(db)
    for (trigger,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE '%_gen_%'"
    ).fetchall():
        conn.execute(f"DROP TRIGGER {trigger}")
    conn.execute("DROP TABLE meta")  # now the shape of a v6 archive
    conn.execute("PRAGMA user_version = 6")
    conn.commit()
    conn.close()
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    (backup_dir / "funes-20200101T000000Z.db.gz").write_bytes(b"old scheme")
    connect(db).close()  # migration to v7
    assert backup_pending(db, backup_dir)


def _run_cli(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["funes", *argv])
    try:
        cli.main()
    except SystemExit as exc:
        return exc.code or 0
    return 0


def test_failed_backup_is_retried_by_the_next_sync(tmp_path, roots, monkeypatch):
    """The pending sequence: commit, backup fails, destination fixed, sync with no new files."""
    db = tmp_path / "funes.db"
    blocker = tmp_path / "dest"
    blocker.write_text("a file where the backup directory should be")
    backup_dir = blocker / "funes"
    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.setenv("FUNES_PERSONAL_ROOT", str(roots["personal"]))
    monkeypatch.setenv("FUNES_WORK_ROOT", str(roots["work"]))
    monkeypatch.setenv("FUNES_BACKUP_DIR", str(backup_dir))
    _session(roots["personal"], "aaaa-0001", "funes el memorioso")

    assert _run_cli(monkeypatch, "sync") == 1
    assert _generation(db) >= 1  # the messages were committed

    blocker.unlink()
    assert _run_cli(monkeypatch, "sync") == 0  # no new files this time
    copies = list_backups(backup_dir)
    assert len(copies) == 1
    assert not backup_pending(db, backup_dir)

    assert _run_cli(monkeypatch, "sync") == 0
    assert list_backups(backup_dir) == copies  # nothing pending, no new copy


def test_snapshot_changed_after_verification_is_not_published(good, archive, monkeypatch):
    backup_dir, copy, data = good
    real = archiver._verify_snapshot

    def verify_then_truncate(raw, db_id):
        result = real(raw, db_id)
        with open(raw, "r+b") as f:
            f.truncate(0)
        return result

    monkeypatch.setattr(archiver, "_verify_snapshot", verify_then_truncate)
    with pytest.raises(BackupError, match="changed between verification and compression"):
        backup(archive, backup_dir, keep=1)
    _assert_untouched(backup_dir, copy, data)


def test_restored_archive_with_new_changes_is_pending(good, archive, roots, tmp_path):
    """A restore repeats generation numbers; the state token tells the histories apart."""
    backup_dir, copy, _ = good
    _session(roots["personal"], "aaaa-0002", "despues del backup")
    sync(archive, roots)
    backup(archive, backup_dir, keep=3)
    # restore the older copy, then a different change lands on it
    archive.write_bytes(gzip.decompress(copy.read_bytes()))
    for sidecar in ("-wal", "-shm"):
        archive.with_name(archive.name + sidecar).unlink(missing_ok=True)
    (roots["personal"] / "-proj" / "aaaa-0002.jsonl").unlink()
    _session(roots["personal"], "aaaa-0003", "otra historia")
    sync(archive, roots)
    # same generation number as the newest copy, different contents
    assert _generation(archive) == list_backups(backup_dir)[-1].generation
    assert backup_pending(archive, backup_dir)


def test_failed_directory_fsync_leaves_the_backup_pending(good, archive, roots, monkeypatch):
    backup_dir, copy, data = good
    _session(roots["personal"], "aaaa-0002", "otro recuerdo")
    sync(archive, roots)

    def fail(path):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(archiver, "_fsync_dir", fail)
    with pytest.raises(OSError, match="Input/output"):
        backup(archive, backup_dir, keep=1)
    monkeypatch.undo()
    _assert_untouched(backup_dir, copy, data)
    assert len(list(backup_dir.glob("funes-*.db.gz"))) == 1
    assert backup_pending(archive, backup_dir)


def test_failed_rotation_keeps_the_new_copy_and_succeeds(good, archive, monkeypatch, caplog):
    backup_dir, copy, _ = good
    real_unlink = type(copy).unlink

    def refuse_old(self, *args, **kwargs):
        if self == copy:
            raise PermissionError(13, "Permission denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(type(copy), "unlink", refuse_old)
    newer = backup(archive, backup_dir, keep=1)
    monkeypatch.undo()
    assert newer.exists() and copy.exists()
    assert "could not rotate out" in caplog.text


def test_backup_with_a_live_writer_and_uncheckpointed_wal(good, archive, roots, tmp_path):
    backup_dir, _, _ = good
    writer = connect(archive)
    try:
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        _session(roots["personal"], "aaaa-0002", "solo en el wal")
        sync(archive, roots)
        assert archive.with_name(archive.name + "-wal").stat().st_size > 0
        newer = backup(archive, backup_dir, keep=3)
    finally:
        writer.close()
    restored = tmp_path / "restored.db"
    restored.write_bytes(gzip.decompress(newer.read_bytes()))
    conn = sqlite3.connect(restored)
    hits = conn.execute("SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'wal'")
    assert hits.fetchone()[0] == 1
    conn.close()
    assert not backup_pending(archive, backup_dir)


def test_failed_rotation_listing_keeps_the_new_copy_and_succeeds(good, archive, monkeypatch, caplog):
    backup_dir, copy, _ = good

    def unreadable(*args, **kwargs):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(archiver, "list_backups", unreadable)
    newer = backup(archive, backup_dir, keep=1)
    monkeypatch.undo()
    assert newer.exists() and copy.exists()
    assert "could not list old backups" in caplog.text
    assert not backup_pending(archive, backup_dir)


def test_manifest_with_a_malformed_digest_does_not_count(good):
    backup_dir, copy, _ = good
    manifest_path = backup_dir / (copy.name + ".ok")
    manifest = json.loads(manifest_path.read_text())
    manifest["sha256"] = "x"
    manifest_path.write_text(json.dumps(manifest))
    assert list_backups(backup_dir) == []


def test_an_archive_missing_rejected_lines_is_refused(good, archive):
    backup_dir, copy, data = good
    conn = sqlite3.connect(archive)
    conn.execute("DROP TABLE rejected_lines")
    conn.commit()
    conn.close()
    with pytest.raises(BackupError, match="rejected_lines"):
        backup(archive, backup_dir, keep=1)
    _assert_untouched(backup_dir, copy, data)
