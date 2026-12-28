"""One session id per file path.

The bug: a tool that writes
``<project>/checkpoints/.refs/<session-id>.jsonl``, named after the session it
indexes, made funes see two files for one session. funes took the index for the session and, on every sync, re-read the
small index over the transcript, deleting the transcript's messages. Workflow
``journal.jsonl`` files all shared the id ``journal`` the same way.
"""

import fcntl
import json
import os
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

from funes import cli
from funes.archiver import sync

SID = "33333333-3333-4333-8333-333333333333"


def _line(text, n):
    return json.dumps(
        {
            "type": "user",
            "uuid": f"u{n}",
            "timestamp": f"2026-12-22T10:00:{n:02d}Z",
            "cwd": "/tmp/proj",
            "message": {"role": "user", "content": [{"type": "text", "text": text}]},
        }
    )


def _write(path, texts, start=0):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(_line(t, start + i) + "\n" for i, t in enumerate(texts)))


def _messages(db, session_id):
    conn = sqlite3.connect(db)
    try:
        return [r[0] for r in conn.execute(
            "SELECT text FROM messages WHERE session_id = ? ORDER BY seq", (session_id,)
        )]
    finally:
        conn.close()


def _session_ids(db):
    conn = sqlite3.connect(db)
    try:
        return sorted(r[0] for r in conn.execute(
            "SELECT id FROM sessions WHERE substr(id, 1, 12) != '_quarantine/'"
        ))
    finally:
        conn.close()


@pytest.fixture
def roots(tmp_path):
    roots = {"personal": tmp_path / "personal", "work": tmp_path / "work"}
    for root in roots.values():
        root.mkdir()
    return roots


def test_checkpoint_index_never_replaces_its_transcript(tmp_path, roots):
    db = tmp_path / "funes.db"
    transcript = roots["personal"] / "-home" / f"{SID}.jsonl"
    index = roots["personal"] / "-home" / "checkpoints" / ".refs" / f"{SID}.jsonl"
    _write(transcript, [f"turno {i}" for i in range(20)])
    index.parent.mkdir(parents=True)
    index.write_text(json.dumps({"ts": "x", "kind": "pr", "url": "u"}) + "\n")
    sync(db, roots)
    _write(transcript, [f"turno {i}" for i in range(25)])
    with index.open("a") as f:
        f.write(json.dumps({"ts": "y", "kind": "issue", "url": "v"}) + "\n")
    stats = sync(db, roots)
    assert _messages(db, SID) == [f"turno {i}" for i in range(25)]
    assert _session_ids(db) == [SID]
    assert stats.failed_files == 0


def test_workflow_journals_get_one_id_each(tmp_path, roots):
    db = tmp_path / "funes.db"
    base = roots["personal"] / "-home" / SID / "subagents" / "workflows"
    _write(base / "wf_aaa" / "journal.jsonl", ["paso a1", "paso a2"])
    _write(base / "wf_bbb" / "journal.jsonl", ["paso b1"])
    _write(base / "wf_aaa" / "agent-a1234.jsonl", ["agente"])
    sync(db, roots)
    sync(db, roots)
    ids = _session_ids(db)
    journal_a = f"{SID}/subagents/workflows/wf_aaa/journal"
    journal_b = f"{SID}/subagents/workflows/wf_bbb/journal"
    assert ids == sorted(["agent-a1234", journal_a, journal_b])
    assert _messages(db, journal_a) == ["paso a1", "paso a2"]
    assert _messages(db, journal_b) == ["paso b1"]


@pytest.mark.parametrize("second_is_bigger", [True, False])
def test_two_live_files_with_one_id_leave_the_archived_one_intact(tmp_path, roots, second_is_bigger):
    db = tmp_path / "funes.db"
    first = roots["personal"] / "-proj-a" / f"{SID}.jsonl"
    second = roots["personal"] / "-proj-b" / f"{SID}.jsonl"
    _write(first, ["original 1", "original 2", "original 3"])
    sync(db, roots)
    _write(second, ["otro"] * (6 if second_is_bigger else 1))
    stats = sync(db, roots)
    assert stats.failed_files == 1
    assert _messages(db, SID) == ["original 1", "original 2", "original 3"]
    stats = sync(db, roots)
    assert _messages(db, SID) == ["original 1", "original 2", "original 3"]


