"""Harness-injected text must not pollute the search index.

Invoking a skill dumps the whole SKILL.md into the transcript as a `user`
message, so the skill's own examples become search hits: a skill whose
SKILL.md uses the word "incident" as an example can outrank the session that
was actually about an incident.

These lines are harness plumbing, not conversation: keep `raw` (funes archives
everything) but give them no searchable text, exactly like tool_use blocks.
"""

from funes.archiver import extract_text


def _user(text):
    return {"message": {"role": "user", "content": text}}


def test_skill_injection_is_not_indexed():
    obj = _user(
        "Base directory for this skill: /home/dev/.claude/skills/session-search\n\n"
        "# session-search — find a past session\n"
        "Run the search, then read the matching session in full; an incident "
        "postmortem is a good example of a session worth reading whole."
    )
    assert extract_text(obj) is None


def test_slash_command_echo_is_not_indexed():
    obj = _user("<command-name>/compact</command-name>\n<command-message>x</command-message>")
    assert extract_text(obj) is None


def test_real_user_text_is_still_indexed():
    obj = _user("buscá en qué sesión trabajé el incident response exercise")
    assert extract_text(obj) == "buscá en qué sesión trabajé el incident response exercise"


def test_message_merely_mentioning_a_skill_is_still_indexed():
    """Only the injection itself is plumbing — talking about skills is content."""
    obj = _user("usá tu skill de session-search para esto")
    assert extract_text(obj) == "usá tu skill de session-search para esto"


RAW = '{"type": "user", "marker": "keep-this-raw-line"}'


def test_migration_purges_already_indexed_injections(tmp_path):
    """Injections indexed by an older schema are cleaned by connect()."""
    import sqlite3

    from funes.archiver import _SCHEMA, connect, search

    db = tmp_path / "f.db"
    conn = sqlite3.connect(db)
    conn.executescript(_SCHEMA)
    conn.execute("PRAGMA user_version = 4")
    conn.execute(
        "INSERT INTO sessions (id, source, project_slug, cwd, file_path, file_mtime,"
        " file_size, first_ts, last_ts, is_subagent, message_count, ingested_at)"
        " VALUES ('s1','personal','proj','/tmp','/tmp/s1.jsonl',0.0,0,"
        " '2026-07-14T10:00:00Z','2026-07-14T11:00:00Z',0,1,'2026-07-14T12:00:00Z')"
    )
    conn.execute(
        "INSERT INTO messages (session_id, source, seq, role, timestamp, text, raw)"
        " VALUES ('s1','personal',0,'user','2026-07-14T10:00:00Z',?,?)",
        ("Base directory for this skill: /x/session-search\nan incident postmortem example", RAW),
    )
    conn.commit()
    conn.close()

    indexed = sqlite3.connect(db).execute(
        "SELECT count(*) FROM messages_fts WHERE messages_fts MATCH 'incident'"
    ).fetchone()[0]
    assert indexed, "precondition: the injection is indexed today"

    connect(db).close()

    assert search(db, "incident") == [], "migration must drop it from the index"
    left = sqlite3.connect(db).execute(
        "SELECT raw FROM messages WHERE session_id='s1'"
    ).fetchone()
    assert left == (RAW,), "the raw line must be preserved as it was — funes archives everything"
