"""Defects found by a hands-on test of the CLI."""

import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from funes import archiver, cli
from funes.archiver import (
    ArchiveError,
    recall,
    search,
    search_memories,
    sync,
    sync_curated,
)

REPO = Path(__file__).resolve().parent.parent


def _session(root, slug, session_id, *texts, cwd="/tmp/p"):
    project = root / slug
    project.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps({"type": "user", "timestamp": f"2026-06-01T10:00:0{i}Z", "cwd": cwd,
                    "message": {"role": "user", "content": text}})
        for i, text in enumerate(texts)
    ]
    (project / f"{session_id}.jsonl").write_text("\n".join(lines) + "\n")


@pytest.fixture
def archive(tmp_path):
    root = tmp_path / "projects"
    _session(root, "-shop", "aaaa1111", "borges labyrinth")
    _session(root, "-shop", "aaaa2222", "borges mirror")
    _session(root, "-x_y", "bbbb3333", "borges library")
    db = tmp_path / "funes.db"
    sync(db, {"personal": root})
    return db, root


def _run(monkeypatch, *argv):
    monkeypatch.setattr("sys.argv", ["funes", *argv])
    cli.main()


# --- the wrong file is reported, not dumped as a traceback or described as an archive ---

def _not_funes(tmp_path, kind):
    path = tmp_path / kind
    if kind == "other.db":
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE notes (x)")
        conn.commit()
        conn.close()
    elif kind == "garbage.db":
        path.write_bytes(b"not sqlite at all" * 100)
    else:
        path.mkdir()
    return path


@pytest.mark.parametrize("command", [["stats"], ["schema"], ["sql", "SELECT 1"]])
@pytest.mark.parametrize("kind", ["other.db", "garbage.db", "a-directory"])
def test_a_file_that_is_not_an_archive_is_named_as_such(tmp_path, monkeypatch, command, kind):
    monkeypatch.setenv("FUNES_DB", str(_not_funes(tmp_path, kind)))
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, *command)
    message = str(exc.value.code)
    expected = "is not a file, so not an archive" if kind == "a-directory" else "funes archive"
    assert expected in message, message


# --- FUNES_BACKUP_KEEP ---

@pytest.mark.parametrize("value", ["abc", "0", "-1", "2.5", "²", "9" * 5000])
def test_a_bad_keep_fails_before_the_sync_does_any_work(tmp_path, monkeypatch, value):
    root = tmp_path / "projects"
    _session(root, "-p", "s1", "hello")
    db = tmp_path / "funes.db"
    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.setenv("FUNES_PERSONAL_ROOT", str(root))
    monkeypatch.setenv("FUNES_BACKUP_DIR", str(tmp_path / "bk"))
    monkeypatch.setenv("FUNES_BACKUP_KEEP", value)
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, "sync")
    assert "FUNES_BACKUP_KEEP" in str(exc.value.code)
    assert not db.exists()


# --- recall --session ---

def test_an_ambiguous_session_prefix_is_refused(archive):
    db, _ = archive
    with pytest.raises(ArchiveError, match="matches several sessions"):
        recall(db, "borges", session="aaaa")
    with pytest.raises(ArchiveError, match="needs the start"):
        recall(db, "borges", session="")


def test_a_unique_prefix_drills_into_that_session_only(archive):
    db, _ = archive
    found = recall(db, "borges", session="aaaa2")
    assert [r.session_id for r in found] == ["aaaa2222"]
    assert recall(db, "borges", session="zzzz") == []


def test_an_exact_quarantine_id_wins_over_its_later_copies(tmp_path):
    root = tmp_path / "projects"
    db = tmp_path / "funes.db"
    path = root / "-p" / "s1.jsonl"
    for text in ("first version", "second version", "third version"):
        _session(root, "-p", "s1", text)
        sync(db, {"personal": root})
        path.write_text("")  # truncated: the archived version goes to quarantine next sync
        sync(db, {"personal": root})
    first = recall(db, "version", session="_quarantine/replaced/s1")
    assert [r.session_id for r in first] == ["_quarantine/replaced/s1"]


