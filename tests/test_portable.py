"""Portability: the installer renders this checkout's paths, and the CLI assumes no machine.

The installer runs against a copy of the repo under a path with a space, a ``%``
and a quote, with fake ``uv`` and ``systemctl`` first on PATH, so nothing on this
machine is installed or enabled.
"""

import json
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from funes import archiver, cli

REPO = Path(__file__).resolve().parent.parent
_PERSONAL_PATH = re.compile(r"/home/|/Users/|/media/")


def _has_personal_path(name: str, text: str) -> bool:
    """A home or mount path would only work on one machine, whatever follows it (an
    f-string can fill in the user). The demo's made-up cwd is the one literal
    allowed, once, and only in demo.py."""
    if name == "demo.py":
        text = text.replace('"/home/demo/shop"', '""', 1)
    return bool(_PERSONAL_PATH.search(text))


@pytest.fixture
def sandbox(tmp_path):
    repo = tmp_path / 'my repo %h "x" R&D ${HOME} back\\slash'
    repo.mkdir()
    shutil.copy(REPO / "install.sh", repo)
    shutil.copytree(REPO / "systemd", repo / "systemd")
    bin_dir = tmp_path / "John's tools [dev]" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "uv").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "systemctl").write_text(f'#!/bin/sh\necho "$@" >> "{tmp_path}/calls"\n')
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    env = {"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin"}
    return repo, bin_dir, home, env, tmp_path / "calls"


def _install(repo, env, *args):
    return subprocess.run(
        ["bash", str(repo / "install.sh"), *args], env=env, capture_output=True, text=True, check=False
    )


def test_install_renders_this_checkout_and_the_uv_on_path(sandbox):
    repo, bin_dir, home, env, calls = sandbox
    env = {**env, "FUNES_BACKUP_MOUNT": '/media/me/My "Disk"', "FUNES_DB": "/data/50% full/funes.db"}

    done = _install(repo, env)

    assert done.returncode == 0, done.stderr
    service = (home / ".config/systemd/user/funes.service").read_text()
    quoted = str(repo).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    assert f'ExecStart=:/usr/bin/env "{bin_dir}/uv" run --project "{quoted}" funes sync' in service
    assert 'Environment="FUNES_BACKUP_MOUNT=/media/me/My \\"Disk\\""' in service
    assert 'Environment="FUNES_DB=/data/50%% full/funes.db"' in service
    assert "@EXEC@" not in service and "@ENVIRONMENT@" not in service
    assert (home / ".config/systemd/user/funes.timer").read_text() == (REPO / "systemd/funes.timer").read_text()
    assert calls.read_text().splitlines()[:2] == ["--user daemon-reload", "--user enable --now funes.timer"]


def test_install_keeps_ampersands_dollars_and_backslashes_literal(sandbox):
    """bash 5.2 expands & in ${var//x/y}; systemd expands $VAR in ExecStart= without ":"."""
    repo, _, home, env, _ = sandbox
    env = {**env, "FUNES_DB": "/mnt/R&D/$HOME/a\\b.db"}
    assert _install(repo, env).returncode == 0
    service = (home / ".config/systemd/user/funes.service").read_text()
    assert 'Environment="FUNES_DB=/mnt/R&D/$HOME/a\\\\b.db"' in service
    assert "R&D ${HOME} back\\\\slash" in service
    assert "ExecStart=:" in service


@pytest.mark.parametrize("value", ["/a\nNice=12", "/a\rb"])
def test_install_refuses_a_value_with_a_line_break(sandbox, value):
    repo, _, home, env, _ = sandbox
    done = _install(repo, {**env, "FUNES_BACKUP_MOUNT": value})
    assert done.returncode == 1 and "line break" in done.stderr
    assert not (home / ".config").exists()


def test_install_refuses_a_uv_path_with_an_equals_sign(sandbox, tmp_path):
    repo, _, home, env, _ = sandbox
    odd = tmp_path / "version=3" / "bin"
    odd.mkdir(parents=True)
    (odd / "uv").write_text("#!/bin/sh\nexit 0\n")
    (odd / "uv").chmod(0o755)
    done = _install(repo, {**env, "PATH": f"{odd}:{env['PATH']}"})
    assert done.returncode == 1 and "'='" in done.stderr
    assert not (home / ".config").exists()


