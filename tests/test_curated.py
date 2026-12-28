"""Curated knowledge stream: versioned ingest of memories + decision ADRs."""

import os
import sqlite3
from pathlib import Path

import pytest

from funes import archiver
from funes.archiver import (
    iter_curated_files,
    parse_frontmatter,
    search_memories,
    sync_curated,
)

MEM = """\
---
name: release-checklist
description: what to check before a release
metadata:
  type: feedback
---

Body text about releases and qdrant.
"""

ADR = """\
# ADR-0001: short-lived tokens over static keys

- **Status**: accepted
- **Topic**: infra

## Decision
Use short-lived tokens.
"""


def _write_memory(projects_root, slug, fname, body):
    d = projects_root / slug / "memory"
    d.mkdir(parents=True, exist_ok=True)
    p = d / fname
    p.write_text(body)
    return p


def _write_decision(projects_root, topic, fname, body):
    d = projects_root.parent / "decisions" / topic
    d.mkdir(parents=True, exist_ok=True)
    p = d / fname
    p.write_text(body)
    return p


@pytest.fixture
def croots(tmp_path):
    # personal and work must have DIFFERENT parents, since the decisions tree
    # lives at <base>/decisions and base = projects_root.parent.
    personal = tmp_path / "home" / ".claude" / "projects"
    work = tmp_path / "work" / ".claude" / "projects"
    personal.mkdir(parents=True)
    work.mkdir(parents=True)
    return {"personal": personal, "work": work}


def _rows(db, where=""):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT source, kind, scope, name, mem_type, description, "
            "content, status, version FROM memories " + where + " ORDER BY version"
        ).fetchall()
    finally:
        conn.close()


# --- frontmatter parsing -------------------------------------------------

def test_parse_frontmatter_extracts_name_desc_nested_type():
    fm = parse_frontmatter(MEM)
    assert fm["name"] == "release-checklist"
    assert fm["description"] == "what to check before a release"
    assert fm["type"] == "feedback"


def test_parse_frontmatter_absent_returns_empty():
    assert parse_frontmatter("# ADR-0001\n\nno frontmatter here") == {}


# --- ingest --------------------------------------------------------------

def test_ingest_memory_populates_frontmatter_columns(tmp_path, croots):
    db = tmp_path / "f.db"
    _write_memory(croots["personal"], "-home-dev", "conv.md", MEM)
    sync_curated(db, croots)
    rows = _rows(db)
    assert len(rows) == 1
    src, kind, scope, name, mtype, desc, _content, status, ver = rows[0]
    assert (src, kind, scope) == ("personal", "memory", "-home-dev")
    assert (name, mtype, status, ver) == ("release-checklist", "feedback", "present", 1)
    assert "before a release" in desc


def test_ingest_decision_without_frontmatter(tmp_path, croots):
    db = tmp_path / "f.db"
    _write_decision(croots["personal"], "infra", "0001-tokens.md", ADR)
    sync_curated(db, croots)
    rows = _rows(db, "WHERE kind='decision'")
    assert len(rows) == 1
    src, kind, scope, name, mtype, _desc, _content, status, _ver = rows[0]
    assert (src, kind, scope, status) == ("personal", "decision", "infra", "present")
    assert mtype is None  # ADRs carry no frontmatter type
    assert name == "0001-tokens"  # falls back to file stem


def test_memory_index_file_is_excluded(tmp_path, croots):
    # MEMORY.md is the pointer index; its evolution is fully derivable from the
    # individual memory versions, so it's pure churn — don't archive it.
    db = tmp_path / "f.db"
    _write_memory(croots["personal"], "p", "MEMORY.md", "- [x](y.md) — a pointer\n")
    _write_memory(croots["personal"], "p", "real.md", MEM)
    sync_curated(db, croots)
    rows = _rows(db)
    assert len(rows) == 1
    assert rows[0][3] == "release-checklist"  # the real memory, not the index


def test_curated_ingest_leaves_sessions_and_messages_empty(tmp_path, croots):
    db = tmp_path / "f.db"
    _write_memory(croots["personal"], "p", "m.md", MEM)
    sync_curated(db, croots)
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    finally:
        conn.close()


def test_missing_root_is_skipped_not_an_error(tmp_path):
    db = tmp_path / "f.db"
    personal = tmp_path / "home" / ".claude" / "projects"
    personal.mkdir(parents=True)
    _write_memory(personal, "p", "m.md", MEM)
    roots = {"personal": personal, "work": tmp_path / "does-not-exist"}
    sync_curated(db, roots)
    assert len(_rows(db)) == 1


# --- versioning ----------------------------------------------------------

def test_edit_creates_new_version_unchanged_resync_skips(tmp_path, croots):
    db = tmp_path / "f.db"
    p = _write_memory(croots["personal"], "p", "m.md", MEM)
    sync_curated(db, croots)
    sync_curated(db, croots)  # no change → no new version
    assert len(_rows(db)) == 1
    p.write_text(MEM + "\nan extra line.\n")
    sync_curated(db, croots)
    rows = _rows(db)
    assert [r[8] for r in rows] == [1, 2]  # versions
    assert "an extra line" in rows[1][6]  # content of v2


def test_deletion_marks_deleted_then_resurrection(tmp_path, croots):
    db = tmp_path / "f.db"
    p = _write_memory(croots["personal"], "p", "m.md", MEM)
    sync_curated(db, croots)
    p.unlink()
    sync_curated(db, croots)
    rows = _rows(db)
    assert rows[-1][7] == "deleted"
    assert rows[-1][6] is None  # no content on a tombstone
    # a deleted file stays deleted on re-sync (no duplicate tombstone)
    sync_curated(db, croots)
    assert [r[7] for r in _rows(db)] == ["present", "deleted"]
    # resurrection → fresh present version
    _write_memory(croots["personal"], "p", "m.md", MEM)
    sync_curated(db, croots)
    rows = _rows(db)
    assert [r[7] for r in rows] == ["present", "deleted", "present"]
    assert [r[8] for r in rows] == [1, 2, 3]