def test_the_quarantine_warning_names_the_id_to_read(tmp_path, caplog):
    root = tmp_path / "projects"
    db = tmp_path / "funes.db"
    _session(root, "-p", "s1", "kept text")
    sync(db, {"personal": root})
    (root / "-p" / "s1.jsonl").write_text("")
    with caplog.at_level(logging.WARNING):
        sync(db, {"personal": root})
    assert "_quarantine/replaced/s1" in caplog.text and "--session" in caplog.text


# --- --project is a substring, not a LIKE pattern ---

def test_underscore_and_percent_in_project_are_literal(archive):
    db, _ = archive
    assert {h.session_id for h in search(db, "borges", project="_")} == {"bbbb3333"}
    assert search(db, "borges", project="%") == []
    assert {r.session_id for r in recall(db, "borges", project="x_y")} == {"bbbb3333"}


# --- output ---

def test_usage_keys_are_not_cut(tmp_path, monkeypatch, capsys):
    root = tmp_path / "projects"
    long_a = "-home-someone-projects-" + "a" * 30 + "-one"
    long_b = "-home-someone-projects-" + "a" * 30 + "-two"
    for slug in (long_a, long_b):
        d = root / slug
        d.mkdir(parents=True)
        (d / f"{slug[-3:]}.jsonl").write_text(json.dumps({
            "type": "assistant", "timestamp": "2026-06-01T10:00:00Z", "cwd": "/p",
            "message": {"id": slug, "role": "assistant", "model": "m", "content": [{"type": "text", "text": "x"}],
                        "usage": {"input_tokens": 1, "output_tokens": 1}},
        }) + "\n")
    db = tmp_path / "funes.db"
    sync(db, {"personal": root})
    monkeypatch.setenv("FUNES_DB", str(db))
    _run(monkeypatch, "usage", "--by", "project")
    out = capsys.readouterr().out
    assert long_a in out and long_b in out


def test_mem_history_says_which_version_is_current(tmp_path, monkeypatch, capsys):
    projects = tmp_path / "home" / ".claude" / "projects"
    note = projects / "-p" / "memory" / "n.md"
    note.parent.mkdir(parents=True)
    db = tmp_path / "funes.db"
    roots = {"personal": projects}
    sync(db, roots)
    note.write_text("---\nname: n\n---\nzebra first\n")
    sync_curated(db, roots)
    note.write_text("---\nname: n\n---\nzebra second\n")
    sync_curated(db, roots)
    hits = search_memories(db, "zebra", history=True)
    assert {(h.version, h.current) for h in hits} == {(1, False), (2, True)}
    monkeypatch.setenv("FUNES_DB", str(db))
    _run(monkeypatch, "mem", "zebra", "--history")
    out = capsys.readouterr().out
    assert "v2" in out and " current" in out and "superseded or deleted" in out and "file: " in out


