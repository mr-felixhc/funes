"""Append-only ingest: a grown jsonl re-ingests only its new lines.

jsonl transcripts are append-only, so re-reading and re-inserting the whole file
on every sync is wasted work (worst on long sessions). These tests
pin the fast path and its safe fallback.
"""

import json
import sqlite3

import pytest

from funes.archiver import sync


def _line(role, text, seq):
    return json.dumps(
        {
            "type": role,
            "uuid": f"u{seq}",
            "parentUuid": None,
            "timestamp": f"2026-06-11T10:00:{seq:02d}Z",
            "cwd": "/home/dev/projects/funes",
            "gitBranch": "main",
            "message": {"role": role, "content": [{"type": "text", "text": text}]},
        }
    )


@pytest.fixture
def roots(tmp_path):
    personal = tmp_path / "personal"
    work = tmp_path / "work"
    personal.mkdir()
    work.mkdir()
    return {"personal": personal, "work": work}


def _session_path(root, slug, sid):
    p = root / slug
    p.mkdir(parents=True, exist_ok=True)
    return p / f"{sid}.jsonl"


def _all(db, session_id="s1"):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT seq, text FROM messages WHERE session_id = ? ORDER BY seq", (session_id,)
        ).fetchall()
    finally:
        conn.close()


def test_append_only_does_not_reingest_existing_rows(tmp_path, roots):
    db = tmp_path / "f.db"
    path = _session_path(roots["personal"], "-funes", "s1")
    path.write_text(_line("user", "first", 0) + "\n" + _line("assistant", "second", 1) + "\n")
    sync(db, roots)

    # Mark an existing row. A full re-ingest would overwrite it back to "first";
    # append-only must leave old rows untouched.
    conn = sqlite3.connect(db)
    conn.execute("UPDATE messages SET text='SENTINEL' WHERE seq=0")
    conn.commit()
    conn.close()

    # Append a line on disk — prefix bytes unchanged.
    with path.open("a") as f:
        f.write(_line("user", "third", 2) + "\n")
    sync(db, roots)

    rows = _all(db)
    assert len(rows) == 3
    assert rows[0][1] == "SENTINEL"  # old row preserved → append path taken
    assert rows[2][1] == "third"  # new line ingested


def test_appended_message_count_and_seq_monotonic(tmp_path, roots):
    db = tmp_path / "f.db"
    path = _session_path(roots["personal"], "-funes", "s1")
    path.write_text(_line("user", "a", 0) + "\n")
    sync(db, roots)
    with path.open("a") as f:
        f.write(_line("assistant", "b", 1) + "\n" + _line("user", "c", 2) + "\n")
    sync(db, roots)

    conn = sqlite3.connect(db)
    try:
        count = conn.execute(
            "SELECT message_count FROM sessions WHERE id='s1'"
        ).fetchone()[0]
    finally:
        conn.close()
    rows = _all(db)
    assert count == 3
    assert [r[0] for r in rows] == sorted(r[0] for r in rows)  # monotonic seq
    assert len(set(r[0] for r in rows)) == 3  # unique


def test_unchanged_file_is_skipped(tmp_path, roots):
    db = tmp_path / "f.db"
    path = _session_path(roots["personal"], "-funes", "s1")
    path.write_text(_line("user", "a", 0) + "\n")
    sync(db, roots)
    stats = sync(db, roots)  # nothing changed
    assert stats.unchanged == 1
    assert stats.ingested == 0


def test_shrunk_file_falls_back_to_full_reingest(tmp_path, roots):
    db = tmp_path / "f.db"
    path = _session_path(roots["personal"], "-funes", "s1")
    path.write_text(
        _line("user", "a", 0) + "\n"
        + _line("assistant", "b", 1) + "\n"
        + _line("user", "c", 2) + "\n"
    )
    sync(db, roots)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE messages SET text='SENTINEL' WHERE seq=0")
    conn.commit()
    conn.close()

    # Rewrite smaller (e.g. file was recreated) → can't trust the prefix.
    path.write_text(_line("user", "brandnew", 0) + "\n")
    sync(db, roots)

    rows = _all(db)
    assert len(rows) == 1
    assert rows[0][1] == "brandnew"  # the session mirrors the file as it is now
    # ...and the archived version is kept, marked as replaced.
    assert _all(db, "_quarantine/replaced/s1") == [(0, "SENTINEL"), (1, "b"), (2, "c")]


def _write_partial(path, complete_lines, partial):
    with path.open("w") as f:
        for line in complete_lines:
            f.write(line + "\n")
        f.write(partial)


