"""Archive states that mislead whoever runs funes."""

import json
import sqlite3
from pathlib import Path

import pytest

from funes import archiver, cli
from funes.archiver import (
    recall,
    refs_lookup,
    search,
    search_memories,
    sync,
    sync_curated,
    usage,
)

# --- an append fills metadata the first records lacked -------------------------


def test_metadata_from_an_appended_record_fills_what_the_first_lacked(tmp_path):
    roots = {"personal": tmp_path / "personal", "work": tmp_path / "work"}
    for root in roots.values():
        root.mkdir()
    path = roots["personal"] / "-p" / "s1.jsonl"
    path.parent.mkdir()
    db = tmp_path / "funes.db"
    path.write_text(json.dumps({"type": "user", "message": {"content": "a"}}) + "\n")
    sync(db, roots)
    later = {"type": "user", "timestamp": "2026-01-01T00:00:00Z", "cwd": "/x", "gitBranch": "main",
             "message": {"content": "b"}}
    with path.open("a") as f:
        f.write(json.dumps(later) + "\n")
    sync(db, roots)
    conn = sqlite3.connect(db)
    row = conn.execute("SELECT first_ts, last_ts, cwd, git_branch FROM sessions").fetchone()
    assert row == ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", "/x", "main")


# --- one curated tree away is not a deletion of the other --------------------------


@pytest.fixture
def croots(tmp_path):
    personal = tmp_path / "home" / ".claude" / "projects"
    personal.mkdir(parents=True)
    return {"personal": personal}


def _latest(db):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT rel_path, version, status FROM memories m WHERE version = "
            "(SELECT MAX(version) FROM memories m2 WHERE m2.source = m.source AND m2.rel_path = m.rel_path) "
            "ORDER BY rel_path"
        ).fetchall()
    finally:
        conn.close()


def test_projects_away_while_decisions_present_records_no_deletion(tmp_path, croots):
    db = tmp_path / "funes.db"
    projects = croots["personal"]
    memory = projects / "-home" / "memory" / "note.md"
    memory.parent.mkdir(parents=True)
    memory.write_text("---\nname: note\n---\nbody\n")
    decision = projects.parent / "decisions" / "infra" / "0001.md"
    decision.parent.mkdir(parents=True)
    decision.write_text("# ADR\n")
    sync_curated(db, croots)
    away = projects.with_name("projects.away")
    projects.rename(away)
    assert sync_curated(db, croots).deleted == 0
    away.rename(projects)
    stats = sync_curated(db, croots)
    assert (stats.versioned, stats.deleted) == (0, 0)  # no identical new version either
    assert _latest(db) == [
        ("decisions/infra/0001.md", 1, "present"),
        ("projects/-home/memory/note.md", 1, "present"),
    ]


def test_decisions_away_while_projects_present_records_no_deletion(tmp_path, croots):
    db = tmp_path / "funes.db"
    projects = croots["personal"]
    decision = projects.parent / "decisions" / "infra" / "0001.md"
    decision.parent.mkdir(parents=True)
    decision.write_text("# ADR\n")
    sync_curated(db, croots)
    decisions = projects.parent / "decisions"
    decisions.rename(projects.parent / "decisions.away")
    assert sync_curated(db, croots).deleted == 0
    assert _latest(db) == [("decisions/infra/0001.md", 1, "present")]


def test_a_file_removed_from_a_scanned_tree_is_still_a_deletion(tmp_path, croots):
    db = tmp_path / "funes.db"
    projects = croots["personal"]
    memory = projects / "-home" / "memory" / "note.md"
    memory.parent.mkdir(parents=True)
    memory.write_text("---\nname: note\n---\nbody\n")
    sync_curated(db, croots)
    memory.unlink()
    assert sync_curated(db, croots).deleted == 1
    assert _latest(db) == [("projects/-home/memory/note.md", 2, "deleted")]


# --- a query never creates the archive and says what is wrong ---------------------

QUERIES = {
    "search": lambda db: search(db, "hello"),
    "recall": lambda db: recall(db, "hello"),
    "mem": lambda db: search_memories(db, "hello"),
    "refs": lambda db: refs_lookup(db, "acme/tools#1"),
    "usage": lambda db: usage(db),
}