def test_a_named_root_that_does_not_exist_warns(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("FUNES_DB", str(tmp_path / "funes.db"))
    monkeypatch.setenv("FUNES_PERSONAL_ROOT", str(tmp_path / "typo"))
    monkeypatch.setenv("FUNES_WORK_ROOT", str(tmp_path / "also-missing"))
    monkeypatch.setenv("FUNES_BACKUP_DIR", str(tmp_path / "bk"))
    with caplog.at_level(logging.WARNING):
        _run(monkeypatch, "sync")
    assert "FUNES_PERSONAL_ROOT=" in caplog.text and "does not exist" in caplog.text


def test_an_unmounted_disk_is_not_described_as_a_backup_being_made(monkeypatch, caplog, tmp_path):
    monkeypatch.delenv("FUNES_BACKUP_DIR", raising=False)
    monkeypatch.setenv("FUNES_BACKUP_MOUNT", str(tmp_path / "disk"))
    with caplog.at_level(logging.WARNING):
        archiver.resolve_backup_dir()
    assert "is not mounted; backups go to" in caplog.text and "same disk" not in caplog.text


def test_output_cut_short_by_a_pipe_ends_without_a_traceback(archive, tmp_path):
    db, _ = archive
    script = (
        "import sys; from funes import cli; sys.argv = ['funes', 'sql', "
        "'WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c LIMIT 200000) SELECT x FROM c']; "
        "cli.main()"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={"FUNES_DB": str(db), "PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    proc.stdout.readline()
    proc.stdout.close()  # what `head -1` does
    err = proc.stderr.read().decode()
    proc.wait()
    assert "Traceback" not in err


# --- install.sh ---

@pytest.fixture
def sandbox(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copy(REPO / "install.sh", repo)
    shutil.copytree(REPO / "systemd", repo / "systemd")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool, body in (("uv", "exit 0"), ("systemctl", "exit 0")):
        (bin_dir / tool).write_text(f"#!/bin/sh\n{body}\n")
        (bin_dir / tool).chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    return repo, home, {"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin"}


def _install(repo, env, *args):
    return subprocess.run(["bash", str(repo / "install.sh"), *args], env=env, capture_output=True, text=True)


@pytest.mark.parametrize("value", ["abc", "0", "00"])
def test_install_refuses_a_bad_keep(sandbox, value):
    repo, home, env = sandbox
    done = _install(repo, {**env, "FUNES_BACKUP_KEEP": value})
    assert done.returncode == 1 and "FUNES_BACKUP_KEEP" in done.stderr
    assert not (home / ".config").exists()


def test_install_refuses_extra_arguments(sandbox):
    repo, _, env = sandbox
    assert _install(repo, env, "--dry-run", "extra").returncode == 2


def test_reinstalling_without_a_setting_the_unit_had_warns(sandbox):
    repo, home, env = sandbox
    assert _install(repo, {**env, "FUNES_BACKUP_MOUNT": "/media/me/disk"}).returncode == 0
    again = _install(repo, env, "--dry-run")
    assert again.returncode == 0
    assert "installed unit sets FUNES_BACKUP_MOUNT" in again.stderr
    assert ".previous" not in again.stderr, "a dry run copies nothing; point at the unit itself"
    kept = _install(repo, {**env, "FUNES_BACKUP_MOUNT": "/media/me/disk"}, "--dry-run")
    assert "warning" not in kept.stderr


def test_one_id_in_both_profiles_needs_a_source(tmp_path):
    personal, work = tmp_path / "p", tmp_path / "w"
    _session(personal, "-a", "abcd1234", "delta here")
    _session(work, "-a", "abcd1234", "delta there")
    db = tmp_path / "funes.db"
    sync(db, {"personal": personal, "work": work})
    with pytest.raises(ArchiveError, match="add --source"):
        recall(db, "delta", session="abcd")
    found = recall(db, "delta", session="abcd", source="work")
    assert [(r.session_id, r.source) for r in found] == [("abcd1234", "work")]


def test_the_session_prefix_is_resolved_within_the_project(tmp_path):
    root = tmp_path / "projects"
    _session(root, "-shop", "aaa", "gamma one")
    _session(root, "-bank", "aaa1", "gamma two")
    db = tmp_path / "funes.db"
    sync(db, {"personal": root})
    assert [r.session_id for r in recall(db, "gamma", session="aa", project="bank")] == ["aaa1"]
    assert [r.session_id for r in recall(db, "gamma", session="aaa", project="bank")] == ["aaa1"]


def test_an_empty_session_prefix_is_refused_even_with_one_session(tmp_path):
    root = tmp_path / "projects"
    _session(root, "-p", "only", "epsilon")
    db = tmp_path / "funes.db"
    sync(db, {"personal": root})
    with pytest.raises(ArchiveError, match="needs the start"):
        recall(db, "epsilon", session="")


def test_tables_named_like_ours_are_not_enough(tmp_path, monkeypatch):
    path = tmp_path / "lookalike.db"
    conn = sqlite3.connect(path)
    conn.executescript("CREATE TABLE sessions (id TEXT); CREATE TABLE messages (body TEXT);")
    conn.close()
    monkeypatch.setenv("FUNES_DB", str(path))
    for command in (["schema"], ["sql", "SELECT * FROM messages"], ["stats"]):
        with pytest.raises(SystemExit) as exc:
            _run(monkeypatch, *command)
        assert "not a funes archive" in str(exc.value.code), command


def test_stats_reports_unreadable_metadata_instead_of_no_backup(archive, monkeypatch):
    db, _ = archive
    conn = sqlite3.connect(db)
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('db_id', CAST(X'ff' AS TEXT))")
    conn.commit()
    conn.close()
    monkeypatch.setenv("FUNES_DB", str(db))
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, "stats")
    assert "could not be read" in str(exc.value.code)


def test_a_rewrite_of_an_unterminated_record_still_names_its_copy(tmp_path, caplog):
    """The archived file ended without a newline (a provisional record): another branch."""
    root = tmp_path / "projects"
    db = tmp_path / "funes.db"
    path = root / "-p" / "s1.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"type": "user", "cwd": "/p",
                                "message": {"role": "user", "content": "the archived text"}}))
    sync(db, {"personal": root})
    path.write_text(json.dumps({"type": "user", "cwd": "/p", "message": {"role": "user", "content": "new"}}) + "\n")
    with caplog.at_level(logging.WARNING):
        sync(db, {"personal": root})
    assert "_quarantine/replaced/s1" in caplog.text
    assert [r.session_id for r in recall(db, "archived", session="_quarantine/replaced/s1")] == [
        "_quarantine/replaced/s1"
    ]


