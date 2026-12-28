"""``funes restore``: a verified copy into a new directory, never over anything.

Every refusal checks that nothing is left in the destination: no ``funes.db``
and no temp file.
"""

import gzip
import hashlib
import json
import os
import sqlite3
import stat

import pytest

from funes import archiver, cli


def _session(root, session_id, text):
    project = root / "-proj"
    project.mkdir(parents=True, exist_ok=True)
    line = {
        "type": "user",
        "timestamp": "2026-06-01T10:00:00Z",
        "cwd": "/tmp/proj",
        "message": {"role": "user", "content": text},
    }
    (project / f"{session_id}.jsonl").write_text(json.dumps(line) + "\n")


@pytest.fixture
def copy(tmp_path):
    roots = {"personal": tmp_path / "personal"}
    roots["personal"].mkdir()
    _session(roots["personal"], "aaaa-0001", "funes el memorioso")
    db = tmp_path / "funes.db"
    archiver.sync(db, roots)
    return archiver.backup(db, tmp_path / "backups", keep=3)


def _manifest(copy):
    return json.loads(archiver._manifest_path(copy).read_text())


def _rewrite(copy, snapshot: bytes, **overrides):
    """Replace the copy with a gzip of ``snapshot`` and a manifest that matches it."""
    copy.write_bytes(gzip.compress(snapshot))
    manifest = _manifest(copy)
    manifest.update(size=copy.stat().st_size, sha256=hashlib.sha256(copy.read_bytes()).hexdigest())
    manifest.update(overrides)
    archiver._manifest_path(copy).write_text(json.dumps(manifest))


def _left(dest):
    return sorted(p.name for p in dest.iterdir()) if dest.exists() else []


def test_restore_writes_a_verified_private_archive(copy, tmp_path):
    dest = tmp_path / "restored"

    target = archiver.restore(copy, dest, live_db=tmp_path / "funes.db")

    assert target == dest / "funes.db"
    assert _left(dest) == ["funes.db"], "no temp file left behind"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(dest.stat().st_mode) == 0o700
    assert archiver.archive_state(target).state == _manifest(copy)["state"]
    assert [h.session_id for h in archiver.search(target, "memorioso")] == ["aaaa-0001"]


@pytest.mark.parametrize("name", ["funes.db", "funes.db-wal", "funes.db-shm", "funes.db-journal"])
def test_restore_never_replaces_an_archive_or_its_sidecars(copy, tmp_path, name):
    dest = tmp_path / "restored"
    dest.mkdir()
    (dest / name).write_bytes(b"keep me")

    with pytest.raises(archiver.BackupError, match="already exists"):
        archiver.restore(copy, dest, live_db=tmp_path / "funes.db")

    assert _left(dest) == [name]
    assert (dest / name).read_bytes() == b"keep me"


def test_a_copy_without_its_manifest_is_refused(copy, tmp_path):
    archiver._manifest_path(copy).unlink()
    with pytest.raises(archiver.BackupError, match="no valid manifest"):
        archiver.restore(copy, tmp_path / "restored", live_db=tmp_path / "funes.db")
    assert _left(tmp_path / "restored") == []