@pytest.mark.parametrize("query", QUERIES.values(), ids=QUERIES.keys())
def test_a_query_on_a_missing_archive_says_so_and_creates_nothing(tmp_path, query):
    db = tmp_path / "funes.db"
    with pytest.raises(archiver.ArchiveError, match="no archive"):
        query(db)
    assert not db.exists()


@pytest.mark.parametrize("query", QUERIES.values(), ids=QUERIES.keys())
def test_a_query_on_a_database_that_is_not_funes_says_so(tmp_path, query):
    db = tmp_path / "other.db"
    sqlite3.connect(db).close()
    with pytest.raises(archiver.ArchiveError, match="not a funes archive"):
        query(db)


def test_a_bad_query_is_still_reported_as_a_query_error(tmp_path):
    roots = {"personal": tmp_path / "personal", "work": tmp_path / "work"}
    for root in roots.values():
        root.mkdir()
    path = roots["personal"] / "-p" / "s1.jsonl"
    path.parent.mkdir()
    path.write_text(json.dumps({"type": "user", "message": {"content": "cualquier cosa"}}) + "\n")
    db = tmp_path / "funes.db"
    sync(db, roots)
    with pytest.raises(ValueError, match="FTS5") as exc:
        search(db, 'AND OR NOT "')
    assert not isinstance(exc.value, archiver.ArchiveError)