def test_record_split_across_syncs_is_not_lost_on_append(tmp_path, roots):
    """A line half-written when sync runs must be ingested whole on the next sync."""
    db = tmp_path / "f.db"
    path = _session_path(roots["personal"], "-funes", "s1")
    path.write_text(_line("user", "first", 0) + "\n")
    sync(db, roots)
    second = _line("assistant", "second", 1)
    with path.open("a") as f:
        f.write(second[:25])  # Claude Code is mid-write
    sync(db, roots)
    with path.open("a") as f:
        f.write(second[25:] + "\n")
    sync(db, roots)
    assert [t for _, t in _all(db)] == ["first", "second"]


def test_record_split_on_first_ingest_is_not_lost(tmp_path, roots):
    db = tmp_path / "f.db"
    path = _session_path(roots["personal"], "-funes", "s1")
    second = _line("assistant", "second", 1)
    _write_partial(path, [_line("user", "first", 0)], second[:25])
    sync(db, roots)
    with path.open("a") as f:
        f.write(second[25:] + "\n")
    sync(db, roots)
    assert [t for _, t in _all(db)] == ["first", "second"]


def test_complete_last_record_without_newline_is_ingested(tmp_path, roots):
    db = tmp_path / "f.db"
    path = _session_path(roots["personal"], "-funes", "s1")
    _write_partial(path, [_line("user", "first", 0)], _line("assistant", "last", 1))
    sync(db, roots)
    assert [t for _, t in _all(db)] == ["first", "last"]


def test_shrunk_replacement_with_pending_tail_is_reingested(tmp_path, roots):
    """Committed offset < observed size must not hide that the file shrank."""
    db = tmp_path / "f.db"
    path = _session_path(roots["personal"], "-funes", "s1")
    first = _line("user", "old", 0)
    _write_partial(path, [first], _line("assistant", "pending-" * 120, 1)[:900])
    sync(db, roots)
    replacement = _line("user", "replacement-" * 20, 0) + "\n"
    committed = len(first) + 1
    assert committed < len(replacement) < path.stat().st_size  # the window the old check missed
    path.write_text(replacement)
    sync(db, roots)
    assert [t for _, t in _all(db)] == ["replacement-" * 20]
    assert [t for _, t in _all(db, "_quarantine/replaced/s1")] == ["old"]


def test_legacy_offset_rows_are_reconciled_and_recover_lost_lines(tmp_path, roots):
    """Rows written before committed offsets existed are re-ingested once, recovering lines the old bug dropped."""
    db = tmp_path / "f.db"
    path = _session_path(roots["personal"], "-funes", "s1")
    second = _line("assistant", "second", 1)
    _write_partial(path, [_line("user", "first", 0)], second[:25])
    sync(db, roots)
    conn = sqlite3.connect(db)
    with conn:  # what the old code left: observed size stored, no committed offset
        conn.execute("UPDATE sessions SET committed_offset = NULL, file_size = ?", (path.stat().st_size,))
    conn.close()
    with path.open("a") as f:
        f.write(second[25:] + "\n")
    sync(db, roots)
    assert [t for _, t in _all(db)] == ["first", "second"]


def test_legacy_rows_reconcile_even_if_file_unchanged(tmp_path, roots):
    db = tmp_path / "f.db"
    path = _session_path(roots["personal"], "-funes", "s1")
    path.write_text(_line("user", "first", 0) + "\n")
    sync(db, roots)
    conn = sqlite3.connect(db)
    with conn:
        conn.execute("UPDATE sessions SET committed_offset = NULL")
    conn.close()
    sync(db, roots)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT committed_offset FROM sessions").fetchone()[0] == path.stat().st_size
    conn.close()


def test_incomplete_first_record_keeps_session_metadata(tmp_path, roots):
    """Completing a file whose FIRST record was partial must still fill cwd/branch/first_ts."""
    db = tmp_path / "f.db"
    path = _session_path(roots["personal"], "-funes", "s1")
    first = _line("user", "first", 0)
    path.write_text(first[:25])
    sync(db, roots)
    with path.open("a") as f:
        f.write(first[25:] + "\n")
    sync(db, roots)
    conn = sqlite3.connect(db)
    row = conn.execute("SELECT cwd, git_branch, first_ts, message_count FROM sessions").fetchone()
    conn.close()
    assert row == ("/home/dev/projects/funes", "main", "2026-06-11T10:00:00Z", 1)
