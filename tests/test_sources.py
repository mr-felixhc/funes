"""``FUNES_SOURCES``: one archive per profile reads only that profile."""

import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from funes import archiver, cli
from funes.archiver import search_memories

REPO = Path(__file__).resolve().parent.parent


def _session(projects, session_id, text):
    project = projects / "-proj"
    project.mkdir(parents=True, exist_ok=True)
    line = {
        "type": "user",
        "uuid": f"u-{session_id}",
        "parentUuid": None,
        "timestamp": "2026-06-01T10:00:00Z",
        "cwd": "/tmp/proj",
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }
    (project / f"{session_id}.jsonl").write_text(json.dumps(line) + "\n")
    memory = project / "memory"
    memory.mkdir(exist_ok=True)
    (memory / f"{session_id}.md").write_text(f"---\nname: {session_id}\n---\n{text}\n")
    decisions = projects.parent / "decisions" / "infra"
    decisions.mkdir(parents=True, exist_ok=True)
    (decisions / f"{session_id}.md").write_text(text + "\n")


@pytest.fixture
def env(tmp_path, monkeypatch):
    personal = tmp_path / "p" / ".claude" / "projects"
    work = tmp_path / "w" / ".claude-work" / "projects"
    _session(personal, "pppp-0001", "personal words")
    _session(work, "wwww-0001", "work words")
    db = tmp_path / "funes.db"
    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.setenv("FUNES_PERSONAL_ROOT", str(personal))
    monkeypatch.setenv("FUNES_WORK_ROOT", str(work))
    monkeypatch.setenv("FUNES_BACKUP_DIR", str(tmp_path / "backups"))
    return db


def _sync(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["funes", "sync"])
    try:
        cli.main()
    except SystemExit as exc:
        return exc.code or 0
    return 0


def _sources_in(db):
    conn = sqlite3.connect(db)
    try:
        sessions = {row[0] for row in conn.execute("SELECT DISTINCT source FROM sessions")}
        notes = {row[0] for row in conn.execute("SELECT DISTINCT source FROM memories")}
    finally:
        conn.close()
    return sessions, notes


def test_both_profiles_by_default(env, monkeypatch):
    monkeypatch.delenv("FUNES_SOURCES", raising=False)
    assert _sync(monkeypatch) == 0
    assert _sources_in(env) == ({"personal", "work"}, {"personal", "work"})


@pytest.mark.parametrize(("value", "kept"), [("personal", "personal"), (" work ", "work"), ("work,work", "work")])
def test_a_profile_left_out_is_not_read_at_all(env, monkeypatch, value, kept):
    monkeypatch.setenv("FUNES_SOURCES", value)
    assert _sync(monkeypatch) == 0
    assert _sources_in(env) == ({kept}, {kept})


BAD = ["personl", "personal,team", ",", "personal,", "personal;work", "work\u00a0", "work\x1c", "\x0bwork"]
GOOD = {"personal": ("personal",), " work\t": ("work",), "work, personal": ("work", "personal"), "work,work": ("work",)}


@pytest.mark.parametrize("value", BAD)
def test_a_bad_value_stops_before_any_work(env, monkeypatch, value):
    monkeypatch.setenv("FUNES_SOURCES", value)
    code = _sync(monkeypatch)
    assert isinstance(code, str) and "FUNES_SOURCES" in code
    assert not env.exists()


# --- install.sh ---


