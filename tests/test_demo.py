"""``funes demo``: each step checks its own claim, and nothing outside its directory is touched."""

import pytest

from funes import cli, demo


def test_every_step_holds(tmp_path):
    lines = []
    result = demo.run(tmp_path / "demo", say=lines.append)

    assert result.steps == [
        "decision found",
        "split record once",
        "found after delete",
        "same answer after restore",
        "good copy kept",
    ]
    assert result.restored_seq == result.reason_seq
    assert result.good_copy.exists()
    assert lines[-1].strip() == "All 5 steps held."


def test_the_demo_touches_nothing_outside_its_directory(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var, sub in (
        ("FUNES_DB", "db/funes.db"),
        ("FUNES_BACKUP_DIR", "backups"),
        ("FUNES_PERSONAL_ROOT", "personal"),
        ("FUNES_WORK_ROOT", "work"),
    ):
        monkeypatch.setenv(var, str(home / sub))

    demo.run(tmp_path / "demo", say=lambda _: None)

    assert list(home.iterdir()) == []


def test_the_demo_refuses_a_directory_that_is_not_empty(tmp_path):
    (tmp_path / "something").write_text("x")
    with pytest.raises(demo.DemoError, match="not empty"):
        demo.run(tmp_path, say=lambda _: None)


def test_cli_demo_cleans_up_after_itself(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    monkeypatch.setattr("sys.argv", ["funes", "demo"])
    cli.main()
    assert "All 5 steps held." in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def _wrap(monkeypatch, name, change, call=None):
    """Make the n-th call (``call``, 1-based; every call if None) of ``archiver.<name>`` return ``change(result)``."""
    from funes import archiver

    real = getattr(archiver, name)
    calls = []

    def wrapped(*args, **kwargs):
        calls.append(1)
        if call is not None and len(calls) != call:
            return real(*args, **kwargs)
        return change(real, *args, **kwargs)

    monkeypatch.setattr(archiver, name, wrapped)


def _prefix_only(real, *args, **kwargs):
    found = real(*args, **kwargs)
    for session in found:
        for message in session.messages:
            message.text = message.text[:9]
    return found


def _failed_file(real, *args, **kwargs):
    stats = real(*args, **kwargs)
    stats.failed_files = 1
    return stats


def _busy(real, *args, **kwargs):
    from funes import archiver

    raise archiver.BackupError("another backup is running")


@pytest.mark.parametrize(
    ("name", "change", "call", "claim"),
    [
        ("recall", _prefix_only, None, "recall returns the message that holds the reason"),
        ("sync", _failed_file, 2, "every sync archives every file"),
        ("backup", _busy, 2, "the damage is what is refused"),
    ],
    ids=["reason-prefix", "failed-sync", "busy-not-damage"],
)
def test_the_demo_does_not_certify_what_it_did_not_see(tmp_path, monkeypatch, name, change, call, claim):
    _wrap(monkeypatch, name, change, call)
    with pytest.raises(demo.DemoError, match=claim):
        demo.run(tmp_path / "demo", say=lambda _: None)


def test_the_demo_runs_through_a_symlinked_or_relative_directory(tmp_path, monkeypatch):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    demo.run(tmp_path / "link" / "demo", say=lambda _: None)
    monkeypatch.chdir(real)
    demo.run("relative", say=lambda _: None)