@pytest.mark.parametrize("command", ["search", "recall", "mem"])
def test_the_cli_reports_a_missing_archive_without_a_traceback(tmp_path, monkeypatch, command):
    db = tmp_path / "funes.db"
    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    monkeypatch.setattr("sys.argv", ["funes", command, "hello"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert "no archive" in str(exc.value)
    assert not db.exists()


@pytest.mark.parametrize("which", ["projects", "memory dir", "decisions"])
def test_a_tree_that_cannot_be_listed_records_no_deletion(tmp_path, croots, monkeypatch, which):
    db = tmp_path / "funes.db"
    projects = croots["personal"]
    memory = projects / "-home" / "memory" / "note.md"
    memory.parent.mkdir(parents=True)
    memory.write_text("---\nname: note\n---\nbody\n")
    decision = projects.parent / "decisions" / "infra" / "0001.md"
    decision.parent.mkdir(parents=True)
    decision.write_text("# ADR\n")
    sync_curated(db, croots)
    denied = {"projects": projects, "memory dir": memory.parent, "decisions": decision.parent.parent}[which]
    real = archiver._list_dir

    def list_dir(path):
        if Path(path) == denied:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    monkeypatch.setattr(archiver, "_list_dir", list_dir)
    assert sync_curated(db, croots).deleted == 0
    monkeypatch.setattr(archiver, "_list_dir", real)
    stats = sync_curated(db, croots)
    assert (stats.versioned, stats.deleted) == (0, 0)
    assert [r[1:] for r in _latest(db)] == [(1, "present"), (1, "present")]


def test_a_projects_root_given_as_dot_still_records_deletions(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "funes.db"
    memory = tmp_path / "-home" / "memory" / "note.md"
    memory.parent.mkdir(parents=True)
    memory.write_text("---\nname: note\n---\nbody\n")
    roots = {"personal": Path(".")}
    sync_curated(db, roots)
    memory.unlink()
    assert sync_curated(db, roots).deleted == 1


def _archive(tmp_path):
    db = tmp_path / "funes.db"
    archiver.connect(db).close()
    return db


def test_an_unmigrated_archive_asks_for_a_sync(tmp_path):
    db = _archive(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version = 2")
    conn.close()
    with pytest.raises(archiver.ArchiveError, match="schema v2; run `funes sync`"):
        search(db, "hello")


def test_a_newer_archive_asks_to_update_funes(tmp_path):
    db = _archive(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute(f"PRAGMA user_version = {archiver._SCHEMA_VERSION + 1}")
    conn.close()
    with pytest.raises(archiver.ArchiveError, match="update funes"):
        search(db, "hello")


@pytest.mark.parametrize("query", QUERIES.values(), ids=QUERIES.keys())
def test_a_missing_column_is_an_archive_error_not_a_query_error(tmp_path, query):
    db = _archive(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute("ALTER TABLE sessions RENAME COLUMN project_slug TO slug")
    conn.close()
    with pytest.raises(archiver.ArchiveError, match="project_slug"):
        query(db)


def test_sync_refuses_to_turn_another_database_into_an_archive(tmp_path):
    db = tmp_path / "ledger.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE ledger (x)")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()
    mode = db.stat().st_mode
    with pytest.raises(archiver.ArchiveError, match="not a funes archive"):
        archiver.connect(db)
    conn = sqlite3.connect(db)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert (tables, conn.execute("PRAGMA user_version").fetchone()[0]) == ({"ledger"}, 1)
    assert db.stat().st_mode == mode


@pytest.mark.parametrize("command", ["search", "recall", "mem", "refs"])
@pytest.mark.parametrize("state", ["missing", "not sqlite"])
def test_a_query_for_the_other_profile_reports_the_archive_cleanly(tmp_path, monkeypatch, command, state):
    db = tmp_path / "funes.db"
    if state == "not sqlite":
        db.write_text("# a readme, not a database\n" * 200)
    before = db.read_bytes() if db.exists() else None
    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)  # active = personal
    target = "acme/tools#1" if command == "refs" else "hello"
    monkeypatch.setattr("sys.argv", ["funes", command, target, "--source", "work"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert isinstance(exc.value.code, str)
    assert ("no archive" if state == "missing" else "not a readable SQLite database") in exc.value.code
    assert (db.read_bytes() if db.exists() else None) == before


def _two_trees(croots):
    projects = croots["personal"]
    memory = projects / "-home" / "memory" / "note.md"
    memory.parent.mkdir(parents=True)
    memory.write_text("---\nname: note\n---\nbody\n")
    decision = projects.parent / "decisions" / "infra" / "0001.md"
    decision.parent.mkdir(parents=True)
    decision.write_text("# ADR\n")
    return memory, decision


def _assert_recovers(db, croots, monkeypatch):
    monkeypatch.undo()
    stats = sync_curated(db, croots)
    assert (stats.versioned, stats.deleted) == (0, 0)
    assert [r[1:] for r in _latest(db)] == [(1, "present"), (1, "present")]


@pytest.mark.parametrize("tree", ["projects", "decisions"])
def test_a_tree_that_vanishes_while_it_is_walked_records_no_deletion(tmp_path, croots, monkeypatch, tree):
    db = tmp_path / "funes.db"
    memory, decision = _two_trees(croots)
    sync_curated(db, croots)
    root = croots["personal"] if tree == "projects" else decision.parent.parent
    away = root.with_name(root.name + ".away")
    real = archiver._list_dir

    def list_dir(path):
        if Path(path) == root and root.exists():
            root.rename(away)  # gone after it was seen, before it is listed
        return real(path)

    monkeypatch.setattr(archiver, "_list_dir", list_dir)
    stats = sync_curated(db, croots)
    assert stats.deleted == 0
    assert stats.failed == 1  # one lost tree, counted once
    away.rename(root)
    _assert_recovers(db, croots, monkeypatch)


@pytest.mark.parametrize("what", ["memory dir", "memory file", "decision file"])
def test_a_dangling_link_records_no_deletion(tmp_path, croots, monkeypatch, what):
    db = tmp_path / "funes.db"
    memory, decision = _two_trees(croots)
    sync_curated(db, croots)
    target = {"memory dir": memory.parent, "memory file": memory, "decision file": decision}[what]
    kept = target.with_name(target.name + ".kept")
    target.rename(kept)
    target.symlink_to(tmp_path / "unmounted" / target.name)
    assert sync_curated(db, croots).deleted == 0
    target.unlink()
    kept.rename(target)
    _assert_recovers(db, croots, monkeypatch)


def test_a_directory_that_cannot_be_checked_records_no_deletion(tmp_path, croots, monkeypatch):
    db = tmp_path / "funes.db"
    memory, _ = _two_trees(croots)
    sync_curated(db, croots)
    real = archiver.os.stat

    def stat(path, *a, **kw):
        if Path(path) == memory.parent:
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *a, **kw)

    monkeypatch.setattr(archiver.os, "stat", stat)
    assert sync_curated(db, croots).deleted == 0
    _assert_recovers(db, croots, monkeypatch)


def test_an_unreadable_topic_does_not_hide_its_readable_siblings(tmp_path, croots, monkeypatch):
    db = tmp_path / "funes.db"
    decisions = croots["personal"].parent / "decisions"
    for topic in ("aa", "zz"):
        (decisions / topic).mkdir(parents=True)
        (decisions / topic / "1.md").write_text(f"# {topic}\n")
    sync_curated(db, croots)
    (decisions / "aa" / "1.md").write_text("# aa, edited\n")
    real = archiver._list_dir

    def list_dir(path):
        if Path(path) == decisions / "zz":
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    monkeypatch.setattr(archiver, "_list_dir", list_dir)
    stats = sync_curated(db, croots)
    assert (stats.versioned, stats.deleted) == (1, 0)
    assert _latest(db) == [("decisions/aa/1.md", 2, "present"), ("decisions/zz/1.md", 1, "present")]


def _snapshot(db):
    conn = sqlite3.connect(db)
    try:
        return (
            sorted(conn.execute("SELECT type, name, sql FROM sqlite_master").fetchall()),
            conn.execute("PRAGMA user_version").fetchone()[0],
            conn.execute("PRAGMA journal_mode").fetchone()[0],
        )
    finally:
        conn.close()


def test_sync_leaves_a_lookalike_database_untouched(tmp_path):
    db = tmp_path / "other.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE sessions (id, token)")
    conn.execute("CREATE TABLE messages (id, body, type)")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()
    before = _snapshot(db)
    with pytest.raises(archiver.ArchiveError, match="not a funes archive"):
        archiver.connect(db)
    assert _snapshot(db) == before


def test_sync_leaves_an_archive_from_a_newer_funes_untouched(tmp_path):
    db = _archive(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute(f"PRAGMA user_version = {archiver._SCHEMA_VERSION + 1}")
    conn.close()
    before = _snapshot(db)
    with pytest.raises(archiver.ArchiveError, match="update funes"):
        archiver.connect(db)
    assert _snapshot(db) == before


def test_cli_sync_on_another_database_says_so_without_a_traceback(tmp_path, monkeypatch):
    db = tmp_path / "other.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE ledger (x)")
    conn.close()
    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.setattr(cli, "_roots", lambda: {"personal": tmp_path / "none"})
    monkeypatch.setattr("sys.argv", ["funes", "sync"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert "not a funes archive" in str(exc.value.code)


def test_an_index_that_is_not_fts5_is_an_archive_error(tmp_path):
    db = _archive(tmp_path)
    conn = sqlite3.connect(db)
    conn.executescript(
        "DROP TRIGGER IF EXISTS messages_ai; DROP TRIGGER IF EXISTS messages_ad; DROP TRIGGER IF EXISTS messages_au;"
        "DROP TABLE messages_fts; CREATE TABLE messages_fts (text);"
    )
    conn.close()
    with pytest.raises(archiver.ArchiveError, match="not an FTS5 index"):
        search(db, "hello")


def test_a_damaged_index_is_reported_as_damage_not_a_traceback(tmp_path, monkeypatch):
    roots = {"personal": tmp_path / "personal", "work": tmp_path / "work"}
    for root in roots.values():
        root.mkdir()
    path = roots["personal"] / "-p" / "s1.jsonl"
    path.parent.mkdir()
    path.write_text(json.dumps({"type": "user", "message": {"content": "hello there"}}) + "\n")
    db = tmp_path / "funes.db"
    sync(db, roots)
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM messages_fts_data WHERE id > 1")
    conn.commit()
    conn.close()
    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.setattr("sys.argv", ["funes", "search", "hello"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert "could not be read" in str(exc.value.code)


def test_the_freshness_warning_never_claims_an_unreadable_tier_is_empty(tmp_path, monkeypatch, caplog):
    db = _archive(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA user_version = 9")
    conn.close()
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    with caplog.at_level("WARNING"):
        assert cli._resolve_source("work", db) == "work"
    assert "could not be read" in caplog.text
    assert "no data yet" not in caplog.text


def test_cross_profile_queries_only_ever_open_the_archive_read_only(tmp_path, monkeypatch):
    db = _archive(tmp_path)
    monkeypatch.setattr(archiver, "_expected_columns", None)  # cold cache: the order must not matter
    opened = []
    real = sqlite3.connect

    def connect(target, *a, **kw):
        opened.append((str(target), kw.get("uri", False)))
        return real(target, *a, **kw)

    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr("sys.argv", ["funes", "search", "hello", "--source", "work"])
    cli.main()
    files = [(target, uri) for target, uri in opened if target != ":memory:"]  # schema introspection
    assert files and all(uri and target == f"{db.resolve().as_uri()}?mode=ro" for target, uri in files)


def test_a_dangling_link_that_is_not_markdown_does_not_block_deletions(tmp_path, croots):
    db = tmp_path / "funes.db"
    projects = croots["personal"]
    checkpoints = projects / "-home" / "checkpoints"
    checkpoints.mkdir(parents=True)
    (checkpoints / "task.md").write_text("# task\n")
    (checkpoints / ".active-session").symlink_to(checkpoints / "gone.md")  # a stale pointer
    sync_curated(db, croots)
    (checkpoints / "task.md").unlink()
    assert sync_curated(db, croots).deleted == 1


@pytest.mark.parametrize("when", ["root", "slug", "memory dir"])
def test_a_directory_that_vanishes_after_it_was_listed_records_no_deletion(tmp_path, croots, monkeypatch, when):
    db = tmp_path / "funes.db"
    memory, _ = _two_trees(croots)
    sync_curated(db, croots)
    projects = croots["personal"]
    # (directory whose listing triggers the move, directory that moves away)
    listed, moved = {
        "root": (projects, projects),
        "slug": (projects, memory.parent.parent),
        "memory dir": (memory.parent, memory.parent),
    }[when]
    away = moved.with_name(moved.name + ".away")
    real = archiver._list_dir

    def list_dir(path):
        entries = real(path)
        if Path(path) == listed and moved.exists():
            moved.rename(away)  # gone right after the entries were read
        return entries

    monkeypatch.setattr(archiver, "_list_dir", list_dir)
    assert sync_curated(db, croots).deleted == 0
    away.rename(moved)
    _assert_recovers(db, croots, monkeypatch)


@pytest.mark.parametrize("index, table", [("messages_fts", "messages"), ("memories_fts", "memories")])
def test_a_lost_index_is_an_archive_error_and_sync_rebuilds_it(tmp_path, croots, index, table):
    roots = {"personal": tmp_path / "personal", "work": tmp_path / "work"}
    for root in roots.values():
        root.mkdir()
    path = roots["personal"] / "-p" / "s1.jsonl"
    path.parent.mkdir()
    path.write_text(json.dumps({"type": "user", "message": {"content": "hello there"}}) + "\n")
    memory = croots["personal"] / "-home" / "memory" / "note.md"
    memory.parent.mkdir(parents=True)
    memory.write_text("---\nname: note\n---\nhello memory\n")
    db = tmp_path / "funes.db"
    sync(db, roots)
    sync_curated(db, croots)
    query = (lambda: search(db, "hello")) if table == "messages" else (lambda: search_memories(db, "hello"))
    assert len(query()) == 1
    conn = sqlite3.connect(db)
    triggers = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' AND sql LIKE ?", (f"%{index}%",))]
    for trigger in triggers:
        conn.execute(f"DROP TRIGGER {trigger}")
    conn.execute(f"DROP TABLE {index}")
    conn.commit()
    conn.close()
    with pytest.raises(archiver.ArchiveError, match=index):
        query()
    path.unlink()  # the sources are gone: only the archive can refill the index
    sync(db, roots)
    assert len(query()) == 1


@pytest.mark.parametrize("schema", ["CREATE VIEW ledger AS SELECT 1 AS id", ""])
def test_sync_refuses_a_newer_or_foreign_database_with_no_tables(tmp_path, schema):
    db = tmp_path / "other.db"
    conn = sqlite3.connect(db)
    if schema:
        conn.execute(schema)
    conn.execute(f"PRAGMA user_version = {archiver._SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()
    before = _snapshot(db)
    with pytest.raises(archiver.ArchiveError, match="update funes"):
        archiver.connect(db)
    assert _snapshot(db) == before


def test_sync_refuses_a_view_only_database(tmp_path):
    db = tmp_path / "other.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE VIEW ledger AS SELECT 1 AS id")
    conn.commit()
    conn.close()
    before = _snapshot(db)
    with pytest.raises(archiver.ArchiveError, match="not a funes archive"):
        archiver.connect(db)
    assert _snapshot(db) == before


def test_an_interrupted_query_is_not_reported_as_bad_syntax(tmp_path, monkeypatch):
    db = _archive(tmp_path)
    real = archiver.open_archive

    def interrupted(path):
        conn = real(path)
        conn.set_progress_handler(lambda: 1, 1)
        return conn

    monkeypatch.setattr(archiver, "open_archive", interrupted)
    with pytest.raises(sqlite3.OperationalError, match="interrupted"):
        search(db, "hello")


def test_a_tier_with_sessions_but_no_dates_is_not_called_empty(tmp_path, monkeypatch, caplog):
    db = _archive(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO sessions (id, source, project_slug, cwd, file_path, file_mtime, file_size,"
        " first_ts, last_ts, is_subagent, message_count, ingested_at)"
        " VALUES ('w1','work','p','/tmp','/tmp/w1.jsonl',0.0,0,NULL,NULL,0,0,'2026-01-01')"
    )
    conn.commit()
    conn.close()
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    with caplog.at_level("WARNING"):
        cli._resolve_source("work", db)
    assert "carry no dates" in caplog.text
    assert "no data yet" not in caplog.text


def test_a_slug_that_vanishes_between_its_subdirectories_records_no_deletion(tmp_path, croots, monkeypatch):
    db = tmp_path / "funes.db"
    memory, _ = _two_trees(croots)
    checkpoint = memory.parent.parent / "checkpoints" / "task.md"
    checkpoint.parent.mkdir()
    checkpoint.write_text("# task\n")
    sync_curated(db, croots)
    slug = memory.parent.parent
    away = slug.with_name(slug.name + ".away")
    real = archiver._list_dir

    def list_dir(path):
        entries = real(path)
        if Path(path) == memory.parent and slug.exists():
            slug.rename(away)  # memory/ was read; checkpoints/ is gone before its turn
        return entries

    monkeypatch.setattr(archiver, "_list_dir", list_dir)
    assert sync_curated(db, croots).deleted == 0
    away.rename(slug)
    monkeypatch.undo()
    assert sync_curated(db, croots).deleted == 0
    assert {r[2] for r in _latest(db)} == {"present"}


def test_a_failed_index_rebuild_is_retried_by_the_next_sync(tmp_path, monkeypatch):
    roots = {"personal": tmp_path / "personal", "work": tmp_path / "work"}
    for root in roots.values():
        root.mkdir()
    path = roots["personal"] / "-p" / "s1.jsonl"
    path.parent.mkdir()
    path.write_text(json.dumps({"type": "user", "message": {"content": "hello there"}}) + "\n")
    db = tmp_path / "funes.db"
    sync(db, roots)
    conn = sqlite3.connect(db)
    for (trigger,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' AND sql LIKE '%messages_fts%'").fetchall():
        conn.execute(f"DROP TRIGGER {trigger}")
    conn.execute("DROP TABLE messages_fts")
    conn.commit()
    conn.close()
    path.unlink()
    real = archiver._fill_index

    def disk_full(conn, index):
        real(conn, index)
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(archiver, "_fill_index", disk_full)
    with pytest.raises(sqlite3.OperationalError, match="disk is full"):
        sync(db, roots)
    monkeypatch.undo()
    sync(db, roots)
    assert len(search(db, "hello")) == 1


@pytest.mark.parametrize("query", ["NEAR(hello, there)", "NEAR(hello there, x)"])
def test_a_malformed_proximity_query_is_a_query_error(tmp_path, query):
    roots = {"personal": tmp_path / "personal", "work": tmp_path / "work"}
    for root in roots.values():
        root.mkdir()
    path = roots["personal"] / "-p" / "s1.jsonl"
    path.parent.mkdir()
    path.write_text(json.dumps({"type": "user", "message": {"content": "hello there"}}) + "\n")
    db = tmp_path / "funes.db"
    sync(db, roots)
    try:
        search(db, query)  # rescued by sanitizing, or reported as a query error
    except sqlite3.DatabaseError as exc:
        pytest.fail(f"reported as archive trouble: {exc}")
    except ValueError as exc:
        assert not isinstance(exc, archiver.ArchiveError)
    assert len(search(db, "NEAR(hello there, 5)")) == 1