@pytest.fixture
def sandbox(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copy(REPO / "install.sh", repo)
    shutil.copytree(REPO / "systemd", repo / "systemd")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("uv", "systemctl"):
        (bin_dir / tool).write_text("#!/bin/sh\nexit 0\n")
        (bin_dir / tool).chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    return repo, home, {"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin"}


def _install(repo, env, *args):
    return subprocess.run(["bash", str(repo / "install.sh"), *args], env=env, capture_output=True, text=True)


def test_install_carries_the_setting_into_the_unit(sandbox):
    repo, home, env = sandbox
    done = _install(repo, {**env, "FUNES_SOURCES": "personal"})
    assert done.returncode == 0, done.stderr
    unit = (home / ".config" / "systemd" / "user" / "funes.service").read_text()
    assert "FUNES_SOURCES=personal" in unit


@pytest.mark.parametrize("value", ["team", "personal,", "personal work"])
def test_install_refuses_a_bad_value(sandbox, value):
    repo, home, env = sandbox
    done = _install(repo, {**env, "FUNES_SOURCES": value})
    assert done.returncode == 1 and "FUNES_SOURCES" in done.stderr
    assert not (home / ".config").exists()


@pytest.mark.parametrize("value", BAD)
def test_install_and_the_cli_refuse_the_same_values(sandbox, monkeypatch, value):
    repo, _, env = sandbox
    assert _install(repo, {**env, "FUNES_SOURCES": value}, "--dry-run").returncode == 1
    monkeypatch.setenv("FUNES_SOURCES", value)
    with pytest.raises(SystemExit):
        cli._sources()


@pytest.mark.parametrize(("value", "names"), list(GOOD.items()))
def test_install_and_the_cli_accept_the_same_values(sandbox, monkeypatch, value, names):
    repo, _, env = sandbox
    assert _install(repo, {**env, "FUNES_SOURCES": value}, "--dry-run").returncode == 0
    monkeypatch.setenv("FUNES_SOURCES", value)
    assert cli._sources() == names


def test_reinstalling_without_the_restriction_is_refused(sandbox):
    repo, home, env = sandbox
    assert _install(repo, {**env, "FUNES_SOURCES": "personal"}).returncode == 0
    unit = home / ".config" / "systemd" / "user" / "funes.service"
    before = unit.read_text()
    done = _install(repo, env)
    assert done.returncode == 1 and "FUNES_SOURCES" in done.stderr
    assert unit.read_text() == before
    assert _install(repo, {**env, "FUNES_SOURCES": "personal,work"}).returncode == 0


def test_install_refuses_an_uppercase_name_even_with_nocasematch_inherited(sandbox):
    repo, _, env = sandbox
    done = _install(repo, {**env, "FUNES_SOURCES": "WORK", "BASHOPTS": "nocasematch"}, "--dry-run")
    assert done.returncode == 1 and "FUNES_SOURCES" in done.stderr


def test_reinstall_stops_when_the_installed_unit_cannot_be_checked(sandbox, tmp_path):
    repo, home, env = sandbox
    assert _install(repo, {**env, "FUNES_SOURCES": "personal"}).returncode == 0
    unit = home / ".config" / "systemd" / "user" / "funes.service"
    before = unit.read_text()
    fake = tmp_path / "bin" / "grep"
    fake.write_text("#!/bin/sh\nexit 2\n")
    fake.chmod(0o755)
    done = _install(repo, env)
    assert done.returncode == 1 and "could not read" in done.stderr
    assert unit.read_text() == before


def _shared_profile(tmp_path, monkeypatch, sources):
    profile = tmp_path / ".claude"
    (profile / "projects").mkdir(parents=True)
    (profile / "work-projects").mkdir()
    monkeypatch.setenv("FUNES_PERSONAL_ROOT", str(profile / "projects"))
    monkeypatch.setenv("FUNES_WORK_ROOT", str(profile / "work-projects"))
    monkeypatch.setenv("FUNES_SOURCES", sources)
    monkeypatch.setenv("FUNES_DB", str(tmp_path / "funes.db"))
    monkeypatch.setenv("FUNES_BACKUP_DIR", str(tmp_path / "bk"))
    return profile


def _decision(profile):
    note = profile / "decisions" / "infra" / "personal-note.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("# personal only\n")


@pytest.mark.parametrize("sources", ["work", "personal,work"])
def test_a_decisions_folder_two_roots_share_is_not_read(tmp_path, monkeypatch, caplog, sources):
    profile = _shared_profile(tmp_path, monkeypatch, sources)
    _decision(profile)
    monkeypatch.setattr(sys, "argv", ["funes", "sync"])
    with caplog.at_level("WARNING"):
        cli.main()
    assert "decisions/ is not read" in caplog.text
    assert search_memories(tmp_path / "funes.db", "personal") == []


def test_a_shared_decisions_folder_that_appears_mid_sync_is_not_read(tmp_path, monkeypatch):
    """The decision is taken from the roots, not from what exists when the sync starts."""
    profile = _shared_profile(tmp_path, monkeypatch, "work")
    real_sync = archiver.sync

    def sync_then_create(*args, **kwargs):
        stats = real_sync(*args, **kwargs)
        _decision(profile)  # appears between the transcript and the curated pass
        return stats

    monkeypatch.setattr(cli, "sync", sync_then_create)
    monkeypatch.setattr(sys, "argv", ["funes", "sync"])
    cli.main()
    assert (profile / "decisions").is_dir()
    assert search_memories(tmp_path / "funes.db", "personal") == []


def test_roots_with_their_own_parents_read_their_decisions(tmp_path, monkeypatch):
    for name in ("personal", "work"):
        (tmp_path / name / "projects").mkdir(parents=True)
    _decision(tmp_path / "work")
    monkeypatch.setenv("FUNES_PERSONAL_ROOT", str(tmp_path / "personal" / "projects"))
    monkeypatch.setenv("FUNES_WORK_ROOT", str(tmp_path / "work" / "projects"))
    assert cli._shared_decisions(cli._roots()) == frozenset()