def test_a_copy_rolled_back_with_its_file_is_not_announced(tmp_path, caplog, monkeypatch):
    root = tmp_path / "projects"
    db = tmp_path / "funes.db"
    _session(root, "-p", "s1", "the archived text")
    sync(db, {"personal": root})
    path = root / "-p" / "s1.jsonl"
    path.write_text(json.dumps({"type": "user", "uuid": "u-new", "cwd": "/p",
                                "message": {"role": "user", "content": "new"}}) + "\n")

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("simulated failure while writing the new rows")

    monkeypatch.setattr(archiver, "_parse_line", fail)
    with caplog.at_level(logging.WARNING):
        stats = sync(db, {"personal": root})
    assert stats.failed_files == 1  # the replacement rolled back, copy included
    assert "kept as" not in caplog.text
    assert recall(db, "archived", session="_quarantine/replaced/s1") == []


@pytest.mark.parametrize("line", [
    "Environment=FUNES_DB=/a",
    "Environment='FUNES_DB=/a b/db'",
    "Environment = FUNES_DB=/a",
    "Environment=FUNES_BACKUP_KEEP=3 \\\n    FUNES_DB=/a",
    'Environment="FUNES_BACKUP_KEEP=5" "FUNES_DB=/a"',
    'Environment="FUNES_DB=/a"',  # last line, no newline
])
def test_reinstall_sees_every_environment_form(sandbox, line):
    repo, home, env = sandbox
    unit = home / ".config/systemd/user/funes.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("[Service]\n" + line)
    done = _install(repo, env, "--dry-run")
    assert "installed unit sets FUNES_DB" in done.stderr


def test_help_cut_short_by_a_pipe_ends_quietly(tmp_path):
    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; from funes import cli; sys.argv = ['funes', '--help']; cli.main()"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )
    proc.stdout.close()  # `| head -n 0`
    err = proc.stderr.read().decode()
    proc.wait()
    assert "BrokenPipe" not in err and "Traceback" not in err


def test_a_bad_query_is_reported_even_for_an_unknown_session(archive):
    db, _ = archive
    with pytest.raises(ValueError, match="invalid FTS5 query"):
        recall(db, "redis AND", session="missing")


@pytest.mark.parametrize("table, from_version", [("meta", 7), ("memories", 4)])
def test_stats_calls_a_table_missing_at_its_version_damage(archive, monkeypatch, table, from_version):
    db, _ = archive
    conn = sqlite3.connect(db)
    conn.execute(f"DROP TABLE {table}")
    conn.commit()
    conn.close()
    monkeypatch.setenv("FUNES_DB", str(db))
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, "stats")
    assert "could not be read" in str(exc.value.code)