def test_install_refuses_a_relative_path(sandbox):
    """The service runs in $HOME, not where install.sh was run."""
    repo, _, home, env, _ = sandbox
    done = _install(repo, {**env, "FUNES_DB": "local/funes.db"})
    assert done.returncode == 1 and "absolute path" in done.stderr
    assert not (home / ".config").exists()


def test_install_carries_xdg_data_home_so_the_timer_and_cli_agree(sandbox):
    repo, _, home, env, _ = sandbox
    assert _install(repo, {**env, "XDG_DATA_HOME": "/srv/archives"}).returncode == 0
    assert 'Environment="XDG_DATA_HOME=/srv/archives"' in (home / ".config/systemd/user/funes.service").read_text()


def test_install_without_funes_variables_writes_no_environment(sandbox):
    repo, _, home, env, _ = sandbox
    assert _install(repo, env).returncode == 0
    service = (home / ".config/systemd/user/funes.service").read_text()
    assert "Environment=" not in service
    assert service.rstrip().endswith("Nice=10")


def test_install_dry_run_changes_nothing(sandbox):
    repo, _, home, env, calls = sandbox
    done = _install(repo, env, "--dry-run")
    assert done.returncode == 0, done.stderr
    assert "ExecStart=" in done.stdout and "OnBootSec=2min" in done.stdout
    assert not (home / ".config").exists()
    assert not calls.exists()


def test_install_without_uv_fails_before_writing(sandbox):
    repo, bin_dir, home, env, calls = sandbox
    (bin_dir / "uv").unlink()
    done = _install(repo, {**env, "PATH": f"{bin_dir}:/usr/bin:/bin"})
    if shutil.which("uv", path="/usr/bin:/bin"):
        pytest.skip("a system uv is on /usr/bin")
    assert done.returncode == 1
    assert "uv not found" in done.stderr
    assert not (home / ".config").exists()


@pytest.mark.skipif(shutil.which("systemd-analyze") is None, reason="needs systemd-analyze")
def test_the_rendered_service_is_a_valid_unit(sandbox):
    repo, _, home, env, _ = sandbox
    assert _install(repo, {**env, "FUNES_BACKUP_MOUNT": '/media/me/My "Disk"'}).returncode == 0
    done = subprocess.run(
        ["systemd-analyze", "verify", str(home / ".config/systemd/user/funes.service")],
        capture_output=True, text=True, check=False,
    )
    assert done.returncode == 0, done.stderr


def test_the_timer_does_not_claim_persistent(sandbox):
    """Persistent= only applies to OnCalendar= timers; this one is monotonic."""
    timer = (REPO / "systemd/funes.timer").read_text()
    assert not any(line.startswith("Persistent=") for line in timer.splitlines())


