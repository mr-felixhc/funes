"""``funes schema`` / ``funes sql`` — make the DB shape discoverable from the tool.

Without them a caller has to guess the database's shape: the ``sqlite3`` CLI may
not be installed, column names get guessed wrong, and one-off ``python -c``
scripts crash. These two subcommands remove the guessing; ``sql`` is read-only.
"""

import sqlite3

import pytest

from funes.cli import _connect_ro, run_sql, schema_text


@pytest.fixture
def db(tmp_path):
    """A miniature funes DB with the real table/column names."""
    path = tmp_path / "funes.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT NOT NULL, source TEXT NOT NULL, project_slug TEXT NOT NULL,
            cwd TEXT, is_subagent INTEGER NOT NULL DEFAULT 0,
            first_ts TEXT, last_ts TEXT, message_count INTEGER NOT NULL,
            file_path TEXT, file_mtime REAL, file_size INTEGER
        );
        CREATE TABLE messages (
            session_id TEXT NOT NULL, source TEXT NOT NULL, seq INTEGER NOT NULL,
            role TEXT, timestamp TEXT, text TEXT, raw TEXT NOT NULL
        );
        INSERT INTO sessions (id, source, project_slug, cwd, is_subagent, first_ts, last_ts, message_count) VALUES ('s1','personal','-home-dev','/home/dev',0,
                                     '2026-08-01T10:00:00Z','2026-08-01T11:00:00Z', 2);
        INSERT INTO messages VALUES ('s1','personal',0,'user','2026-08-01T10:00:00Z','hola','{}');
        INSERT INTO messages VALUES ('s1','personal',1,'assistant','2026-08-01T10:01:00Z','chau','{}');
        """
    )
    conn.commit()
    conn.close()
    return path


def test_run_sql_returns_columns_and_rows(db):
    cols, rows = run_sql(db, "SELECT id, project_slug FROM sessions")
    assert cols == ["id", "project_slug"]
    assert rows == [("s1", "-home-dev")]


def test_run_sql_supports_aggregates_and_joins(db):
    cols, rows = run_sql(
        db,
        "SELECT s.source, COUNT(*) AS n FROM messages m "
        "JOIN sessions s ON s.id = m.session_id GROUP BY s.source",
    )
    assert cols == ["source", "n"]
    assert rows == [("personal", 2)]


@pytest.mark.parametrize(
    "query",
    [
        "INSERT INTO sessions (id, source, project_slug, cwd, is_subagent, first_ts, last_ts, message_count) VALUES ('x','personal','p',NULL,0,NULL,NULL,0)",
        "UPDATE sessions SET project_slug = 'zzz'",
        "DELETE FROM messages",
        "DROP TABLE messages",
        "ATTACH DATABASE '/tmp/evil.db' AS evil",
        "CREATE TABLE t (x INT)",
        "  \n  update sessions set cwd = 'x'  ",
    ],
)
def test_run_sql_rejects_anything_that_is_not_a_select(db, query):
    with pytest.raises(ValueError, match="only SELECT queries are allowed"):
        run_sql(db, query)


def test_with_clause_select_is_allowed(db):
    cols, rows = run_sql(db, "WITH c AS (SELECT 1 AS n) SELECT n FROM c")
    assert rows == [(1,)]


def test_connection_is_readonly_even_if_the_guard_were_bypassed(db):
    """Defence in depth: the guard is a string check, the connection is the real lock."""
    conn = _connect_ro(db)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("INSERT INTO sessions (id, source, project_slug, cwd, is_subagent, first_ts, last_ts, message_count) VALUES ('x','personal','p',NULL,0,NULL,NULL,0)")
    finally:
        conn.close()


def test_write_smuggled_behind_a_with_clause_is_stopped_by_the_connection(db):
    """The string guard only checks the first keyword — this documents its limit.

    ``WITH ... INSERT`` passes the regex, so the read-only connection is what
    actually refuses it. The failure is an sqlite error, not our ValueError.
    """
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        run_sql(
            db,
            "WITH c AS (SELECT 1 AS n) "
            "INSERT INTO sessions SELECT 'x','personal','p',NULL,0,NULL,NULL,n,NULL,NULL,NULL FROM c",
        )
    cols, rows = run_sql(db, "SELECT COUNT(*) FROM sessions")
    assert rows == [(1,)]


def test_run_sql_leaves_the_database_untouched(db):
    before = db.read_bytes()
    run_sql(db, "SELECT COUNT(*) FROM messages")
    assert db.read_bytes() == before


def test_schema_text_lists_tables_with_their_real_columns(db):
    out = schema_text(db)
    assert "sessions" in out and "messages" in out
    # The exact column names are the point — these are what got guessed wrong.
    for col in ("project_slug", "is_subagent", "session_id", "seq", "raw"):
        assert col in out


def test_schema_text_includes_runnable_examples(db):
    out = schema_text(db)
    assert "funes sql" in out
    # Every example must actually run against the schema it documents.
    examples = [
        line.split("funes sql", 1)[1].strip().strip('"')
        for line in out.splitlines()
        if "funes sql" in line and "SELECT" in line.upper()
    ]
    assert examples, "schema output must carry at least one runnable example"
    for q in examples:
        run_sql(db, q)


def test_schema_text_on_missing_db_is_an_error_not_a_crash(tmp_path):
    with pytest.raises(ValueError, match="no archive at"):
        schema_text(tmp_path / "nope.db")