@pytest.mark.parametrize("analyze", [False, True])
def test_a_bad_query_is_reported_for_an_unknown_session_whatever_the_plan(archive, analyze):
    db, _ = archive
    if analyze:
        conn = sqlite3.connect(db)
        conn.execute("ANALYZE")
        conn.commit()
        conn.close()
    with pytest.raises(ValueError, match="invalid FTS5 query"):
        recall(db, "redis AND", session="missing")


def test_a_bad_query_is_reported_on_an_empty_archive(tmp_path):
    db = tmp_path / "funes.db"
    sync(db, {"personal": tmp_path / "none"})
    with pytest.raises(ValueError, match="invalid FTS5 query"):
        recall(db, "redis AND", session="missing")


def test_an_unreadable_archive_path_is_an_error_not_a_traceback(tmp_path, monkeypatch):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        monkeypatch.setenv("FUNES_DB", str(locked / "funes.db"))
        for command in (["stats"], ["schema"], ["sql", "SELECT 1"]):
            with pytest.raises(SystemExit) as exc:
                _run(monkeypatch, *command)
            assert isinstance(exc.value.code, str) and "cannot open" in exc.value.code, command
            assert "sync" not in exc.value.code, "a permission problem is not a missing archive"
    finally:
        locked.chmod(0o700)


def test_the_quarantine_command_names_the_source(tmp_path, caplog):
    root = tmp_path / "projects"
    db = tmp_path / "funes.db"
    _session(root, "-p", "s1", "the archived text")
    sync(db, {"work": root})
    (root / "-p" / "s1.jsonl").write_text("")
    with caplog.at_level(logging.WARNING):
        sync(db, {"work": root})
    assert "--session _quarantine/replaced/s1 --source work" in caplog.text


def test_stats_sees_a_missing_fallback_dir_on_the_archive_disk(archive, monkeypatch, capsys, tmp_path):
    db, _ = archive
    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.setenv("FUNES_BACKUP_DIR", str(tmp_path / "not-yet" / "funes"))
    _run(monkeypatch, "stats")
    assert "same mount as the db" in capsys.readouterr().out


def test_a_real_reinstall_keeps_the_previous_unit_it_warns_about(sandbox):
    repo, home, env = sandbox
    assert _install(repo, {**env, "FUNES_BACKUP_MOUNT": "/media/me/disk"}).returncode == 0
    again = _install(repo, env)
    assert again.returncode == 0 and "funes.service.previous" in again.stderr
    previous = home / ".config/systemd/user/funes.service.previous"
    assert 'FUNES_BACKUP_MOUNT=/media/me/disk' in previous.read_text()
    assert "FUNES_BACKUP_MOUNT" not in (home / ".config/systemd/user/funes.service").read_text()


@pytest.mark.parametrize("where", ["parent", "dir"])
def test_stats_says_backup_status_is_unknown_for_an_unreadable_backup_dir(archive, monkeypatch, capsys, tmp_path, where):
    db, _ = archive
    locked = tmp_path / "locked"
    target = locked / "funes" if where == "parent" else locked
    locked.mkdir()
    locked.chmod(0)
    try:
        monkeypatch.setenv("FUNES_DB", str(db))
        monkeypatch.setenv("FUNES_BACKUP_DIR", str(target))
        _run(monkeypatch, "stats")
    finally:
        locked.chmod(0o700)
    out = capsys.readouterr().out
    assert "personal: 3 sessions" in out, "the archive summary is still printed"
    assert "status unknown" in out and "no verified copy" not in out


def test_stats_says_unknown_when_listing_the_backup_dir_fails(archive, monkeypatch, capsys, tmp_path):
    db, _ = archive
    (tmp_path / "bk").mkdir()
    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.setenv("FUNES_BACKUP_DIR", str(tmp_path / "bk"))
    real = Path.iterdir

    def eio(self):
        if self == tmp_path / "bk":
            raise OSError(5, "Input/output error")
        return real(self)

    monkeypatch.setattr(Path, "iterdir", eio)
    monkeypatch.setattr(os, "listdir", lambda p: (_ for _ in ()).throw(OSError(5, "Input/output error")))
    _run(monkeypatch, "stats")
    out = capsys.readouterr().out
    assert "status unknown" in out and "Input/output error" in out


