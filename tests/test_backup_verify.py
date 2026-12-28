"""Published copies are hashed again periodically.

A copy counts when its manifest is valid and its size matches, so a same-size
corruption still counts until something hashes the bytes. These tests flip one
byte of a copy and check that verification sets it aside without deleting it,
that the pending check then asks for a new copy, and that `funes sync` makes
one in the same run even with nothing new to ingest.
"""

import fcntl
import gzip
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from funes import archiver, cli
from funes.archiver import (
    VERIFY_EVERY,
    BackupError,
    archive_state,
    backup,
    backup_pending,
    bad_backups,
    last_verified,
    list_backups,
    restore,
    sync,
    verify_backups,
)

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)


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


def _run_cli(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["funes", *argv])
    try:
        cli.main()
    except SystemExit as exc:
        return exc.code or 0
    return 0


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
def backup_dir(tmp_path):
    return tmp_path / "backups"


@pytest.fixture
def cli_env(monkeypatch, archive, roots, backup_dir):
    monkeypatch.setenv("FUNES_DB", str(archive))
    monkeypatch.setenv("FUNES_PERSONAL_ROOT", str(roots["personal"]))
    monkeypatch.setenv("FUNES_WORK_ROOT", str(roots["work"]))
    monkeypatch.setenv("FUNES_BACKUP_DIR", str(backup_dir))