def test_a_copy_whose_bytes_changed_is_refused(copy, tmp_path):
    data = bytearray(copy.read_bytes())
    data[len(data) // 2] ^= 0xFF  # same size: only the digest tells
    copy.write_bytes(bytes(data))
    with pytest.raises(archiver.BackupError, match="sha256"):
        archiver.restore(copy, tmp_path / "restored", live_db=tmp_path / "funes.db")
    assert _left(tmp_path / "restored") == []


def test_a_copy_that_is_not_the_verified_snapshot_is_refused(copy, tmp_path):
    """A gzip and manifest that agree with each other but not with what the backup verified."""
    _rewrite(copy, gzip.decompress(copy.read_bytes()) + b"\0" * 4096)
    with pytest.raises(archiver.BackupError, match="does not decompress to the snapshot"):
        archiver.restore(copy, tmp_path / "restored", live_db=tmp_path / "funes.db")
    assert _left(tmp_path / "restored") == []


def test_a_copy_from_another_schema_version_is_refused(copy, tmp_path):
    raw = tmp_path / "raw.db"
    raw.write_bytes(gzip.decompress(copy.read_bytes()))
    conn = sqlite3.connect(raw)
    conn.execute(f"PRAGMA user_version = {archiver._SCHEMA_VERSION - 1}")
    conn.commit()
    conn.close()
    snapshot = raw.read_bytes()
    _rewrite(copy, snapshot, snapshot_sha256=hashlib.sha256(snapshot).hexdigest())

    with pytest.raises(archiver.BackupError, match="funes version that made it"):
        archiver.restore(copy, tmp_path / "restored", live_db=tmp_path / "funes.db")
    assert _left(tmp_path / "restored") == []


def test_a_name_that_is_not_a_backup_is_refused(tmp_path):
    other = tmp_path / "funes.db.gz"
    other.write_bytes(gzip.compress(b"x"))
    with pytest.raises(archiver.BackupError, match="not a funes backup name"):
        archiver.restore(other, tmp_path / "restored", live_db=tmp_path / "funes.db")


def test_cli_restore_reports_and_exits_nonzero_on_failure(copy, tmp_path, monkeypatch, capsys):
    dest = tmp_path / "restored dir"
    monkeypatch.setenv("FUNES_DB", str(tmp_path / "funes.db"))
    monkeypatch.setattr("sys.argv", ["funes", "restore", str(copy), str(dest)])
    cli.main()
    out = capsys.readouterr().out
    assert f"restored and verified: {dest / 'funes.db'}" in out
    assert f"The archive at {tmp_path / 'funes.db'} was not touched" in out
    assert f"FUNES_DB='{dest / 'funes.db'}' uv run --project " in out, "the check names the copy, quoted"
    assert " funes stats" in out
    assert "keep them until step 4 holds" not in out
    assert "Keep the old archive and its -wal/-shm" in out and "nothing you need" in out

    with pytest.raises(SystemExit) as exc:
        cli.main()  # the same destination again
    assert exc.value.code == 1


def test_restore_does_not_read_the_live_archive_settings(copy, tmp_path, monkeypatch):
    """FUNES_DB names the live archive; restore must neither open nor create it."""
    live = tmp_path / "live" / "funes.db"
    monkeypatch.setenv("FUNES_DB", str(live))
    archiver.restore(copy, tmp_path / "restored", live_db=tmp_path / "funes.db")
    assert not live.parent.exists()
    assert os.listdir(tmp_path / "restored") == ["funes.db"]


def test_a_manifest_that_records_another_state_is_refused(copy, tmp_path):
    _rewrite(copy, gzip.decompress(copy.read_bytes()), state="0" * 16)
    with pytest.raises(archiver.BackupError, match="another state"):
        archiver.restore(copy, tmp_path / "restored", live_db=tmp_path / "funes.db")
    assert _left(tmp_path / "restored") == []


@pytest.mark.parametrize("digest", ["omitted", None])
def test_a_manifest_without_the_snapshot_digest_is_refused(copy, tmp_path, digest):
    manifest = _manifest(copy)
    if digest == "omitted":
        del manifest["snapshot_sha256"]
    else:
        manifest["snapshot_sha256"] = digest
    archiver._manifest_path(copy).write_text(json.dumps(manifest))
    with pytest.raises(archiver.BackupError, match="no valid manifest"):
        archiver.restore(copy, tmp_path / "restored", live_db=tmp_path / "funes.db")
    assert _left(tmp_path / "restored") == []


def test_a_temp_file_changed_after_its_checks_is_not_published(copy, tmp_path, monkeypatch):
    verify = archiver._verify_snapshot

    def verify_then_tamper(raw, db_id):
        state = verify(raw, db_id)
        conn = sqlite3.connect(raw)
        conn.execute("UPDATE messages SET text = 'rewritten'")
        conn.commit()
        conn.close()
        return state

    monkeypatch.setattr(archiver, "_verify_snapshot", verify_then_tamper)
    with pytest.raises(archiver.BackupError, match="changed after it was verified"):
        archiver.restore(copy, tmp_path / "restored", live_db=tmp_path / "funes.db")
    assert _left(tmp_path / "restored") == []


@pytest.mark.parametrize("via_symlink", [False, True])
def test_the_live_archive_path_is_refused_even_when_it_is_missing(copy, tmp_path, via_symlink):
    live_dir = tmp_path / "data"
    live_dir.mkdir()
    live = live_dir / "funes.db"  # moved aside: the name is free, but it is still the live path
    dest = live_dir
    if via_symlink:
        dest = tmp_path / "alias"
        dest.symlink_to(live_dir)
    with pytest.raises(archiver.BackupError, match="holds the live archive"):
        archiver.restore(copy, dest, live_db=live)
    assert _left(live_dir) == []


def test_cli_restore_refuses_the_configured_live_path(copy, tmp_path, monkeypatch):
    live = tmp_path / "data" / "funes.db"
    monkeypatch.setenv("FUNES_DB", str(live))
    monkeypatch.setattr("sys.argv", ["funes", "restore", str(copy), str(live.parent)])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    assert not live.exists()


def test_cli_restore_without_funes_db_refuses_the_default_path(copy, tmp_path, monkeypatch):
    """Without FUNES_DB the XDG default is the live archive."""
    monkeypatch.delenv("FUNES_DB", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    dest = tmp_path / "xdg" / "funes"
    monkeypatch.setattr("sys.argv", ["funes", "restore", str(copy), str(dest)])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    assert not (dest / "funes.db").exists()


def test_a_published_restore_whose_directory_cannot_be_synced_says_it_was_written(copy, tmp_path, monkeypatch):
    def fail(path):
        raise OSError("fsync failed")

    monkeypatch.setattr(archiver, "_fsync_dir", fail)
    with pytest.raises(archiver.BackupError, match="was written and verified"):
        archiver.restore(copy, tmp_path / "restored", live_db=tmp_path / "funes.db")
    assert _left(tmp_path / "restored") == ["funes.db"], "the copy is there; the message must not say otherwise"


@pytest.mark.parametrize("dest", ["data/funes.db", "data/funes.db/sub"], ids=["the-file-name", "beneath-it"])
def test_a_destination_at_or_under_the_live_path_is_refused(copy, tmp_path, dest):
    """Recovering a deleted archive, the user may name the file itself: no directory may take its place."""
    live = tmp_path / "data" / "funes.db"
    (tmp_path / "data").mkdir()
    with pytest.raises(archiver.BackupError, match="holds the live archive"):
        archiver.restore(copy, tmp_path / dest, live_db=live)
    assert not live.exists()


def test_restore_needs_the_live_path():
    with pytest.raises(TypeError):
        archiver.restore("x", "y")  # the live path is a required keyword


def _strip_digest(copy):
    manifest = _manifest(copy)
    del manifest["snapshot_sha256"]
    archiver._manifest_path(copy).write_text(json.dumps(manifest))


def test_a_copy_restore_would_refuse_does_not_satisfy_the_pending_check(copy, tmp_path):
    db = tmp_path / "funes.db"
    assert not archiver.backup_pending(db, copy.parent)
    _strip_digest(copy)
    assert archiver.backup_pending(db, copy.parent)


def test_a_copy_restore_would_refuse_does_not_take_a_retention_slot(copy, tmp_path):
    db, roots = tmp_path / "funes.db", {"personal": tmp_path / "personal"}
    _session(roots["personal"], "aaaa-0002", "second")
    archiver.sync(db, roots)
    unprovable = archiver.backup(db, copy.parent, keep=3)
    _strip_digest(unprovable)
    _session(roots["personal"], "aaaa-0003", "third")
    archiver.sync(db, roots)

    newest = archiver.backup(db, copy.parent, keep=2)

    assert [c.path for c in archiver.list_backups(copy.parent)] == [copy, newest]
    assert unprovable.exists(), "never counted, never rotated: left for the user to inspect"


def test_a_dotdot_destination_is_judged_where_it_writes(copy, tmp_path):
    """Through a missing directory, "missing/../restored" must still see restored's WAL."""
    dest = tmp_path / "restored"
    dest.mkdir()
    (dest / "funes.db-wal").write_bytes(b"keep me")
    with pytest.raises(archiver.BackupError, match="already exists"):
        archiver.restore(copy, tmp_path / "missing" / ".." / "restored", live_db=tmp_path / "funes.db")
    assert _left(dest) == ["funes.db-wal"]
    assert not (tmp_path / "missing").exists()


def test_a_dotdot_destination_cannot_turn_the_live_path_into_a_directory(copy, tmp_path):
    live = tmp_path / "data" / "funes.db"  # moved aside
    (tmp_path / "data").mkdir()
    target = archiver.restore(copy, live / ".." / ".." / "restored", live_db=live)
    assert target == tmp_path / "restored" / "funes.db"
    assert not live.exists(), "no directory was created where the live archive goes"


def test_the_cli_names_a_runnable_check_when_the_directory_sync_fails(copy, tmp_path, monkeypatch, caplog):
    def fail(path):
        raise OSError("fsync failed")

    monkeypatch.setattr(archiver, "_fsync_dir", fail)
    monkeypatch.setenv("FUNES_DB", str(tmp_path / "funes.db"))
    monkeypatch.setattr("sys.argv", ["funes", "restore", str(copy), str(tmp_path / "restored")])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    assert "was written and verified" in caplog.text and "uv run --project " in caplog.text
