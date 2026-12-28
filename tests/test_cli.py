"""Source guardrail: funes validates --source against the active profile.

The active profile is whichever CLAUDE_CONFIG_DIR the session runs under
(``.claude-work`` → work, else personal). When a query's --source doesn't
match the active profile, funes keeps the filter (it is never widened) and
warns with that tier's last data date, so a stale tier is not read as "never
happened".
"""

import logging

import pytest

from funes.archiver import connect
from funes.cli import _active_source, _resolve_source


@pytest.mark.parametrize(
    "env,expected",
    [
        (None, "personal"),
        ("/home/dev/.claude", "personal"),
        ("/home/dev/.claude-work", "work"),
        ("/home/dev/.claude-work/", "work"),
    ],
)
def test_active_source_from_env(monkeypatch, env, expected):
    if env is None:
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", env)
    assert _active_source() == expected


def _db_with_work(tmp_path):
    db = tmp_path / "f.db"
    conn = connect(db)
    conn.execute(
        "INSERT INTO sessions (id, source, project_slug, cwd, file_path, file_mtime,"
        " file_size, first_ts, last_ts, is_subagent, message_count, ingested_at) VALUES"
        " ('w1','work','proj','/tmp','/tmp/w1.jsonl',0.0,0,"
        " '2026-06-16T16:00:00Z','2026-06-16T17:00:00Z',0,0,'2026-06-16T18:00:00Z')"
    )
    conn.commit()
    conn.close()
    return db


def test_resolve_source_none_passes_through(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)  # active = personal
    assert _resolve_source(None, tmp_path / "missing.db") is None


def test_resolve_source_match_is_respected(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)  # active = personal
    assert _resolve_source("personal", tmp_path / "missing.db") == "personal"


def test_resolve_source_mismatch_is_honored_and_warns(tmp_path, monkeypatch, caplog):
    """An explicit filter is never widened; the warning carries the tier's last data."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)  # active = personal
    db = _db_with_work(tmp_path)
    with caplog.at_level(logging.WARNING):
        resolved = _resolve_source("work", db)
    assert resolved == "work"
    assert "work" in caplog.text
    assert "2026-06-16" in caplog.text  # requested tier's last_ts surfaced


def test_resolve_source_mismatch_warns_without_db(tmp_path, monkeypatch, caplog):
    """Missing DB must not crash the guardrail — it still honors the filter and warns."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/home/dev/.claude-work")  # active = work
    with caplog.at_level(logging.WARNING):
        resolved = _resolve_source("personal", tmp_path / "missing.db")
    assert resolved == "personal"
    assert "personal" in caplog.text
