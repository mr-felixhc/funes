"""Small correctness gaps.

- read-only URIs escape ``?``, ``#``, ``%`` and spaces, so a path with them
  opens the archive it names, read-only, and never creates a stray file;
- ``funes usage --source`` runs the same stale-tier check as the queries, and
  that check ignores quarantined copies, as the queries do;
- ``funes schema`` lists any table name;
- the v5 injection purge judges text exactly as ingest does, refs included.
"""

import logging
import sqlite3

import pytest

from funes import archiver, cli

_SESSION = (
    "INSERT INTO sessions (id, source, project_slug, cwd, file_path, file_mtime,"
    " file_size, first_ts, last_ts, is_subagent, message_count, ingested_at)"
    " VALUES (?1, ?2, 'proj', '/tmp', '/tmp/' || ?1 || '.jsonl', 0.0, 0,"
    " '2026-06-16T10:00:00Z', '2026-06-16T11:00:00Z', 0, 1, '2026-06-16T12:00:00Z')"
)


def _archive(path, sessions=(("s1", "personal"),)):
    conn = archiver.connect(path)
    for sid, source in sessions:
        conn.execute(_SESSION, (sid, source))
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def odd_dir(tmp_path):
    d = tmp_path / "dir #1?x %41 y"
    d.mkdir()
    return d


@pytest.mark.parametrize(
    "opener",
    [
        pytest.param(lambda p: cli._connect_ro(p), id="cli-sql"),
        pytest.param(lambda p: archiver.open_archive(p), id="queries"),
        pytest.param(lambda p: archiver._open_archive_ro(p), id="backup"),
    ],
)
def test_a_path_with_uri_characters_opens_that_archive_read_only(tmp_path, odd_dir, opener):
    db = _archive(odd_dir / "funes.db")
    before = sorted(p.name for p in tmp_path.iterdir())

    conn = opener(db)
    try:
        assert conn.execute("SELECT id FROM sessions").fetchall() == [("s1",)]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM sessions")
    finally:
        conn.close()

    assert sorted(p.name for p in tmp_path.iterdir()) == before, "no stray file next to the dir"


def test_ro_uri_escapes_reserved_characters(odd_dir):
    uri = archiver._ro_uri(odd_dir / "funes.db")
    assert uri.endswith("/funes.db?mode=ro")
    assert "%23" in uri and "%3F" in uri and "%2541" in uri and "%20" in uri


def test_usage_with_another_source_warns_like_the_queries(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)  # active = personal
    db = _archive(tmp_path / "funes.db", (("s1", "personal"), ("w1", "work")))
    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.setattr("sys.argv", ["funes", "usage", "--source", "work"])

    with caplog.at_level(logging.WARNING):
        cli.main()

    assert "active source is 'personal', searching only 'work'" in caplog.text
    assert "2026-06-16" in caplog.text


@pytest.mark.parametrize("name", ["order", 'quote"name'])
def test_schema_lists_a_table_whatever_its_name(tmp_path, name):
    db = _archive(tmp_path / "funes.db")
    quoted = '"' + name.replace('"', '""') + '"'
    conn = sqlite3.connect(db)
    conn.execute(f"CREATE TABLE {quoted} (x INTEGER)")
    conn.commit()
    conn.close()

    assert f"{name}(x INTEGER)" in cli.schema_text(db)


def test_the_stale_tier_warning_ignores_quarantined_copies(tmp_path, monkeypatch, caplog):
    """A quarantined copy is not returned by any query, so its date must not vouch for the tier."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)  # active = personal
    db = _archive(tmp_path / "funes.db", (("w1", "work"), ("_quarantine/replaced/w1", "work")))
    conn = sqlite3.connect(db)
    conn.execute("UPDATE sessions SET last_ts = '2026-03-01T10:00:00Z' WHERE id = 'w1'")
    conn.execute("UPDATE sessions SET last_ts = '2026-11-01T10:00:00Z' WHERE id != 'w1'")
    conn.commit()
    conn.close()

    with caplog.at_level(logging.WARNING):
        cli._resolve_source("work", db)

    assert "its last data is from 2026-03-01" in caplog.text


@pytest.mark.parametrize(
    ("text", "purged"),
    [
        ("Base directory for this skill: /x\nincident", True),
        ("  \n<command-name>/x</command-name> incident", True),
        ("we talked about it: Base directory for this skill: incident", False),
        ("base directory for this skill: lowercase incident", False),
    ],
)
def test_the_injection_purge_agrees_with_ingest(tmp_path, text, purged):
    assert archiver._is_harness_injection(text) is purged, "precondition: ingest's verdict"
    db = tmp_path / "f.db"
    conn = sqlite3.connect(db)
    conn.executescript(archiver._SCHEMA)
    conn.execute("PRAGMA user_version = 4")
    conn.execute(_SESSION, ("s1", "personal"))
    conn.execute(
        "INSERT INTO messages (session_id, source, seq, role, timestamp, text, raw)"
        " VALUES ('s1', 'personal', 0, 'user', '2026-06-16T10:00:00Z', ?, '{}')",
        (text,),
    )
    conn.commit()
    conn.close()

    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO refs VALUES ('s1', 'personal', 0, 'demo/proj', 'issue', 42)")
    # only the purge under test: the refs rule is current, so no rebuild runs
    conn.execute("INSERT INTO meta VALUES ('refs_rule', ?)", (archiver._REFS_RULE,))
    conn.commit()
    conn.close()

    archiver.connect(db).close()

    conn = sqlite3.connect(db)
    left = conn.execute("SELECT text FROM messages").fetchone()[0]
    refs = conn.execute("SELECT count(*) FROM refs").fetchone()[0]
    conn.close()
    assert (left is None) is purged
    assert refs == (0 if purged else 1), "ingest keeps no refs from a dropped line"