def test_stats_says_unknown_for_an_unreadable_manifest(archive, monkeypatch, capsys, tmp_path):
    db, _ = archive
    bk = tmp_path / "bk"
    archiver.backup(db, bk, keep=3)
    (manifest,) = bk.glob("*.ok")
    manifest.chmod(0)
    try:
        monkeypatch.setenv("FUNES_DB", str(db))
        monkeypatch.setenv("FUNES_BACKUP_DIR", str(bk))
        _run(monkeypatch, "stats")
    finally:
        manifest.chmod(0o600)
    out = capsys.readouterr().out
    assert "status unknown" in out and "no verified copy" not in out


@pytest.mark.parametrize("fails", ["manifest read", "copy stat"])
def test_stats_says_unknown_when_a_backup_file_cannot_be_read(archive, monkeypatch, capsys, tmp_path, fails):
    db, _ = archive
    bk = tmp_path / "bk"
    archiver.backup(db, bk, keep=3)
    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.setenv("FUNES_BACKUP_DIR", str(bk))
    if fails == "manifest read":
        real = Path.read_bytes

        def eio(self, *a, **k):
            if self.suffix == ".ok":
                raise OSError(5, "Input/output error")
            return real(self, *a, **k)

        monkeypatch.setattr(Path, "read_bytes", eio)
    else:
        real_stat = Path.stat

        def eio_stat(self, *a, **k):
            if self.name.endswith(".db.gz"):
                raise OSError(5, "Input/output error")
            return real_stat(self, *a, **k)

        monkeypatch.setattr(Path, "stat", eio_stat)
    _run(monkeypatch, "stats")
    out = capsys.readouterr().out
    assert "status unknown" in out and "no verified copy" not in out


@pytest.mark.parametrize("bad", [
    {"uuid": {}},
    {"uuid": "u1", "parentUuid": ["a"]},
    {"uuid": "u1", "timestamp": {"t": 1}},
    {"uuid": "u1", "message": {"role": {"r": 1}, "content": "x"}},
    {"uuid": 2**70},
])
def test_a_record_with_an_unstorable_field_is_rejected_not_fatal(tmp_path, bad):
    root = tmp_path / "projects"
    db = tmp_path / "funes.db"
    path = root / "-p" / "s1.jsonl"
    path.parent.mkdir(parents=True)
    good = {"type": "user", "uuid": "u2", "cwd": "/p", "message": {"role": "user", "content": "neighbour kept"}}
    path.write_text(json.dumps(bad) + "\n" + json.dumps(good) + "\n")
    stats = sync(db, {"personal": root})
    assert (stats.failed_files, stats.bad_lines) == (0, 1)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT reason FROM rejected_lines").fetchall() == [("unsupported-field",)]
    assert conn.execute("SELECT text FROM messages").fetchall() == [("neighbour kept",)]
    conn.close()
    assert sync(db, {"personal": root}).unchanged == 1  # and the next sync agrees with it


def test_an_unterminated_record_with_an_unstorable_field_is_kept_and_replaced(tmp_path):
    root = tmp_path / "projects"
    db = tmp_path / "funes.db"
    path = root / "-p" / "s1.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"uuid": "u1", "message": {"role": "user", "content": "first"}}\n{"uuid":{}}')
    stats = sync(db, {"personal": root})
    assert (stats.failed_files, stats.bad_lines) == (0, 1)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT reason FROM rejected_lines").fetchall() == [("unsupported-field",)]
    conn.close()
    with path.open("ab") as f:  # the writer finishes the line and adds another
        f.write(b'\n{"uuid": "u3", "message": {"role": "user", "content": "third"}}\n')
    sync(db, {"personal": root})
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT seq, reason FROM rejected_lines").fetchall() == [(1, "unsupported-field")]
    assert conn.execute("SELECT seq, text FROM messages ORDER BY seq").fetchall() == [(0, "first"), (2, "third")]
    conn.close()