def test_bare_funes_prints_help_instead_of_syncing(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("FUNES_DB", str(tmp_path / "funes.db"))
    monkeypatch.setattr("sys.argv", ["funes"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert "usage: funes" in capsys.readouterr().out
    assert not (tmp_path / "funes.db").exists(), "nothing was synced"


def test_resume_hint_quotes_the_directory(tmp_path):
    transcript = tmp_path / "s.jsonl"
    transcript.write_text("{}\n")
    hint = cli._resume_hint("abc-1", False, "/home/me/my project", str(transcript))
    assert hint == "  resume: cd '/home/me/my project' && claude --resume abc-1"


def test_resume_hint_says_when_only_the_archived_copy_remains(tmp_path):
    hint = cli._resume_hint("abc-1", False, "/home/me/p", str(tmp_path / "deleted.jsonl"))
    assert "gone from disk" in hint and "resume:" not in hint


def test_an_unreadable_transcript_still_gets_its_resume_command(monkeypatch):
    def denied(path):
        raise PermissionError(13, "Permission denied", path)

    monkeypatch.setattr(os, "lstat", denied)
    assert "claude --resume abc-1" in cli._resume_hint("abc-1", False, "/p", "/mnt/profile/s.jsonl")


@pytest.mark.parametrize("profile, prefix", [
    (".claude", "env -u CLAUDE_CONFIG_DIR "),
    (".claude-work", "CLAUDE_CONFIG_DIR={home}/.claude-work "),
])
def test_the_resume_command_selects_the_profile_of_the_transcript(tmp_path, monkeypatch, profile, prefix):
    monkeypatch.setenv("HOME", str(tmp_path))
    transcript = tmp_path / profile / "projects" / "-p" / "abc-1.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("{}\n")
    hint = cli._resume_hint("abc-1", False, "/p", str(transcript))
    assert hint == f"  resume: cd /p && {prefix.format(home=tmp_path)}claude --resume abc-1"


def test_empty_settings_count_as_unset(monkeypatch, tmp_path):
    """FUNES_WORK_ROOT='' must not become Path('') (the cwd), nor differ from the unit, which omits it."""
    monkeypatch.setenv("FUNES_WORK_ROOT", "")
    monkeypatch.setenv("FUNES_DB", "")
    assert cli._roots()["work"] == Path(archiver.DEFAULT_ROOTS["work"])
    assert cli._db_path() == archiver.DEFAULT_DB


def test_a_session_without_a_directory_gets_a_bare_resume(tmp_path):
    transcript = tmp_path / "s.jsonl"
    transcript.write_text("{}\n")
    assert cli._resume_hint("abc-1", False, None, str(transcript)) == "  resume: claude --resume abc-1"


def test_search_prints_the_hint_for_a_deleted_transcript(tmp_path, monkeypatch, capsys):
    root = tmp_path / "projects"
    path = root / "-p" / "s1.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"type": "user", "cwd": "/home/me/p", "message": {"content": "borges"}}) + "\n")
    db = tmp_path / "funes.db"
    archiver.sync(db, {"personal": root})
    path.unlink()
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.setattr("sys.argv", ["funes", "search", "borges"])
    cli.main()
    out = capsys.readouterr().out
    assert "gone from disk" in out and "claude --resume" not in out


def test_one_missing_root_is_quiet_and_no_root_at_all_warns(tmp_path, caplog):
    present = tmp_path / "personal"
    present.mkdir()
    db = tmp_path / "funes.db"
    with caplog.at_level(logging.WARNING):
        archiver.sync(db, {"personal": present, "work": tmp_path / "no-second-profile"})
    assert caplog.text == ""
    with caplog.at_level(logging.WARNING):
        archiver.sync(db, {"personal": tmp_path / "a", "work": tmp_path / "b"})
    assert "no transcript root exists" in caplog.text


def test_no_module_hardcodes_a_personal_path():
    for source in (REPO / "src" / "funes").glob("*.py"):
        assert not _has_personal_path(source.name, source.read_text()), source.name
    assert os.access(REPO / "install.sh", os.X_OK)


@pytest.mark.parametrize(
    "line",
    [
        'MOUNT = f"/media/{getpass.getuser()}/DISK"',
        'CWD = "/home/demo/other"',
        'ROOT = "/Users/someone/.claude"',
        'DB = "/home/someone/funes.db"',
    ],
)
def test_the_path_guard_catches_interpolated_and_unlisted_paths(line):
    assert _PERSONAL_PATH.search(line)


@pytest.mark.parametrize(
    ("name", "text", "flagged"),
    [
        ("demo.py", 'CWD = "/home/demo/shop"', False),
        ("cli.py", 'CWD = "/home/demo/shop"', True),
        ("demo.py", 'A = "/home/demo/shop"\nB = "/home/demo/shop"', True),
        ("demo.py", 'CWD = "/home/demo/shop/x"', True),
        ("archiver.py", 'MOUNT = f"/media/{user}/DISK"', True),
    ],
)
def test_the_demo_exemption_is_one_literal_in_one_module(name, text, flagged):
    assert _has_personal_path(name, text) is flagged