def test_collision_makes_the_cli_exit_non_zero(tmp_path, roots, monkeypatch):
    db = tmp_path / "funes.db"
    _write(roots["personal"] / "-proj-a" / f"{SID}.jsonl", ["uno"])
    _write(roots["personal"] / "-proj-b" / f"{SID}.jsonl", ["dos", "tres"])
    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.setenv("FUNES_PERSONAL_ROOT", str(roots["personal"]))
    monkeypatch.setenv("FUNES_WORK_ROOT", str(roots["work"]))
    monkeypatch.setenv("FUNES_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(sys, "argv", ["funes", "sync"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1


def test_a_moved_transcript_is_read_whole_at_its_new_path(tmp_path, roots):
    db = tmp_path / "funes.db"
    old = roots["personal"] / "-proj-a" / f"{SID}.jsonl"
    _write(old, ["uno", "dos"])
    sync(db, roots)
    new = roots["personal"] / "-proj-b" / f"{SID}.jsonl"
    new.parent.mkdir(parents=True)
    old.rename(new)
    _write(new, ["uno", "dos", "tres"])
    stats = sync(db, roots)
    assert stats.failed_files == 0
    assert _messages(db, SID) == ["uno", "dos", "tres"]
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT file_path, project_slug FROM sessions").fetchone() == (str(new), "-proj-b")
    conn.close()


def _damage(db, sql_and_args):
    conn = sqlite3.connect(db)
    for sql, args in sql_and_args:
        conn.execute(sql, args)
    conn.execute("DELETE FROM meta WHERE key LIKE 'session_ids:%'")  # a v7 archive never had it
    conn.commit()
    conn.close()


def test_repair_quarantines_index_rows_and_rereads_the_transcript(tmp_path, roots):
    """The broken state: the session row points at the checkpoint index and holds
    its line plus transcript fragments the old append path wrote there."""
    db = tmp_path / "funes.db"
    transcript = roots["personal"] / "-home" / f"{SID}.jsonl"
    index = roots["personal"] / "-home" / "checkpoints" / ".refs" / f"{SID}.jsonl"
    _write(transcript, [f"turno {i}" for i in range(10)])
    sync(db, roots)
    index.parent.mkdir(parents=True)
    index.write_text(json.dumps({"ts": "x"}) + "\n")
    _damage(db, [
        ("DELETE FROM messages WHERE session_id = ? AND seq NOT IN (3, 4)", (SID,)),
        ("UPDATE sessions SET file_path = ?, file_size = 99999, committed_offset = 99999, "
         "message_count = 2 WHERE id = ?", (str(index), SID)),
    ])
    _write(transcript, [f"turno {i}" for i in range(12)])

    stats = sync(db, roots)
    assert stats.failed_files == 0
    assert _messages(db, SID) == [f"turno {i}" for i in range(12)]
    quarantine = "_quarantine/-home/checkpoints/.refs/" + SID
    assert _messages(db, quarantine) == ["turno 3", "turno 4"]  # fragments kept, nothing deleted
    stats = sync(db, roots)  # and nothing flips back
    assert stats.failed_files == 0 and _messages(db, SID) == [f"turno {i}" for i in range(12)]


def test_repair_rereads_a_journal_that_holds_another_journals_records(tmp_path, roots):
    db = tmp_path / "funes.db"
    base = roots["personal"] / "-home" / SID / "subagents" / "workflows"
    journal_a, journal_b = base / "wf_a" / "journal.jsonl", base / "wf_b" / "journal.jsonl"
    _write(journal_a, ["a1"])
    _write(journal_b, ["b1", "b2"], start=10)
    sync(db, roots)
    id_a = f"{SID}/subagents/workflows/wf_a/journal"
    id_b = f"{SID}/subagents/workflows/wf_b/journal"
    # The old rule left one row "journal", owned by A, holding a1 and B's b2,
    # with B's offset; B had no row of its own.
    conn = sqlite3.connect(db)
    b2 = conn.execute("SELECT raw FROM messages WHERE session_id = ? AND seq = 1", (id_b,)).fetchone()[0]
    conn.close()
    _damage(db, [
        ("DELETE FROM messages WHERE session_id = ?", (id_b,)),
        ("DELETE FROM sessions WHERE id = ?", (id_b,)),
        ("INSERT INTO messages (session_id, source, seq, text, raw) VALUES (?, 'personal', 1, 'b2', ?)",
         (id_a, b2)),
        ("UPDATE sessions SET id = 'journal', file_size = ?, committed_offset = ? WHERE id = ?",
         (journal_b.stat().st_size, journal_b.stat().st_size, id_a)),
        ("UPDATE messages SET session_id = 'journal' WHERE session_id = ?", (id_a,)),
    ])
    _write(journal_a, ["a1", "a2", "a3"])

    stats = sync(db, roots)
    assert stats.failed_files == 0
    assert _messages(db, id_a) == ["a1", "a2", "a3"]
    assert _messages(db, id_b) == ["b1", "b2"]


def test_repair_uses_the_root_not_a_stale_project_slug(tmp_path, roots):
    db = tmp_path / "funes.db"
    journal = roots["personal"] / "-proj-b" / SID / "subagents" / "workflows" / "wf_b" / "journal.jsonl"
    _write(journal, ["b1"])
    sync(db, roots)
    journal_id = f"{SID}/subagents/workflows/wf_b/journal"
    _damage(db, [
        ("UPDATE sessions SET id = 'journal', project_slug = '-proj-a' WHERE id = ?", (journal_id,)),
        ("UPDATE messages SET session_id = 'journal' WHERE session_id = ?", (journal_id,)),
    ])
    _write(journal, ["b1", "b2"])
    stats = sync(db, roots)
    assert stats.failed_files == 0
    assert _messages(db, journal_id) == ["b1", "b2"]
    assert _session_ids(db) == [journal_id]


def test_a_pruned_original_does_not_turn_a_collision_into_a_move(tmp_path, roots):
    db = tmp_path / "funes.db"
    first = roots["personal"] / "-proj-a" / f"{SID}.jsonl"
    second = roots["personal"] / "-proj-b" / f"{SID}.jsonl"
    _write(first, ["original 1", "original 2"])
    sync(db, roots)
    _write(second, ["otra sesion"], start=50)
    assert sync(db, roots).failed_files == 1
    first.unlink()  # Claude Code prunes the original after ~30 days
    assert sync(db, roots).failed_files == 1
    assert _messages(db, SID) == ["original 1", "original 2"]


def test_a_file_that_vanishes_mid_sweep_does_not_stop_sync(tmp_path, roots, monkeypatch):
    db = tmp_path / "funes.db"
    gone = roots["personal"] / "-proj" / "aaaa-0001.jsonl"
    kept = roots["personal"] / "-proj" / "bbbb-0002.jsonl"
    _write(gone, ["se va"])
    _write(kept, ["se queda"])
    real_rglob = type(roots["personal"]).rglob

    def rglob_then_prune(self, pattern):
        found = list(real_rglob(self, pattern))
        gone.unlink(missing_ok=True)
        return iter(found)

    monkeypatch.setattr(type(roots["personal"]), "rglob", rglob_then_prune)
    stats = sync(db, roots)
    monkeypatch.undo()
    assert stats.failed_files == 0
    assert _messages(db, "bbbb-0002") == ["se queda"]


def test_writers_are_serialized(tmp_path, roots):
    db = tmp_path / "funes.db"
    _write(roots["personal"] / "-proj" / f"{SID}.jsonl", ["uno"])
    sync(db, roots)
    fd = os.open(f"{db}.lock", os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    worker = threading.Thread(target=sync, args=(db, roots))
    worker.start()
    worker.join(0.3)
    assert worker.is_alive()  # waits for the other writer
    os.close(fd)
    worker.join(5)
    assert not worker.is_alive()


def _quarantined(db):
    conn = sqlite3.connect(db)
    try:
        return sorted(r[0] for r in conn.execute(
            "SELECT id FROM sessions WHERE substr(id, 1, 12) = '_quarantine/'"
        ))
    finally:
        conn.close()


@pytest.mark.parametrize("candidate", [["start"], ["start", "newer", "branch"]], ids=["shorter", "divergent"])
def test_a_move_must_hold_every_archived_record(tmp_path, roots, candidate):
    db = tmp_path / "funes.db"
    first = roots["personal"] / "-proj-a" / f"{SID}.jsonl"
    _write(first, ["start", "onlycopy acme/tools#1"])
    sync(db, roots)
    first.unlink()
    second = roots["personal"] / "-proj-b" / f"{SID}.jsonl"
    _write(second, candidate)
    assert sync(db, roots).failed_files == 1
    assert _messages(db, SID) == ["start", "onlycopy acme/tools#1"]


def test_a_real_move_with_growth_is_accepted(tmp_path, roots):
    db = tmp_path / "funes.db"
    first = roots["personal"] / "-proj-a" / f"{SID}.jsonl"
    _write(first, ["start", "dos"])
    sync(db, roots)
    second = roots["personal"] / "-proj-b" / f"{SID}.jsonl"
    second.parent.mkdir(parents=True)
    first.rename(second)
    _write(second, ["start", "dos", "tres"])
    assert sync(db, roots).failed_files == 0
    assert _messages(db, SID) == ["start", "dos", "tres"]


def test_repair_rereads_a_transcript_that_owns_its_row_when_an_index_was_appended(tmp_path, roots):
    db = tmp_path / "funes.db"
    transcript = roots["personal"] / "-home" / f"{SID}.jsonl"
    index = roots["personal"] / "-home" / "checkpoints" / ".refs" / f"{SID}.jsonl"
    _write(transcript, ["aa", "bb", "cc"])
    sync(db, roots)
    index.parent.mkdir(parents=True)
    index.write_text(json.dumps({"ts": "x"}) + "\n")
    # The other direction: the transcript owns the row, the index's line was
    # appended and bb, cc were lost; the offset is past the transcript's end.
    _damage(db, [
        ("DELETE FROM messages WHERE session_id = ? AND seq IN (1, 2)", (SID,)),
        ("INSERT INTO messages (session_id, source, seq, type, raw) VALUES (?, 'personal', 1, 'x', '{}')", (SID,)),
    ])
    _write(transcript, ["aa", "bb", "cc", "dd", "ee"])
    conn = sqlite3.connect(db)
    conn.execute("UPDATE sessions SET file_size = ?, committed_offset = ? WHERE id = ?",
                 (transcript.stat().st_size, transcript.stat().st_size, SID))
    conn.commit()
    conn.close()

    assert sync(db, roots).failed_files == 0
    assert _messages(db, SID) == ["aa", "bb", "cc", "dd", "ee"]
    assert _quarantined(db) == [f"_quarantine/pre-v8/{SID}"]


def test_repair_keeps_the_only_copy_of_a_pruned_journals_records(tmp_path, roots):
    db = tmp_path / "funes.db"
    base = roots["personal"] / "-home" / SID / "subagents" / "workflows"
    journal_a, journal_b = base / "wf_a" / "journal.jsonl", base / "wf_b" / "journal.jsonl"
    _write(journal_a, ["a1"])
    _write(journal_b, ["b1", "b2"], start=10)
    sync(db, roots)
    id_a = f"{SID}/subagents/workflows/wf_a/journal"
    id_b = f"{SID}/subagents/workflows/wf_b/journal"
    conn = sqlite3.connect(db)
    b2 = conn.execute("SELECT raw FROM messages WHERE session_id = ? AND seq = 1", (id_b,)).fetchone()[0]
    conn.close()
    _damage(db, [
        ("DELETE FROM messages WHERE session_id = ?", (id_b,)),
        ("DELETE FROM sessions WHERE id = ?", (id_b,)),
        ("INSERT INTO messages (session_id, source, seq, text, raw) VALUES (?, 'personal', 1, 'b2', ?)",
         (id_a, b2)),
        ("UPDATE sessions SET id = 'journal' WHERE id = ?", (id_a,)),
        ("UPDATE messages SET session_id = 'journal' WHERE session_id = ?", (id_a,)),
    ])
    journal_b.unlink()  # B was pruned before the migration

    assert sync(db, roots).failed_files == 0
    assert _messages(db, id_a) == ["a1"]
    assert _messages(db, "_quarantine/pre-v8/journal") == ["a1", "b2"]  # b2 survives


def test_quarantine_is_left_out_of_search_recall_refs_and_stats(tmp_path, roots, capsys):
    from funes.archiver import recall, refs_lookup, search

    db = tmp_path / "funes.db"
    transcript = roots["personal"] / "-home" / f"{SID}.jsonl"
    index = roots["personal"] / "-home" / "checkpoints" / ".refs" / f"{SID}.jsonl"
    _write(transcript, ["primero", "segundo acme/tools#3"])
    sync(db, roots)
    index.parent.mkdir(parents=True)
    index.write_text(json.dumps({"ts": "x"}) + "\n")
    _damage(db, [("UPDATE sessions SET file_path = ? WHERE id = ?", (str(index), SID))])
    sync(db, roots)
    assert _quarantined(db)  # the copy exists...
    assert [h.session_id for h in search(db, "segundo")] == [SID]  # ...but normal reads skip it
    assert [s.session_id for s in recall(db, "segundo")] == [SID]
    assert [h.session_id for h in refs_lookup(db, "acme/tools#3")] == [SID]
    cli._stats(db)
    assert "personal: 1 sessions, 2 messages" in capsys.readouterr().out


def test_a_root_missing_on_the_first_sync_is_repaired_on_a_later_one(tmp_path, roots):
    db = tmp_path / "funes.db"
    transcript = roots["work"] / "-home" / f"{SID}.jsonl"
    index = roots["work"] / "-home" / "checkpoints" / ".refs" / f"{SID}.jsonl"
    _write(transcript, ["w1", "w2"])
    sync(db, roots)
    index.parent.mkdir(parents=True)
    index.write_text(json.dumps({"ts": "x"}) + "\n")
    _damage(db, [("UPDATE sessions SET file_path = ? WHERE id = ?", (str(index), SID))])
    sync(db, {"personal": roots["personal"], "work": tmp_path / "not-mounted"})
    assert sync(db, roots).failed_files == 0
    assert _messages(db, SID) == ["w1", "w2"]


def test_a_path_archived_under_another_source_is_skipped_not_crashed(tmp_path, roots):
    db = tmp_path / "funes.db"
    shared = tmp_path / "shared"
    _write(shared / "-proj" / f"{SID}.jsonl", ["uno"])
    sync(db, {"personal": shared, "work": roots["work"]})
    _write(shared / "-proj" / f"{SID}.jsonl", ["uno", "dos"])
    stats = sync(db, {"personal": roots["personal"], "work": shared})
    assert stats.failed_files == 1
    assert _messages(db, SID) == ["uno"]


def test_rows_outside_a_wrong_root_are_retried_with_the_right_one(tmp_path, roots):
    db = tmp_path / "funes.db"
    transcript = roots["work"] / "-home" / f"{SID}.jsonl"
    index = roots["work"] / "-home" / "checkpoints" / ".refs" / f"{SID}.jsonl"
    _write(transcript, ["w1", "w2"])
    sync(db, roots)
    index.parent.mkdir(parents=True)
    index.write_text(json.dumps({"ts": "x"}) + "\n")
    _damage(db, [("UPDATE sessions SET file_path = ? WHERE id = ?", (str(index), SID))])
    wrong = tmp_path / "elsewhere"
    wrong.mkdir()
    sync(db, {"personal": roots["personal"], "work": wrong})  # the row is outside this root
    assert sync(db, roots).failed_files == 0
    assert _messages(db, SID) == ["w1", "w2"]


@pytest.mark.parametrize("after_check", ["grows", "replaced"])
def test_a_move_ingests_exactly_the_bytes_it_validated(tmp_path, roots, monkeypatch, after_check):
    from funes import archiver

    db = tmp_path / "funes.db"
    first = roots["personal"] / "-proj-a" / f"{SID}.jsonl"
    _write(first, ["uno", "dos"])
    sync(db, roots)
    second = roots["personal"] / "-proj-b" / f"{SID}.jsonl"
    second.parent.mkdir(parents=True)
    first.rename(second)
    real = archiver._continues

    def change_after_check(conn, session_id, source, data):
        result = real(conn, session_id, source, data)
        if after_check == "grows":
            with second.open("a") as f:
                f.write(_line("tres", 2) + "\n")
        else:
            _write(second, ["otra cosa"], start=90)
        return result

    monkeypatch.setattr(archiver, "_continues", change_after_check)
    assert sync(db, roots).failed_files == 0
    assert _messages(db, SID) == ["uno", "dos"]  # what was validated, nothing else
    monkeypatch.undo()
    if after_check == "grows":
        sync(db, roots)
        assert _messages(db, SID) == ["uno", "dos", "tres"]  # the growth arrives next sync
    # A rewrite at the same path is a new generation (keep the previous one), not this case.


def test_repair_rereads_a_transcript_contaminated_by_a_remote_control_file(tmp_path, roots):
    db = tmp_path / "funes.db"
    transcript = roots["personal"] / "-home" / f"{SID}.jsonl"
    remote = roots["personal"] / "-home" / "x" / "remote-control" / f"{SID}.jsonl"
    _write(transcript, ["a1"])
    _write(remote, ["b1", "b2"], start=10)
    sync(db, roots)
    remote_id = f"x/remote-control/{SID}"
    conn = sqlite3.connect(db)
    b2 = conn.execute("SELECT raw FROM messages WHERE session_id = ? AND seq = 1", (remote_id,)).fetchone()[0]
    conn.close()
    _damage(db, [  # v7: the transcript owns the row and B's b2 was appended onto it
        ("DELETE FROM messages WHERE session_id = ?", (remote_id,)),
        ("DELETE FROM sessions WHERE id = ?", (remote_id,)),
        ("INSERT INTO messages (session_id, source, seq, text, raw) VALUES (?, 'personal', 1, 'b2', ?)",
         (SID, b2)),
    ])
    _write(transcript, ["a1", "a2", "a3"])
    conn = sqlite3.connect(db)
    conn.execute("UPDATE sessions SET file_size = ?, committed_offset = ? WHERE id = ?",
                 (transcript.stat().st_size, transcript.stat().st_size, SID))
    conn.commit()
    conn.close()

    assert sync(db, roots).failed_files == 0
    assert _messages(db, SID) == ["a1", "a2", "a3"]
    assert _messages(db, remote_id) == ["b1", "b2"]
    assert _messages(db, f"_quarantine/pre-v8/{SID}") == ["a1", "b2"]


def test_an_id_archived_under_another_source_does_not_crash_a_move(tmp_path, roots):
    db = tmp_path / "funes.db"
    personal = roots["personal"] / "-proj" / f"{SID}.jsonl"
    work = roots["work"] / "-proj" / f"{SID}.jsonl"
    _write(personal, ["p1"])
    _write(work, ["p1"])
    sync(db, roots)
    work.unlink()
    _write(personal, ["p1", "p2"])
    stats = sync(db, {"personal": roots["personal"], "work": roots["personal"]})
    assert stats.failed_files == 1  # the path is personal's; work cannot take it over
    assert _messages(db, SID) == ["p1", "p1", "p2"]  # work's p1, personal's p1 and p2


def test_an_unresolved_row_does_not_reread_repaired_ones_every_sync(tmp_path, roots):
    db = tmp_path / "funes.db"
    transcript = roots["personal"] / "-home" / f"{SID}.jsonl"
    index = roots["personal"] / "-home" / "checkpoints" / ".refs" / f"{SID}.jsonl"
    _write(transcript, ["uno", "dos"])
    index.parent.mkdir(parents=True)
    index.write_text(json.dumps({"ts": "x"}) + "\n")
    sync(db, roots)
    _damage(db, [  # one historical row whose path is outside the configured root
        ("INSERT INTO sessions (id, source, project_slug, file_path, file_mtime, file_size, "
         "message_count, ingested_at, committed_offset) "
         "VALUES ('old', 'personal', '-x', '/somewhere/else/old.jsonl', 0, 1, 0, 'x', 1)", ()),
    ])
    sync(db, roots)
    gen = lambda: sqlite3.connect(db).execute("SELECT value FROM meta WHERE key = 'state'").fetchone()[0]  # noqa: E731
    state = gen()
    for _ in range(2):
        stats = sync(db, roots)
        assert stats.ingested == 0
    assert gen() == state  # nothing changed, so no new backup is due


def test_repair_rereads_a_transcript_contaminated_by_another_transcript(tmp_path, roots):
    db = tmp_path / "funes.db"
    a = roots["personal"] / "-proj-a" / f"{SID}.jsonl"
    b = roots["personal"] / "-proj-b" / f"{SID}.jsonl"
    _write(a, ["a1"])
    sync(db, roots)
    _write(b, ["b1", "b2"], start=10)
    conn = sqlite3.connect(db)
    b2 = json.dumps(json.loads(_line("b2", 11)))
    conn.close()
    _damage(db, [  # v7: B's b2 was appended onto A's row
        ("INSERT INTO messages (session_id, source, seq, text, raw) VALUES (?, 'personal', 1, 'b2', ?)",
         (SID, b2)),
    ])
    _write(a, ["a1", "a2", "a3"])
    conn = sqlite3.connect(db)
    conn.execute("UPDATE sessions SET file_size = ?, committed_offset = ? WHERE id = ?",
                 (a.stat().st_size, a.stat().st_size, SID))
    conn.commit()
    conn.close()

    stats = sync(db, roots)
    assert stats.failed_files == 1  # B still collides and is left alone, loudly
    assert _messages(db, SID) == ["a1", "a2", "a3"]
    assert _messages(db, f"_quarantine/pre-v8/{SID}") == ["a1", "b2"]  # B's fragment kept


def test_a_checkpoint_repair_is_not_redone_while_another_row_is_unresolved(tmp_path, roots):
    db = tmp_path / "funes.db"
    transcript = roots["personal"] / "-home" / f"{SID}.jsonl"
    index = roots["personal"] / "-home" / "checkpoints" / ".refs" / f"{SID}.jsonl"
    _write(transcript, ["uno", "dos"])
    sync(db, roots)
    index.parent.mkdir(parents=True)
    index.write_text(json.dumps({"ts": "x"}) + "\n")
    _damage(db, [
        ("UPDATE sessions SET file_path = ? WHERE id = ?", (str(index), SID)),
        ("INSERT INTO sessions (id, source, project_slug, file_path, file_mtime, file_size, "
         "message_count, ingested_at, committed_offset) "
         "VALUES ('old', 'personal', '-x', '/somewhere/else/old.jsonl', 0, 1, 0, 'x', 1)", ()),
    ])
    sync(db, roots)
    assert _messages(db, SID) == ["uno", "dos"]
    state = sqlite3.connect(db).execute("SELECT value FROM meta WHERE key = 'state'").fetchone()[0]
    for _ in range(2):
        assert sync(db, roots).ingested == 0
    assert sqlite3.connect(db).execute("SELECT value FROM meta WHERE key = 'state'").fetchone()[0] == state
    assert _quarantined(db) == [f"_quarantine/{Path('-home/checkpoints/.refs') / SID}"]


@pytest.mark.parametrize("owner", ["unchanged", "grows"])
def test_repair_catches_contamination_from_a_file_already_pruned(tmp_path, roots, owner):
    db = tmp_path / "funes.db"
    a = roots["personal"] / "-proj-a" / f"{SID}.jsonl"
    _write(a, ["a1"])
    sync(db, roots)
    _damage(db, [  # v7 appended B's b2 onto A's row; B was pruned before the migration
        ("INSERT INTO messages (session_id, source, seq, text, raw) VALUES (?, 'personal', 1, 'b2', ?)",
         (SID, json.dumps({"type": "user", "message": {"content": "b2 acme/tools#2"}}))),
        ("INSERT INTO refs VALUES (?, 'personal', 1, 'acme/tools', 'issue', 2)", (SID,)),
    ])
    if owner == "grows":
        _write(a, ["a1", "a2", "a3"])
    assert sync(db, roots).failed_files == 0
    assert _messages(db, SID) == (["a1"] if owner == "unchanged" else ["a1", "a2", "a3"])
    assert _messages(db, f"_quarantine/pre-v8/{SID}") == ["a1", "b2"]


def test_repair_rebuilds_a_row_whose_cursor_skipped_records(tmp_path, roots):
    db = tmp_path / "funes.db"
    a = roots["personal"] / "-proj-a" / f"{SID}.jsonl"
    _write(a, ["a1"])
    sync(db, roots)
    _write(a, ["a1", "a2"])
    past_a2 = a.stat().st_size
    # v7 moved the cursor by another file's size while archiving none of its records
    _damage(db, [("UPDATE sessions SET committed_offset = ?, file_size = ? WHERE id = ?",
                  (past_a2, past_a2, SID))])
    _write(a, ["a1", "a2", "a3"])
    assert sync(db, roots).failed_files == 0
    assert _messages(db, SID) == ["a1", "a2", "a3"]


def test_an_unreadable_file_during_repair_does_not_stop_the_sync(tmp_path, roots, monkeypatch):
    db = tmp_path / "funes.db"
    a = roots["personal"] / "-proj-a" / f"{SID}.jsonl"
    _write(a, ["a1", "a2"])
    sync(db, roots)
    _damage(db, [])
    real_read, real_open = Path.read_bytes, Path.open

    def locked(self):
        if self == a:
            raise PermissionError("locked")
        return real_read(self)

    def locked_open(self, *args, **kwargs):
        if self == a:
            raise PermissionError("locked")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", locked)
    monkeypatch.setattr(Path, "open", locked_open)
    other = roots["personal"] / "-proj-b" / "aaaaaaaa-0000-0000-0000-000000000001.jsonl"
    _write(other, ["nuevo"], start=50)
    stats = sync(db, roots)
    assert stats.failed_files == 1  # the unreadable file is reported
    assert _messages(db, other.stem) == ["nuevo"]  # unrelated work went on
    assert _messages(db, f"_quarantine/pre-v8/{SID}") == ["a1", "a2"]  # kept before any rebuild
    monkeypatch.undo()
    _write(a, ["a1", "a2", "a3"])
    sync(db, roots)
    assert _messages(db, SID) == ["a1", "a2", "a3"]


def test_clean_rows_are_not_read_again_while_another_row_is_unresolved(tmp_path, roots, monkeypatch):
    from funes import archiver

    db = tmp_path / "funes.db"
    _write(roots["personal"] / "-proj" / f"{SID}.jsonl", ["uno", "dos"])
    sync(db, roots)
    _damage(db, [
        ("INSERT INTO sessions (id, source, project_slug, file_path, file_mtime, file_size, "
         "message_count, ingested_at, committed_offset) "
         "VALUES ('old', 'personal', '-x', '/somewhere/else/old.jsonl', 0, 1, 0, 'x', 1)", ()),
    ])
    sync(db, roots)
    calls = []
    real = archiver._archive_matches
    monkeypatch.setattr(archiver, "_archive_matches", lambda *a: calls.append(a) or real(*a))
    for _ in range(2):
        assert sync(db, roots).ingested == 0
    assert calls == []


@pytest.mark.parametrize("when_back", ["same bytes", "grown"])
def test_a_file_absent_during_repair_is_validated_when_it_returns(tmp_path, roots, when_back):
    db = tmp_path / "funes.db"
    a = roots["personal"] / "-proj-a" / f"{SID}.jsonl"
    _write(a, ["a1"])
    sync(db, roots)
    _damage(db, [  # v7 appended B's b2 onto A's row; B was pruned
        ("INSERT INTO messages (session_id, source, seq, text, raw) VALUES (?, 'personal', 1, 'b2', ?)",
         (SID, json.dumps({"type": "user", "message": {"content": "b2 acme/tools#2"}}))),
        ("INSERT INTO refs VALUES (?, 'personal', 1, 'acme/tools', 'issue', 2)", (SID,)),
    ])
    away = tmp_path / "away.jsonl"
    a.rename(away)  # A is unavailable while the repair runs
    sync(db, roots)
    away.rename(a)
    if when_back == "grown":
        _write(a, ["a1", "a2"])
    # "same bytes": rename kept the mtime too, so only the deferred check sees it
    assert sync(db, roots).failed_files == 0
    assert _messages(db, SID) == (["a1"] if when_back == "same bytes" else ["a1", "a2"])
    assert _messages(db, f"_quarantine/pre-v8/{SID}") == ["a1", "b2"]


def test_an_inaccessible_path_during_repair_does_not_stop_the_sync(tmp_path, roots, monkeypatch):
    db = tmp_path / "funes.db"
    a = roots["personal"] / "-proj-a" / f"{SID}.jsonl"
    _write(a, ["a1", "a2"])
    sync(db, roots)
    _damage(db, [])
    real = Path.stat

    def denied(self, *args, **kwargs):
        if self == a:
            raise PermissionError("denied")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", denied)
    other = roots["personal"] / "-proj-b" / "aaaaaaaa-0000-0000-0000-000000000001.jsonl"
    _write(other, ["nuevo"], start=50)
    sync(db, roots)
    assert _messages(db, other.stem) == ["nuevo"]
    monkeypatch.undo()
    _write(a, ["a1", "a2", "a3"])
    sync(db, roots)
    assert _messages(db, SID) == ["a1", "a2", "a3"]


def test_a_file_cannot_take_a_quarantine_id():
    from funes.archiver import _classify_rel

    sid = _classify_rel(("-proj", "_quarantine", "pre-v8", f"{SID}.jsonl"))[0]
    assert not sid.startswith("_quarantine/")


def test_preserve_never_reuses_an_occupied_quarantine_id(tmp_path, roots):
    db = tmp_path / "funes.db"
    a = roots["personal"] / "-proj-a" / f"{SID}.jsonl"
    _write(a, ["a1"])
    sync(db, roots)
    _damage(db, [
        ("INSERT INTO messages (session_id, source, seq, text, raw) VALUES (?, 'personal', 1, 'b2', ?)",
         (SID, json.dumps({"type": "user", "message": {"content": "b2"}}))),
        ("INSERT INTO sessions (id, source, project_slug, file_path, file_mtime, file_size, "
         "message_count, ingested_at, committed_offset) VALUES (?, 'personal', '-x', '/x/other.jsonl', "
         "0, 1, 0, 'x', 1)", (f"_quarantine/pre-v8/{SID}",)),
    ])
    sync(db, roots)
    assert _messages(db, f"_quarantine/pre-v8/{SID}~2") == ["a1", "b2"]
    assert _messages(db, SID) == ["a1"]


@pytest.mark.parametrize("newline", [True, False], ids=["terminated", "unterminated"])
def test_repair_rebuilds_a_row_whose_recorded_size_hides_a_record(tmp_path, roots, newline):
    db = tmp_path / "funes.db"
    a = roots["personal"] / "-proj-a" / f"{SID}.jsonl"
    _write(a, ["a1"])
    sync(db, roots)
    after_a1 = a.stat().st_size
    _write(a, ["a1", "a2"])
    if not newline:
        a.write_bytes(a.read_bytes().rstrip(b"\n"))
    st = a.stat()
    # v7 kept A's cursor but recorded another file's size and mtime, which A now matches
    _damage(db, [("UPDATE sessions SET committed_offset = ?, file_size = ?, file_mtime = ? WHERE id = ?",
                  (after_a1, st.st_size, st.st_mtime, SID))])
    sync(db, roots)
    assert _messages(db, SID) == ["a1", "a2"]


def test_a_validated_move_of_a_deferred_row_is_not_rebuilt_again(tmp_path, roots):
    db = tmp_path / "funes.db"
    a = roots["personal"] / "-proj-a" / f"{SID}.jsonl"
    _write(a, ["a1"])
    sync(db, roots)
    _damage(db, [])
    away = tmp_path / "away.jsonl"
    a.rename(away)
    sync(db, roots)  # A is missing: deferred
    moved = roots["personal"] / "-proj-b" / f"{SID}.jsonl"
    moved.parent.mkdir(parents=True)
    away.rename(moved)
    _write(moved, ["a1", "a2"])
    assert sync(db, roots).ingested == 1
    state = sqlite3.connect(db).execute("SELECT value FROM meta WHERE key = 'state'").fetchone()[0]
    assert sync(db, roots).ingested == 0
    assert sqlite3.connect(db).execute("SELECT value FROM meta WHERE key = 'state'").fetchone()[0] == state
    assert _messages(db, SID) == ["a1", "a2"]