@pytest.mark.parametrize("line", [
    b'{"uuid": "\\ud800"}',
    b'{"uuid": "u1", "message": {"role": "user", "content": "lone \\udfff here"}}',
    b'{"uuid": "u1", "\\ud83d": "key"}',
    b'{"uuid": "u1", "message": {"model": "\\ud800", "model": "m", "role": "assistant"}}',
])
def test_a_lone_surrogate_is_a_rejected_line_not_a_failed_file(tmp_path, line):
    root = tmp_path / "projects"
    db = tmp_path / "funes.db"
    path = root / "-p" / "s1.jsonl"
    path.parent.mkdir(parents=True)
    good = b'{"uuid": "u2", "message": {"role": "user", "content": "neighbour \\ud83d\\ude00 kept"}}'
    path.write_bytes(line + b"\n" + good + b"\n")
    stats = sync(db, {"personal": root})
    assert (stats.failed_files, stats.bad_lines) == (0, 1)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT text FROM messages").fetchall() == [("neighbour \U0001f600 kept",)]
    conn.close()


@pytest.mark.parametrize("terminated", [True, False])
def test_a_too_long_integer_is_a_rejected_line_terminated_or_not(tmp_path, terminated):
    root = tmp_path / "projects"
    db = tmp_path / "funes.db"
    path = root / "-p" / "s1.jsonl"
    path.parent.mkdir(parents=True)
    good = b'{"uuid": "u1", "message": {"role": "user", "content": "first"}}\n'
    huge = b'{"uuid": ' + b"9" * 4301 + b"}"
    path.write_bytes(good + huge + (b"\n" if terminated else b""))
    stats = sync(db, {"personal": root})
    assert (stats.failed_files, stats.bad_lines) == (0, 1)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT reason FROM rejected_lines").fetchall() == [("unsupported-field",)]
    conn.close()


def test_usage_survives_a_model_name_with_a_lone_surrogate_already_archived(tmp_path):
    root = tmp_path / "projects"
    db = tmp_path / "funes.db"
    path = root / "-p" / "s1.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"uuid": "u1", "type": "assistant", "timestamp": "2026-06-09T10:00:00Z", '
                     b'"message": {"id": "msg1", "role": "assistant", "model": "m", '
                     b'"usage": {"input_tokens": 3, "output_tokens": 1}}}\n')
    sync(db, {"personal": root})
    conn = sqlite3.connect(db)
    # what an older funes kept: the model only lives in raw JSON, so nothing rejected it
    conn.execute("UPDATE messages SET raw = replace(raw, \'\"model\": \"m\"\', \'\"model\": \"\\ud800\"\')")
    conn.commit()
    conn.close()
    rows = archiver.usage(db, by="model")
    assert len(rows) == 1 and rows[0].input == 3


@pytest.mark.parametrize("inner, kept", [(b'"\\ud800"', False), (b'"\\ud83d\\ude00"', True)])
def test_deeply_nested_json_is_checked_without_failing_the_file(tmp_path, inner, kept):
    root = tmp_path / "projects"
    db = tmp_path / "funes.db"
    path = root / "-p" / "s1.jsonl"
    path.parent.mkdir(parents=True)
    deep = b'{"uuid": "deep", "x":' + b'{"x":' * 5000 + inner + b"}" * 5000 + b"}"
    first = b'{"uuid": "u1", "message": {"role": "user", "content": "before"}}'
    last = b'{"uuid": "u3", "message": {"role": "user", "content": "after", "nested": [["\\ud800"]]}}'
    path.write_bytes(first + b"\n" + deep + b"\n" + last + b"\n")
    stats = sync(db, {"personal": root})
    assert stats.failed_files == 0
    conn = sqlite3.connect(db)
    uuids = [r[0] for r in conn.execute("SELECT uuid FROM messages ORDER BY seq")]
    conn.close()
    # a lone surrogate inside nested arrays is caught too
    assert uuids == (["u1", "deep"] if kept else ["u1"])
    assert stats.bad_lines == (1 if kept else 2)