def _flip_one_byte(path):
    """Same size, different bytes: the corruption the size check cannot see."""
    with open(path, "r+b") as f:
        f.seek(os.path.getsize(path) // 2)
        byte = f.read(1)
        f.seek(-1, os.SEEK_CUR)
        f.write(bytes([byte[0] ^ 0xFF]))


def _db_id(archive):
    return archive_state(archive).db_id


def _set_verified_at(copy, when):
    record = json.loads(copy.with_name(copy.name + ".verified").read_text())
    record["verified_at"] = when.strftime("%Y-%m-%dT%H:%M:%SZ")
    copy.with_name(copy.name + ".verified").write_text(json.dumps(record))


def test_a_new_copy_is_recorded_as_verified(archive, backup_dir):
    copy = backup(archive, backup_dir)
    (published,) = list_backups(backup_dir)
    when = last_verified(copy, published.sha256)
    assert when is not None
    assert abs(datetime.now(timezone.utc) - when) < timedelta(minutes=1)


def test_flipped_byte_is_set_aside_and_the_backup_becomes_pending(archive, backup_dir):
    copy = backup(archive, backup_dir)
    assert not backup_pending(archive, backup_dir)
    _flip_one_byte(copy)
    assert list_backups(backup_dir)  # the size still matches: it still counts

    result = verify_backups(backup_dir, _db_id(archive))

    assert result.bad == [copy] and not result.matched
    assert copy.exists()  # nothing deleted
    assert copy.with_name(copy.name + ".ok.bad").exists()
    assert not copy.with_name(copy.name + ".ok").exists()
    assert not copy.with_name(copy.name + ".verified").exists()
    assert list_backups(backup_dir) == []
    assert bad_backups(backup_dir, _db_id(archive)) == [copy]
    assert backup_pending(archive, backup_dir)


def test_intact_copies_match_and_are_recorded(archive, backup_dir):
    copy = backup(archive, backup_dir)
    _set_verified_at(copy, NOW - timedelta(days=3))
    result = verify_backups(backup_dir, _db_id(archive), now=NOW)
    assert result.matched == [copy] and not result.bad
    assert last_verified(copy, list_backups(backup_dir)[0].sha256) == NOW


@pytest.mark.parametrize(
    ("age", "due"),
    [
        (timedelta(hours=1), False),
        (VERIFY_EVERY - timedelta(minutes=1), False),
        (VERIFY_EVERY, True),
        (timedelta(days=5), True),
        (-timedelta(hours=1), True),  # stamped in the future: a clock set back must not skip it forever
    ],
)
def test_only_copies_due_are_hashed(archive, backup_dir, monkeypatch, age, due):
    copy = backup(archive, backup_dir)
    _set_verified_at(copy, NOW - age)
    hashed = []
    real = archiver._gz_digests
    monkeypatch.setattr(archiver, "_gz_digests", lambda p, out=None: hashed.append(p) or real(p, out))

    result = verify_backups(backup_dir, _db_id(archive), due_after=VERIFY_EVERY, now=NOW)

    assert (hashed == [copy]) is due
    assert (result.skipped == [copy]) is not due


def test_a_copy_without_a_record_is_due(archive, backup_dir):
    copy = backup(archive, backup_dir)
    copy.with_name(copy.name + ".verified").unlink()
    result = verify_backups(backup_dir, _db_id(archive), due_after=VERIFY_EVERY, now=NOW)
    assert result.matched == [copy]


def test_a_record_for_other_bytes_does_not_count(archive, backup_dir):
    copy = backup(archive, backup_dir)
    record = copy.with_name(copy.name + ".verified")
    record.write_text(json.dumps({"verified_at": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"), "sha256": "0" * 64}))
    assert last_verified(copy, list_backups(backup_dir)[0].sha256) is None
    record.write_text("not json")
    assert last_verified(copy, list_backups(backup_dir)[0].sha256) is None


def test_an_unreadable_copy_is_reported_not_set_aside(archive, backup_dir, monkeypatch):
    copy = backup(archive, backup_dir)
    _set_verified_at(copy, NOW - timedelta(days=3))

    def eio(path):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(archiver, "_gz_digests", eio)
    result = verify_backups(backup_dir, _db_id(archive), due_after=VERIFY_EVERY, now=NOW)

    assert result.unreadable == [copy] and not result.bad
    assert list_backups(backup_dir)[0].path == copy  # still counts
    assert last_verified(copy, list_backups(backup_dir)[0].sha256) is None  # due again next run


def test_verification_waits_for_no_one_and_holds_the_lock(archive, backup_dir):
    backup(archive, backup_dir)
    fd = os.open(backup_dir / ".funes-backup.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BackupError, match="another backup is running"):
            verify_backups(backup_dir, _db_id(archive))
    finally:
        os.close(fd)


def test_only_this_archives_copies_are_verified(archive, backup_dir):
    copy = backup(archive, backup_dir)
    _flip_one_byte(copy)
    result = verify_backups(backup_dir, "f" * 32)
    assert not (result.matched or result.bad or result.unreadable)
    assert list_backups(backup_dir)  # untouched


def test_no_backup_directory_is_nothing_to_verify(archive, backup_dir):
    result = verify_backups(backup_dir, _db_id(archive))
    assert not (result.matched or result.bad or result.unreadable or result.skipped)
    assert not backup_dir.exists()


def test_rotation_removes_the_record_and_never_touches_a_bad_copy(archive, roots, backup_dir):
    bad = backup(archive, backup_dir, keep=1)
    _flip_one_byte(bad)
    verify_backups(backup_dir, _db_id(archive))
    first = backup(archive, backup_dir, keep=1)
    _session(roots["personal"], "aaaa-0002", "otra")
    sync(archive, roots)
    second = backup(archive, backup_dir, keep=1)

    assert [c.path for c in list_backups(backup_dir)] == [second]
    assert not first.exists() and not first.with_name(first.name + ".verified").exists()
    assert bad.exists() and bad_backups(backup_dir) == [bad]


# --- the CLI ---------------------------------------------------------------------


def test_done_when_sync_replaces_a_damaged_newest_copy_with_no_changes(cli_env, archive, backup_dir, monkeypatch):
    """Flip a byte of the newest copy, then sync with nothing new."""
    assert _run_cli(monkeypatch, "sync") == 0
    (copy,) = [c.path for c in list_backups(backup_dir)]
    _flip_one_byte(copy)
    _set_verified_at(copy, datetime.now(timezone.utc) - VERIFY_EVERY - timedelta(hours=1))

    assert _run_cli(monkeypatch, "sync") == 1  # the damage is reported...
    copies = list_backups(backup_dir)
    assert len(copies) == 1 and copies[0].path != copy  # ...and replaced in the same run
    assert not backup_pending(archive, backup_dir)
    assert bad_backups(backup_dir) == [copy]

    assert _run_cli(monkeypatch, "sync") == 0  # found once, not every run


def test_sync_does_not_rehash_a_copy_checked_recently(cli_env, backup_dir, monkeypatch):
    assert _run_cli(monkeypatch, "sync") == 0
    hashed = []
    real = archiver._gz_digests
    monkeypatch.setattr(archiver, "_gz_digests", lambda p, out=None: hashed.append(p) or real(p, out))
    assert _run_cli(monkeypatch, "sync") == 0
    assert hashed == []


def test_backup_verify_existing(cli_env, archive, backup_dir, monkeypatch, capsys):
    assert _run_cli(monkeypatch, "backup", "--verify-existing") == 0
    assert "no published copy" in capsys.readouterr().out

    copy = backup(archive, backup_dir)
    assert _run_cli(monkeypatch, "backup", "--verify-existing") == 0
    assert f"ok: {copy.name}" in capsys.readouterr().out

    _flip_one_byte(copy)
    assert _run_cli(monkeypatch, "backup", "--verify-existing") == 1
    assert f"BAD: {copy.name}" in capsys.readouterr().out
    assert list_backups(backup_dir) == []  # set aside; no new copy made by this command


def test_stats_shows_when_each_copy_was_checked_and_the_bad_ones(cli_env, archive, roots, backup_dir, monkeypatch, capsys):
    first = backup(archive, backup_dir)
    _session(roots["personal"], "aaaa-0002", "otra")
    sync(archive, roots)
    second = backup(archive, backup_dir)
    second.with_name(second.name + ".verified").unlink()
    capsys.readouterr()

    assert _run_cli(monkeypatch, "stats") == 0
    out = capsys.readouterr().out
    assert f"{first.name}" in out and "bytes checked 0.0 h ago" in out
    assert f"{second.name}" in out and "bytes not checked yet" in out

    _flip_one_byte(first)
    verify_backups(backup_dir, _db_id(archive))
    assert _run_cli(monkeypatch, "stats") == 0
    out = capsys.readouterr().out
    assert "1 copy(ies) failed verification" in out and first.name in out


def _changed(archive, roots, name):
    _session(roots["personal"], name, f"cambio {name}")
    sync(archive, roots)


def test_a_manifest_that_cannot_be_read_is_reported_not_skipped(cli_env, archive, backup_dir, monkeypatch, capsys):
    copy = backup(archive, backup_dir)
    _flip_one_byte(copy)
    _set_verified_at(copy, NOW - timedelta(days=3))
    real = archiver._load_manifest

    def eio_when_strict(gz, db_id, *, strict=False):
        if strict:
            raise OSError(5, "Input/output error")
        return real(gz, db_id, strict=strict)

    monkeypatch.setattr(archiver, "_load_manifest", eio_when_strict)
    assert _run_cli(monkeypatch, "backup", "--verify-existing") == 1
    assert f"UNREADABLE: {copy.name}" in capsys.readouterr().out
    assert _run_cli(monkeypatch, "sync") == 1


def test_a_failed_set_aside_stops_the_run_and_is_retried(cli_env, archive, roots, backup_dir, monkeypatch):
    """The mismatch is found but the rename fails: nothing may count it as freshly checked or rotate it."""
    monkeypatch.setenv("FUNES_BACKUP_KEEP", "1")
    copy = backup(archive, backup_dir, keep=1)  # fresh record
    _flip_one_byte(copy)
    _changed(archive, roots, "aaaa-0002")
    real_replace = os.replace

    def failing_replace(src, dst):
        if str(dst).endswith(".ok.bad"):
            raise OSError(5, "Input/output error")
        return real_replace(src, dst)

    monkeypatch.setattr(archiver.os, "replace", failing_replace)
    with pytest.raises(OSError):
        verify_backups(backup_dir, _db_id(archive))  # forced: the record was fresh
    assert not copy.with_name(copy.name + ".verified").exists()

    assert _run_cli(monkeypatch, "sync") == 1  # due now; the rename fails again
    assert copy.exists() and [c.path for c in list_backups(backup_dir)] == [copy]  # no backup, no rotation

    monkeypatch.setattr(archiver.os, "replace", real_replace)
    assert _run_cli(monkeypatch, "sync") == 1
    assert bad_backups(backup_dir) == [copy] and copy.exists()
    assert not backup_pending(archive, backup_dir)


def test_an_unreadable_copy_is_kept_out_of_rotation_and_retried(cli_env, archive, roots, backup_dir, monkeypatch):
    monkeypatch.setenv("FUNES_BACKUP_KEEP", "1")
    copy = backup(archive, backup_dir, keep=1)
    _set_verified_at(copy, NOW - timedelta(days=3))
    _changed(archive, roots, "aaaa-0002")
    real = archiver._gz_digests
    monkeypatch.setattr(archiver, "_gz_digests", lambda p, out=None: (_ for _ in ()).throw(OSError(5, "EIO")) if p == copy else real(p, out))

    assert _run_cli(monkeypatch, "sync") == 1
    assert copy.exists() and copy.with_name(copy.name + ".ok").exists()  # not rotated with keep=1
    assert len(list_backups(backup_dir)) == 2  # the new copy is published

    hashed = []
    monkeypatch.setattr(archiver, "_gz_digests", lambda p, out=None: hashed.append(p) or real(p, out))
    assert _run_cli(monkeypatch, "sync") == 0  # read fine this time
    assert copy in hashed  # retried even though a run happened in between


def test_no_new_copy_when_another_still_holds_the_state(cli_env, archive, backup_dir, monkeypatch):
    older = backup(archive, backup_dir)
    newer = backup(archive, backup_dir)  # same state, a manual second copy
    _flip_one_byte(newer)
    _set_verified_at(newer, NOW - timedelta(days=3))

    assert _run_cli(monkeypatch, "sync") == 1
    assert [c.path for c in list_backups(backup_dir)] == [older]
    assert bad_backups(backup_dir) == [newer]
    assert not backup_pending(archive, backup_dir)


def test_stats_does_not_show_a_negative_age(cli_env, archive, backup_dir, monkeypatch, capsys):
    copy = backup(archive, backup_dir)
    _set_verified_at(copy, datetime.now(timezone.utc) + timedelta(hours=2))
    assert _run_cli(monkeypatch, "stats") == 0
    out = capsys.readouterr().out
    assert "stamped in the future" in out and " -" not in out.split(copy.name, 2)[-1].split("\n")[0]


def test_the_set_aside_happens_even_if_the_record_cannot_be_removed(archive, roots, backup_dir, monkeypatch):
    copy = backup(archive, backup_dir, keep=1)
    _flip_one_byte(copy)
    real_unlink = Path.unlink

    def failing_unlink(self, missing_ok=False):
        if self.name.endswith(".verified"):
            raise OSError(5, "Input/output error")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    assert verify_backups(backup_dir, _db_id(archive)).bad == [copy]
    assert bad_backups(backup_dir) == [copy] and list_backups(backup_dir) == []

    _changed(archive, roots, "aaaa-0002")
    backup(archive, backup_dir, keep=1)
    assert copy.exists()  # set aside copies are never rotated


def test_a_plain_backup_never_rotates_a_copy_verification_flagged(archive, roots, backup_dir, monkeypatch):
    """The protection must hold across invocations, not only inside one sync."""
    unreadable = backup(archive, backup_dir, keep=3)
    _changed(archive, roots, "aaaa-0002")
    unsettable = backup(archive, backup_dir, keep=3)
    _flip_one_byte(unsettable)
    real_sha, real_replace = archiver._gz_digests, os.replace
    monkeypatch.setattr(archiver, "_gz_digests", lambda p, out=None: (_ for _ in ()).throw(OSError(5, "EIO")) if p == unreadable else real_sha(p, out))
    monkeypatch.setattr(
        archiver.os, "replace",
        lambda s, d: (_ for _ in ()).throw(OSError(5, "EIO")) if str(d).endswith(".ok.bad") else real_replace(s, d),
    )
    with pytest.raises(OSError):
        verify_backups(backup_dir, _db_id(archive))  # unreadable first (sorted by stamp), then the failed rename
    monkeypatch.setattr(archiver, "_gz_digests", real_sha)
    monkeypatch.setattr(archiver.os, "replace", real_replace)

    _changed(archive, roots, "aaaa-0003")
    newest = backup(archive, backup_dir, keep=1)

    assert unreadable.exists() and unsettable.exists() and newest.exists()


def test_verify_existing_refuses_a_backup_path_that_is_not_a_directory(cli_env, tmp_path, monkeypatch):
    not_a_dir = tmp_path / "a-file"
    not_a_dir.write_text("x")
    monkeypatch.setenv("FUNES_BACKUP_DIR", str(not_a_dir))
    assert _run_cli(monkeypatch, "backup", "--verify-existing") == 1


def test_a_flagged_copy_does_not_take_a_good_copys_rotation_slot(archive, roots, backup_dir, monkeypatch):
    a = backup(archive, backup_dir, keep=2)
    _changed(archive, roots, "aaaa-0002")
    b = backup(archive, backup_dir, keep=2)
    _flip_one_byte(b)
    real_replace = os.replace
    monkeypatch.setattr(
        archiver.os, "replace",
        lambda s, d: (_ for _ in ()).throw(OSError(5, "EIO")) if str(d).endswith(".ok.bad") else real_replace(s, d),
    )
    with pytest.raises(OSError):
        verify_backups(backup_dir, _db_id(archive))
    monkeypatch.setattr(archiver.os, "replace", real_replace)

    _changed(archive, roots, "aaaa-0003")
    c = backup(archive, backup_dir, keep=2)
    assert a.exists() and b.exists() and c.exists()  # b is kept outside the budget, a keeps its slot

    verify_backups(backup_dir, _db_id(archive))  # the set-aside works this time
    assert [x.path for x in list_backups(backup_dir)] == [a, c]
    assert bad_backups(backup_dir) == [b]


def test_sync_replaces_in_the_same_run_when_only_the_record_cleanup_fails(cli_env, archive, backup_dir, monkeypatch):
    assert _run_cli(monkeypatch, "sync") == 0
    (copy,) = [c.path for c in list_backups(backup_dir)]
    _flip_one_byte(copy)
    _set_verified_at(copy, datetime.now(timezone.utc) - VERIFY_EVERY - timedelta(hours=1))
    real_unlink = Path.unlink

    def failing_unlink(self, missing_ok=False):
        if self.name.endswith(".verified"):
            raise OSError(5, "Input/output error")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    assert _run_cli(monkeypatch, "sync") == 1
    assert bad_backups(backup_dir) == [copy]
    assert len(list_backups(backup_dir)) == 1 and not backup_pending(archive, backup_dir)


# --- a manifest that no longer matches its copy --------------------------------


def _truncate(path):
    with open(path, "r+b") as f:
        f.truncate(os.path.getsize(path) // 2)


def test_a_truncated_copy_is_set_aside_not_skipped(archive, backup_dir):
    copy = backup(archive, backup_dir)
    _truncate(copy)
    result = verify_backups(backup_dir, _db_id(archive))
    assert result.bad == [copy] and not result.matched
    assert copy.exists()
    assert copy.with_name(copy.name + ".ok.bad").exists()
    assert bad_backups(backup_dir, _db_id(archive)) == [copy]
    assert backup_pending(archive, backup_dir)


def test_verify_existing_reports_a_truncated_copy_and_exits_1(monkeypatch, cli_env, archive, backup_dir, capsys):
    copy = backup(archive, backup_dir)
    _truncate(copy)
    assert _run_cli(monkeypatch, "backup", "--verify-existing") == 1
    out = capsys.readouterr().out
    assert f"BAD: {copy.name}" in out
    assert "no published copy" not in out


def test_a_manifest_whose_generation_differs_from_the_file_name_does_not_count(archive, backup_dir):
    copy = backup(archive, backup_dir)
    manifest_path = copy.with_name(copy.name + ".ok")
    manifest = json.loads(manifest_path.read_text())
    manifest["generation"] += 1
    manifest_path.write_text(json.dumps(manifest))
    assert list_backups(backup_dir) == []
    assert backup_pending(archive, backup_dir)
    result = verify_backups(backup_dir, _db_id(archive))
    assert result.bad == [copy]


def test_a_manifest_that_is_not_json_is_set_aside(archive, backup_dir):
    copy = backup(archive, backup_dir)
    copy.with_name(copy.name + ".ok").write_text("{not json")
    result = verify_backups(backup_dir, _db_id(archive))
    assert result.bad == [copy]
    assert copy.exists()


def test_a_copy_without_a_manifest_is_still_not_a_published_copy(archive, backup_dir):
    copy = backup(archive, backup_dir)
    copy.with_name(copy.name + ".ok").unlink()
    result = verify_backups(backup_dir, _db_id(archive))
    assert not (result.bad or result.matched or result.unreadable)


def _other_generation(copy):
    manifest_path = copy.with_name(copy.name + ".ok")
    manifest = json.loads(manifest_path.read_text())
    manifest["generation"] += 1
    manifest_path.write_text(json.dumps(manifest))


def _unparsable(copy):
    copy.with_name(copy.name + ".ok").write_text("{not json")


@pytest.mark.parametrize("damage", [_flip_one_byte, _truncate, _other_generation, _unparsable])
@pytest.mark.parametrize("failing", ["rename", "fsync"])
def test_a_failed_set_aside_stops_before_any_backup(cli_env, archive, roots, backup_dir, monkeypatch, damage, failing):
    """However the copy failed, a set-aside that fails stops the sync before backup and rotation."""
    monkeypatch.setenv("FUNES_BACKUP_KEEP", "1")
    copy = backup(archive, backup_dir, keep=1)
    _set_verified_at(copy, datetime.now(timezone.utc) - timedelta(days=2))  # due
    damage(copy)
    _changed(archive, roots, "aaaa-0002")
    if failing == "rename":
        real_replace = os.replace

        def failing_replace(src, dst):
            if str(dst).endswith(".ok.bad"):
                raise OSError(5, "Input/output error")
            return real_replace(src, dst)

        monkeypatch.setattr(archiver.os, "replace", failing_replace)
    else:
        def failing_fsync(path):
            raise OSError(5, "Input/output error")

        monkeypatch.setattr(archiver, "_fsync_dir", failing_fsync)

    assert _run_cli(monkeypatch, "sync") == 1
    assert copy.exists()
    assert sorted(p.name for p in backup_dir.glob("*.db.gz")) == [copy.name]  # no new copy, none rotated


def test_a_copy_that_would_not_restore_is_set_aside(archive, backup_dir, tmp_path):
    """The .gz is intact but its manifest's snapshot digest is wrong: restore would refuse it."""
    copy = backup(archive, backup_dir)
    manifest_path = copy.with_name(copy.name + ".ok")
    manifest = json.loads(manifest_path.read_text())
    digest = manifest["snapshot_sha256"]
    manifest["snapshot_sha256"] = ("0" if digest[0] != "0" else "1") + digest[1:]
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(BackupError):
        restore(copy, tmp_path / "out", live_db=archive)
    result = verify_backups(backup_dir, _db_id(archive), due_after=timedelta(hours=24))
    assert result.bad == [copy] and result.matched == []
    assert list_backups(backup_dir) == []  # stops counting: the next sync makes a new copy


def test_a_manifest_rewritten_after_its_check_is_due_again(archive, backup_dir):
    copy = backup(archive, backup_dir)
    sha256 = list_backups(backup_dir)[0].sha256
    assert last_verified(copy, sha256) is not None
    manifest_path = copy.with_name(copy.name + ".ok")
    manifest_path.write_text(json.dumps(json.loads(manifest_path.read_text()), indent=1))
    assert last_verified(copy, sha256) is None


def test_a_record_from_before_manifest_binding_is_due(archive, backup_dir):
    copy = backup(archive, backup_dir)
    sha256 = list_backups(backup_dir)[0].sha256
    record = copy.with_name(copy.name + ".verified")
    record.write_text(json.dumps({"verified_at": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"), "sha256": sha256}))
    assert last_verified(copy, sha256) is None


@pytest.mark.parametrize("field, value", [("state", "f" * 16), ("generation", None)])
def test_a_manifest_that_misstates_the_snapshot_is_set_aside(archive, backup_dir, tmp_path, field, value):
    """Both hashes still match, but restore would refuse the copy: it must not count."""
    copy = backup(archive, backup_dir)
    manifest_path = copy.with_name(copy.name + ".ok")
    manifest = json.loads(manifest_path.read_text())
    if field == "generation":
        # keep the file name consistent, so only the snapshot can tell
        value = manifest["generation"] + 1
        renamed = copy.with_name(copy.name.replace(f"-g{manifest['generation']}.", f"-g{value}."))
        copy.rename(renamed)
        manifest_path.unlink()
        copy, manifest_path = renamed, renamed.with_name(renamed.name + ".ok")
    manifest[field] = value
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(BackupError):
        restore(copy, tmp_path / "out", live_db=archive)
    result = verify_backups(backup_dir, _db_id(archive), due_after=timedelta(hours=24))
    assert result.bad == [copy] and result.matched == []


def test_a_checked_copy_is_not_unpacked_again(archive, backup_dir, monkeypatch):
    copy = backup(archive, backup_dir)
    _set_verified_at(copy, NOW - timedelta(days=3))
    unpacked = []
    real = archiver._verify_snapshot
    monkeypatch.setattr(archiver, "_verify_snapshot", lambda p, d: unpacked.append(p) or real(p, d))
    result = verify_backups(backup_dir, _db_id(archive), due_after=timedelta(hours=24), now=NOW)
    assert result.matched == [copy] and unpacked == []  # hashes only: its manifest was proven at publish
    assert not list(backup_dir.glob(".funes-*.tmp"))


def test_inflating_a_copy_needs_bounded_memory(tmp_path):
    import tracemalloc

    copy = tmp_path / "zeros.gz"
    with gzip.open(copy, "wb") as f:
        for _ in range(32):
            f.write(bytes(1 << 20))
    tracemalloc.start()
    try:
        size, _gz, raw = archiver._gz_digests(copy)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert raw == hashlib.sha256(bytes(32 << 20)).hexdigest()
    assert peak < 8 << 20  # was about 80 MB with unbounded decompress


def _repack(copy, payload: bytes):
    """Replace ``copy`` by a gzip of ``payload`` and make its manifest's digests match it."""
    with gzip.open(copy, "wb") as f:
        f.write(payload)
    manifest_path = copy.with_name(copy.name + ".ok")
    manifest = json.loads(manifest_path.read_text())
    data = copy.read_bytes()
    manifest.update(size=len(data), sha256=hashlib.sha256(data).hexdigest(),
                    snapshot_sha256=hashlib.sha256(payload).hexdigest())
    manifest_path.write_text(json.dumps(manifest))


def test_a_snapshot_sqlite_cannot_read_is_set_aside(archive, backup_dir, tmp_path):
    copy = backup(archive, backup_dir)
    _repack(copy, b"not a database at all, but the digests match")
    with pytest.raises(BackupError):
        restore(copy, tmp_path / "out", live_db=archive)
    result = verify_backups(backup_dir, _db_id(archive), due_after=timedelta(hours=24))
    assert result.bad == [copy] and result.matched == []


def test_a_snapshot_of_another_schema_is_not_certified(archive, backup_dir, tmp_path):
    copy = backup(archive, backup_dir)
    raw = tmp_path / "old.db"
    with gzip.open(copy, "rb") as f:
        raw.write_bytes(f.read())
    conn = sqlite3.connect(raw)
    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    conn.close()
    _repack(copy, raw.read_bytes())
    result = verify_backups(backup_dir, _db_id(archive), due_after=timedelta(hours=24))
    assert result.bad == [copy] and result.matched == []


def _sqlite_error(cls, message, code):
    exc = cls(message)
    exc.sqlite_errorcode = code
    return exc


@pytest.mark.parametrize("where, code, outcome", [
    ("connect", 14, "unreadable"),        # SQLITE_CANTOPEN
    ("connect", 10 | (13 << 8), "unreadable"),  # an extended SQLITE_IOERR code
    ("meta", 10, "unreadable"),
    ("meta", 11, "bad"),                   # SQLITE_CORRUPT: the file is wrong, not unread
])
def test_sqlite_failures_while_checking_a_snapshot(archive, backup_dir, monkeypatch, where, code, outcome):
    copy = backup(archive, backup_dir)
    db_id = _db_id(archive)
    copy.with_name(copy.name + ".verified").unlink()  # due a full check
    error = _sqlite_error(sqlite3.OperationalError if code != 11 else sqlite3.DatabaseError, "simulated", code)
    if where == "connect":
        real_connect = sqlite3.connect

        def connect(target, *args, **kwargs):
            if ".funes-" in str(target):  # the unpacked snapshot, not the archive
                raise error
            return real_connect(target, *args, **kwargs)

        monkeypatch.setattr(archiver.sqlite3, "connect", connect)
    else:
        def archive_state(conn, label):
            raise error

        monkeypatch.setattr(archiver, "_archive_state", archive_state)
    result = verify_backups(backup_dir, db_id)
    if outcome == "unreadable":
        assert result.unreadable == [copy] and result.bad == [] and result.matched == []
        assert not copy.with_name(copy.name + ".verified").exists()  # due again next run
    else:
        assert result.bad == [copy] and result.unreadable == []


def test_the_integer_limit_follows_the_interpreter():
    before = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(640)  # as PYTHONINTMAXSTRDIGITS=640 would
    try:
        assert archiver._parse_record(b'{"uuid": ' + b"9" * 1000 + b"}") == (None, "unsupported-field")
        assert archiver._parse_record(b'{"uuid": 12}')[1] is None
    finally:
        sys.set_int_max_str_digits(before)