# --- search --------------------------------------------------------------

def test_search_returns_only_latest_present_unless_history(tmp_path, croots):
    db = tmp_path / "f.db"
    p = _write_memory(croots["personal"], "p", "m.md", MEM)  # has 'qdrant'
    sync_curated(db, croots)
    p.write_text(MEM.replace("qdrant", "postgres"))
    sync_curated(db, croots)
    assert [h.name for h in search_memories(db, "postgres")] == ["release-checklist"]
    assert search_memories(db, "qdrant") == []  # gone from latest
    assert len(search_memories(db, "qdrant", history=True)) == 1  # still in v1


def test_search_kind_filter(tmp_path, croots):
    db = tmp_path / "f.db"
    _write_memory(croots["personal"], "p", "m.md", MEM.replace("releases", "alpha"))
    _write_decision(croots["personal"], "infra", "0001-alpha.md", ADR.replace("tokens", "alpha"))
    sync_curated(db, croots)
    assert len(search_memories(db, "alpha")) == 2
    assert len(search_memories(db, "alpha", kind="decision")) == 1


def test_an_unreadable_note_is_counted_and_sync_exits_1(tmp_path, croots, monkeypatch):
    import sys

    from funes import cli

    bad = _write_memory(croots["personal"], "p", "bad.md", MEM)
    _write_memory(croots["personal"], "p", "good.md", MEM)
    real_open = open

    def failing_open(path, *args, **kwargs):
        if Path(path) == bad:
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", failing_open)
    stats = sync_curated(tmp_path / "f.db", croots)
    assert stats.failed == 1 and stats.versioned == 1

    monkeypatch.setenv("FUNES_DB", str(tmp_path / "cli.db"))
    monkeypatch.setenv("FUNES_PERSONAL_ROOT", str(croots["personal"]))
    monkeypatch.setenv("FUNES_WORK_ROOT", str(croots["work"]))
    monkeypatch.setenv("FUNES_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(sys, "argv", ["funes", "sync"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_an_unreadable_folder_is_counted(tmp_path, croots):
    _write_memory(croots["personal"], "p", "a.md", MEM)
    folder = croots["personal"] / "p" / "memory"
    folder.chmod(0)
    try:
        stats = sync_curated(tmp_path / "f.db", croots)
    finally:
        folder.chmod(0o700)
    assert stats.failed >= 1


def test_a_note_that_vanishes_after_it_is_listed_does_not_stop_the_rest(tmp_path, croots):
    from funes import archiver

    gone = _write_memory(croots["personal"], "p", "a.md", MEM)
    _write_memory(croots["personal"], "p", "b.md", MEM.replace("release-checklist", "second-note"))
    real_iter = archiver.iter_curated_files

    def iter_and_remove(*args, **kwargs):
        for cf in real_iter(*args, **kwargs):
            if cf.path == gone:
                gone.unlink()  # listed, then gone before it is read
            yield cf

    archiver_iter = archiver.iter_curated_files
    archiver.iter_curated_files = iter_and_remove
    try:
        stats = sync_curated(tmp_path / "f.db", croots)
    finally:
        archiver.iter_curated_files = archiver_iter
    assert stats.failed == 1 and stats.versioned == 1


def test_an_unchanged_crlf_note_gets_no_new_version(tmp_path, croots):
    path = _write_memory(croots["personal"], "p", "crlf.md", "")
    path.write_bytes(MEM.replace("\n", "\r\n").encode())
    db = tmp_path / "f.db"
    assert sync_curated(db, croots).versioned == 1
    # Read as text, like earlier versions did, so their digest still matches.
    stored = sqlite3.connect(db).execute("SELECT content FROM memories").fetchone()[0]
    assert stored == path.read_text(errors="replace") and "\r" not in stored
    again = sync_curated(db, croots)
    assert (again.versioned, again.unchanged) == (0, 1)


def test_the_library_never_reads_a_decisions_folder_two_roots_share(tmp_path):
    profile = tmp_path / ".claude"
    (profile / "projects").mkdir(parents=True)
    (profile / "work-projects").mkdir()
    note = profile / "decisions" / "infra" / "note.md"
    note.parent.mkdir(parents=True)
    note.write_text("# shared note\n")
    roots = {"personal": profile / "projects", "work": profile / "work-projects"}
    assert [cf for cf in iter_curated_files(roots) if cf.kind == "decision"] == []
    db = tmp_path / "f.db"
    stats = sync_curated(db, roots)
    assert stats.versioned == 0 and stats.deleted == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_an_unclassifiable_project_entry_is_a_failure_not_a_crash(tmp_path, croots, monkeypatch):
    _write_memory(croots["personal"], "ok", "note.md", MEM)
    bad = croots["personal"] / "broken"
    bad.mkdir()
    real_enter = archiver._Walk.enter

    def enter(self, path):
        return None if Path(path) == bad else real_enter(self, path)

    monkeypatch.setattr(archiver._Walk, "enter", enter)
    real_dir_state = archiver._dir_state
    monkeypatch.setattr(archiver, "_dir_state", lambda p: (_ for _ in ()).throw(OSError(5, "EIO")) if Path(p) == bad else real_dir_state(p))
    stats = sync_curated(tmp_path / "f.db", croots)
    assert stats.failed == 1 and stats.versioned == 1
