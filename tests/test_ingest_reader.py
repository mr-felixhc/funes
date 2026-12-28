"""One byte-level reader for both ingest paths.

The property: syncing a transcript in pieces, cut at any byte (including in the
middle of a multi-byte UTF-8 character), ends in the same archive as loading
the whole file at once: same messages, refs, rejected lines, metadata and
search results.
"""

import json
import sqlite3
import sys

import pytest

from funes import archiver, cli
from funes.archiver import search, sync

U2028 = "\u2028"
U2029 = "\u2029"


def _rec(type_, text, ts=None, uuid=None, **extra):
    obj = {"type": type_, "uuid": uuid, "parentUuid": None, **extra}
    if ts:
        obj["timestamp"] = ts
    if text is not None:
        obj["message"] = {"role": type_, "content": [{"type": "text", "text": text}]}
    return json.dumps(obj, ensure_ascii=False).encode()


STREAM = b"".join(
    [
        _rec("summary", None, uuid="s0") + b"\n",  # no cwd, no timestamp yet
        _rec("user", "hola ñandú 🦤, see acme/tools#12", "2026-06-01T10:00:00Z", "u1",
             cwd="/tmp/proj", gitBranch="main") + b"\n",
        _rec("assistant", f"antes{U2028}separador{U2029}despues", "2026-06-01T10:00:01Z", "a1") + b"\n",
        b"null\n",
        b"{broken json\n",
        b"\n",
        _rec("user", "windows line end", "2026-06-01T10:00:02Z", "u2") + b"\r\n",
        b"   \n",
        _rec("assistant", "último, con acme/tools#13", "2026-06-01T10:00:03Z", "a2") + b"\n",
    ]
)


def _write(root, data):
    project = root / "-proj"
    project.mkdir(parents=True, exist_ok=True)
    path = project / "ssss-0001.jsonl"
    path.write_bytes(data)
    return path


def _snapshot(db):
    conn = sqlite3.connect(db)
    try:
        return {
            "messages": conn.execute("SELECT * FROM messages ORDER BY seq").fetchall(),
            "refs": conn.execute("SELECT * FROM refs ORDER BY seq, repo, number").fetchall(),
            "rejected": conn.execute(
                "SELECT session_id, source, seq, byte_offset, reason, raw FROM rejected_lines ORDER BY seq"
            ).fetchall(),
            "session": conn.execute(
                "SELECT cwd, git_branch, first_ts, last_ts, message_count, committed_offset, file_size "
                "FROM sessions"
            ).fetchall(),
            "fts": [
                conn.execute(
                    "SELECT m.seq FROM messages_fts f JOIN messages m ON m.rowid = f.rowid "
                    "WHERE messages_fts MATCH ? ORDER BY m.seq",
                    (term,),
                ).fetchall()
                for term in ("separador", "ñandú", "windows")
            ],
            "search": [(h.hits, h.snippet) for h in search(db, "separador OR ñandú")],
        }
    finally:
        conn.close()


def _env(tmp_path, name):
    base = tmp_path / name
    roots = {"personal": base / "personal", "work": base / "work"}
    for root in roots.values():
        root.mkdir(parents=True)
    return base / "funes.db", roots


@pytest.fixture(scope="module")
def expected(tmp_path_factory):
    db, roots = _env(tmp_path_factory.mktemp("full"), "full")
    _write(roots["personal"], STREAM)
    sync(db, roots)
    return _snapshot(db)


def test_full_load_reads_every_record(expected):
    messages = expected["messages"]
    assert [m[2] for m in messages] == [0, 1, 2, 5, 6]  # 3 and 4 were rejected
    assert f"antes{U2028}separador{U2029}despues" in messages[2][8]
    assert [r[4] for r in expected["rejected"]] == ["not-an-object", "invalid-json"]
    assert [r[5] for r in expected["rejected"]] == [b"null", b"{broken json"]
    assert expected["session"][0][:5] == (
        "/tmp/proj", "main", "2026-06-01T10:00:00Z", "2026-06-01T10:00:03Z", 5
    )
    assert expected["session"][0][5] == len(STREAM)
    assert [r[3] for r in expected["refs"]] == ["acme/tools", "acme/tools"]
    assert expected["fts"] == [[(2,)], [(1,)], [(5,)]]
    assert expected["search"][0][0] == 2


def test_rejected_offsets_point_at_the_line(expected):
    for _, _, _, offset, _, raw in expected["rejected"]:
        assert STREAM[offset : offset + len(raw)] == raw


def test_any_single_cut_gives_the_same_archive(tmp_path, expected):
    for cut in range(len(STREAM) + 1):
        db, roots = _env(tmp_path, f"cut{cut}")
        path = _write(roots["personal"], STREAM[:cut])
        sync(db, roots)
        path.write_bytes(STREAM)
        sync(db, roots)
        assert _snapshot(db) == expected, f"cut at byte {cut}"


def test_two_cuts_across_three_syncs_give_the_same_archive(tmp_path, expected):
    cuts = range(0, len(STREAM) + 1, 7)
    for first in cuts:
        for second in range(first, len(STREAM) + 1, 23):
            db, roots = _env(tmp_path, f"cut{first}-{second}")
            path = _write(roots["personal"], STREAM[:first])
            sync(db, roots)
            path.write_bytes(STREAM[:second])
            sync(db, roots)
            path.write_bytes(STREAM)
            sync(db, roots)
            assert _snapshot(db) == expected, f"cuts at bytes {first} and {second}"


def test_one_failing_file_does_not_stop_the_sweep(tmp_path, monkeypatch):
    db, roots = _env(tmp_path, "fail")
    _write(roots["personal"], STREAM)
    other = roots["work"] / "-proj" / "wwww-0001.jsonl"
    other.parent.mkdir(parents=True)
    other.write_bytes(_rec("user", "otro archivo", "2026-06-02T10:00:00Z", "w1") + b"\n")
    real = archiver._ingest_file

    def fail_one(conn, path, source, root, stats):
        if path.name == "ssss-0001.jsonl":
            raise RuntimeError("unexpected shape")
        return real(conn, path, source, root, stats)

    monkeypatch.setattr(archiver, "_ingest_file", fail_one)
    stats = sync(db, roots)
    assert stats.failed_files == 1 and stats.ingested == 1

    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.setenv("FUNES_PERSONAL_ROOT", str(roots["personal"]))
    monkeypatch.setenv("FUNES_WORK_ROOT", str(roots["work"]))
    monkeypatch.setenv("FUNES_BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(sys, "argv", ["funes", "sync"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1


def test_a_move_counts_rejected_lines_as_archived_records(tmp_path):
    """A file with a rejected line still validates as the same session when it moves."""
    roots = {"personal": tmp_path / "personal", "work": tmp_path / "work"}
    roots["work"].mkdir(parents=True)
    sid = "33333333-3333-4333-8333-333333333333"
    first = roots["personal"] / "-proj-a" / f"{sid}.jsonl"
    first.parent.mkdir(parents=True)
    good = json.dumps({"type": "user", "message": {"content": "uno"}})
    first.write_text(good + "\n{not json\n" + good.replace("uno", "dos") + "\n")
    db = tmp_path / "funes.db"
    sync(db, roots)
    second = roots["personal"] / "-proj-b" / f"{sid}.jsonl"
    second.parent.mkdir(parents=True)
    first.rename(second)
    with second.open("a") as f:
        f.write(json.dumps({"type": "user", "message": {"content": "tres"}}) + "\n")
    stats = sync(db, roots)
    assert stats.failed_files == 0
    conn = sqlite3.connect(db)
    assert [r[0] for r in conn.execute(
        "SELECT text FROM messages WHERE session_id = ? ORDER BY seq", (sid,))] == ["uno", "dos", "tres"]
    assert conn.execute("SELECT COUNT(*) FROM rejected_lines WHERE session_id = ?", (sid,)).fetchone()[0] == 1


def _roots(tmp_path):
    roots = {"personal": tmp_path / "personal", "work": tmp_path / "work"}
    for r in roots.values():
        r.mkdir(parents=True, exist_ok=True)
    return roots


def test_v9_rereads_records_the_old_splitter_dropped(tmp_path):
    roots = _roots(tmp_path)
    sid = "33333333-3333-4333-8333-333333333333"
    path = roots["personal"] / "-proj" / f"{sid}.jsonl"
    path.parent.mkdir()
    rec = lambda t: json.dumps({"type": "user", "message": {"content": t}}, ensure_ascii=False)  # noqa: E731
    path.write_text("\n".join([rec("uno"), rec("dos\u2028tres"), rec("cuatro")]) + "\n", encoding="utf-8")
    clean = roots["personal"] / "-proj" / "aaaaaaaa-0000-0000-0000-000000000001.jsonl"
    clean.write_text(rec("limpio") + "\n")
    db = tmp_path / "funes.db"
    sync(db, roots)
    conn = sqlite3.connect(db)
    # What the old reader left: the U+2028 record dropped, the cursor past it, no v9 marker.
    conn.execute("DELETE FROM messages WHERE session_id = ? AND seq = 1", (sid,))
    conn.execute("DELETE FROM meta WHERE key LIKE 'records:%'")
    conn.commit()
    conn.close()

    assert sync(db, roots).failed_files == 0
    conn = sqlite3.connect(db)
    texts = [r[0] for r in conn.execute("SELECT text FROM messages WHERE session_id = ? ORDER BY seq", (sid,))]
    assert texts == ["uno", "dos\u2028tres", "cuatro"]
    copies = [r[0] for r in conn.execute("SELECT id FROM sessions WHERE id LIKE '_quarantine/pre-v9/%'")]
    assert copies == [f"_quarantine/pre-v9/{sid}"]  # only the damaged row; the clean one is left alone
    assert sync(db, roots).ingested == 0


COUNTEREXAMPLES = {
    "number split mid-token": b"{}\n12\n{}\n",
    "leading spaces before a bad line": b"{}\n  bad\n{}\n",
    "object followed by junk": b"{}junk\n{}\n",
    "crlf and provisional object": b'{"a":1}\r\n{"b":2}\r\n',
    "provisional object with metadata, then junk": b'{}\n{"timestamp":"A","cwd":"x"}junk\n{"cwd":"y"}\n{}\n',
}


@pytest.mark.parametrize("stream", COUNTEREXAMPLES.values(), ids=COUNTEREXAMPLES.keys())
def test_every_cut_and_every_pair_of_cuts_match_a_full_load(tmp_path, stream):
    db, roots = _env(tmp_path, "full")
    _write(roots["personal"], stream)
    sync(db, roots)
    full = _snapshot(db)
    n = 0
    for first in range(len(stream) + 1):
        for second in range(first, len(stream) + 1):
            n += 1
            db, roots = _env(tmp_path, f"c{first}-{second}")
            path = _write(roots["personal"], stream[:first])
            sync(db, roots)
            path.write_bytes(stream[:second])
            sync(db, roots)
            path.write_bytes(stream)
            sync(db, roots)
            assert _snapshot(db) == full, f"cuts at bytes {first} and {second}"
    assert n == (len(stream) + 1) * (len(stream) + 2) // 2


def test_invalid_utf8_is_kept_as_its_exact_bytes(tmp_path):
    db, roots = _env(tmp_path, "u")
    raw = b'{"type": "user", "message": {"content": "caf\xe9"}}'
    _write(roots["personal"], raw + b"\n")
    sync(db, roots)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    assert conn.execute("SELECT reason, raw FROM rejected_lines").fetchall() == [("invalid-utf8", raw)]


@pytest.mark.parametrize("old,new", [(b"\xff\n", b"\xfe\n"), (b"bad\n", b"bad\r\r\n")],
                         ids=["different invalid bytes", "extra carriage return"])
def test_a_move_never_replaces_different_bytes(tmp_path, old, new):
    db, roots = _env(tmp_path, "m")
    sid = "33333333-3333-4333-8333-333333333333"
    first = roots["personal"] / "-proj-a" / f"{sid}.jsonl"
    first.parent.mkdir(parents=True)
    first.write_bytes(old)
    sync(db, roots)
    first.unlink()
    second = roots["personal"] / "-proj-b" / f"{sid}.jsonl"
    second.parent.mkdir(parents=True)
    second.write_bytes(new)
    assert sync(db, roots).failed_files == 1
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT raw FROM rejected_lines WHERE session_id = ?", (sid,)).fetchall() == [
        (old.rstrip(b"\n"),)
    ]


def test_deeply_nested_json_is_rejected_not_fatal(tmp_path):
    db, roots = _env(tmp_path, "d")
    _write(roots["personal"], b"[" * 100_000 + b"\n" + _rec("user", "sigue") + b"\n")
    other = roots["personal"] / "-proj" / "ssss-0002.jsonl"
    other.write_bytes(_rec("user", "otro") + b"\n")
    stats = sync(db, roots)
    assert stats.failed_files == 0
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT reason FROM rejected_lines").fetchall() == [("invalid-json",)]
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2


def test_v9_deferred_return_with_an_existing_v8_copy(tmp_path):
    db, roots = _env(tmp_path, "q")
    sid = "33333333-3333-4333-8333-333333333333"
    path = roots["personal"] / "-proj" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True)
    rec = lambda t: json.dumps({"type": "user", "message": {"content": t}}, ensure_ascii=False)  # noqa: E731
    path.write_text("\n".join([rec("uno"), rec("dos\u2028tres")]) + "\n", encoding="utf-8")
    sync(db, roots)
    conn = sqlite3.connect(db)
    # What v8 left: a pre-v8 copy with the old path format, the U+2028 record dropped,
    # and the file away while the v9 pass ran.
    conn.execute(
        "INSERT INTO sessions (id, source, project_slug, file_path, file_mtime, file_size, message_count, "
        "ingested_at, committed_offset) VALUES (?, 'personal', '-proj', ?, 0, 1, 0, 'x', 1)",
        (f"_quarantine/pre-v8/{sid}", f"_quarantine/pre-v8:{path}"),
    )
    conn.execute("DELETE FROM messages WHERE session_id = ? AND seq = 1", (sid,))
    conn.execute("DELETE FROM meta WHERE key LIKE 'records:%'")
    conn.commit()
    conn.close()
    away = tmp_path / "away.jsonl"
    path.rename(away)
    sync(db, roots)
    away.rename(path)
    path.touch()
    assert sync(db, roots).failed_files == 0
    conn = sqlite3.connect(db)
    texts = [r[0] for r in conn.execute("SELECT text FROM messages WHERE session_id = ? ORDER BY seq", (sid,))]
    assert texts == ["uno", "dos\u2028tres"]
    assert conn.execute("SELECT COUNT(*) FROM sessions WHERE id LIKE '_quarantine/pre-v9/%'").fetchone()[0] == 1


def test_two_copies_of_one_session_get_distinct_ids_and_paths(tmp_path):
    db, roots = _env(tmp_path, "p")
    _write(roots["personal"], _rec("user", "uno") + b"\n")
    sync(db, roots)
    conn = sqlite3.connect(db)
    first = archiver._preserve(conn, "ssss-0001", "personal", "pre-v8")
    second = archiver._preserve(conn, "ssss-0001", "personal", "pre-v8")
    conn.commit()
    assert (first, second) == ("_quarantine/pre-v8/ssss-0001", "_quarantine/pre-v8/ssss-0001~2")
    paths = conn.execute("SELECT file_path FROM sessions WHERE id LIKE '_quarantine/%'").fetchall()
    assert len(set(paths)) == 2


def test_a_move_never_accepts_a_provisional_record_for_a_committed_one(tmp_path):
    db, roots = _env(tmp_path, "pm")
    sid = "33333333-3333-4333-8333-333333333333"
    record = b'{"message":{"content":"onlycopy acme/tools#1"}}'
    first = roots["personal"] / "-proj-a" / f"{sid}.jsonl"
    first.parent.mkdir(parents=True)
    first.write_bytes(b"{}\n" + record + b"\n")
    sync(db, roots)
    first.unlink()
    second = roots["personal"] / "-proj-b" / f"{sid}.jsonl"
    second.parent.mkdir(parents=True)
    second.write_bytes(b"{}\n" + record)  # the same record, not terminated yet
    assert sync(db, roots).failed_files == 1
    second.write_bytes(b"{}\n" + record + b"x")
    sync(db, roots)
    second.unlink()
    sync(db, roots)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = ?", (sid,)).fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM refs WHERE session_id = ?", (sid,)).fetchone()[0] == 1


def test_v9_rebuilds_legacy_seq_gaps_and_metadata(tmp_path):
    db, roots = _env(tmp_path, "lg")
    sid = "33333333-3333-4333-8333-333333333333"
    path = roots["personal"] / "-proj" / f"{sid}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{}\n\n{}\n{"cwd":"first","timestamp":"A"}\n')
    sync(db, roots)
    conn = sqlite3.connect(db)
    # What the v8 readers left: blank line counted in seq, append skipped metadata.
    conn.execute("UPDATE messages SET seq = seq + 1000 WHERE session_id = ? AND seq >= 1", (sid,))
    conn.execute("UPDATE messages SET seq = seq - 999 WHERE session_id = ? AND seq >= 1000", (sid,))
    conn.execute("UPDATE sessions SET cwd = NULL, first_ts = NULL WHERE id = ?", (sid,))
    conn.execute("DELETE FROM meta WHERE key LIKE 'records:%'")
    conn.commit()
    conn.close()
    sync(db, roots)
    conn = sqlite3.connect(db)
    copies = conn.execute("SELECT COUNT(*) FROM sessions WHERE id LIKE '_quarantine/pre-v9/%'").fetchone()[0]
    conn.close()
    assert copies == 1
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT seq FROM messages WHERE session_id = ? ORDER BY seq", (sid,)).fetchall() == [
        (0,), (1,), (2,)
    ]
    assert conn.execute("SELECT cwd, first_ts FROM sessions WHERE id = ?", (sid,)).fetchone() == ("first", "A")


def test_a_rewrite_after_a_provisional_record_keeps_a_copy(tmp_path):
    db, roots = _env(tmp_path, "rw")
    path = _write(roots["personal"], b'{"message":{"content":"onlycopy acme/tools#1"}}\n\xff\n{}')
    sync(db, roots)
    path.write_bytes(b'{"message":{"content":"different long replacement message"}}\n')
    assert sync(db, roots).failed_files == 0
    path.unlink()
    conn = sqlite3.connect(db)
    copy = "_quarantine/replaced/ssss-0001"
    assert [r[0] for r in conn.execute("SELECT text FROM messages WHERE session_id = ? ORDER BY seq", (copy,))] == [
        "onlycopy acme/tools#1", None
    ]
    assert conn.execute("SELECT raw FROM rejected_lines WHERE session_id = ?", (copy,)).fetchall() == [(b"\xff",)]
    assert conn.execute("SELECT COUNT(*) FROM refs WHERE session_id = ?", (copy,)).fetchone()[0] == 1


def test_a_growing_file_after_a_provisional_record_keeps_no_copy(tmp_path):
    db, roots = _env(tmp_path, "gr")
    path = _write(roots["personal"], b'{}\n{"cwd":"x"}')
    sync(db, roots)
    path.write_bytes(b'{}\n{"cwd":"x"}\n{}\n')
    sync(db, roots)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM sessions WHERE id LIKE '_quarantine/%'").fetchone()[0] == 0


def test_a_move_of_an_unterminated_transcript_is_accepted_once_it_grows(tmp_path):
    db, roots = _env(tmp_path, "mu")
    sid = "33333333-3333-4333-8333-333333333333"
    first = roots["personal"] / "-proj-a" / f"{sid}.jsonl"
    first.parent.mkdir(parents=True)
    first.write_bytes(b'{}\n{"cwd":"x"}')
    sync(db, roots)
    second = roots["personal"] / "-proj-b" / f"{sid}.jsonl"
    second.parent.mkdir(parents=True)
    first.rename(second)
    assert sync(db, roots).failed_files == 0  # byte for byte: same provisional record
    with second.open("ab") as f:
        f.write(b' \n{"cwd":"y"}\n')
    assert sync(db, roots).failed_files == 0
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id = ?", (sid,)).fetchone()[0] == 3


def test_a_changed_provisional_record_keeps_a_copy(tmp_path):
    db, roots = _env(tmp_path, "cp")
    path = _write(roots["personal"], b'{}\n{"message":{"content":"provisional only copy"}}')
    sync(db, roots)
    path.write_bytes(b'{}\n{"message":{"content":"something else entirely"}}\n')
    sync(db, roots)
    conn = sqlite3.connect(db)
    texts = conn.execute("SELECT text FROM messages WHERE session_id = '_quarantine/replaced/ssss-0001' "
                         "ORDER BY seq").fetchall()
    assert texts == [(None,), ("provisional only copy",)]


@pytest.mark.parametrize("moved", [False, True], ids=["same path", "after a move"])
@pytest.mark.parametrize("ending", [b"}\n", b"\n"], ids=["line ends later", "line ends right away"])
def test_an_incomplete_extension_keeps_the_provisional_record(tmp_path, moved, ending):
    """Until the line ends the archive keeps the provisional record; then it matches a full load."""
    db, roots = _env(tmp_path, "ix")
    sid = "33333333-3333-4333-8333-333333333333"
    first = roots["personal"] / "-proj-a" / f"{sid}.jsonl"
    first.parent.mkdir(parents=True)
    head = b'{}\n{"message":{"content":"onlycopy acme/tools#1"}}'
    first.write_bytes(head)
    sync(db, roots)
    path = first
    if moved:
        path = roots["personal"] / "-proj-b" / f"{sid}.jsonl"
        path.parent.mkdir(parents=True)
        first.rename(path)
    path.write_bytes(head + b"{")
    assert sync(db, roots).failed_files == 0
    conn = sqlite3.connect(db)
    count = lambda q: conn.execute(q, (sid,)).fetchone()[0]  # noqa: E731
    assert count("SELECT COUNT(*) FROM messages WHERE session_id = ?") == 2
    assert count("SELECT COUNT(*) FROM refs WHERE session_id = ?") == 1
    conn.close()
    path.write_bytes(head + b"{" + ending)
    sync(db, roots)
    full_db, full_roots = _env(tmp_path, "ixfull")
    _write(full_roots["personal"], head + b"{" + ending)
    sync(full_db, full_roots)
    conn = sqlite3.connect(db)
    full = sqlite3.connect(full_db)
    rows = lambda c, sid_: c.execute(  # noqa: E731
        "SELECT seq, raw FROM messages WHERE session_id = ? UNION ALL "
        "SELECT seq, raw FROM rejected_lines WHERE session_id = ? ORDER BY seq", (sid_, sid_)).fetchall()
    assert rows(conn, sid) == rows(full, "ssss-0001")


def test_a_replacement_record_keeps_every_byte_of_the_provisional_one(tmp_path):
    db, roots = _env(tmp_path, "cr")
    sid = "33333333-3333-4333-8333-333333333333"
    first = roots["personal"] / "-proj-a" / f"{sid}.jsonl"
    first.parent.mkdir(parents=True)
    first.write_bytes(b'{}\n{"v":1}\r\r')
    sync(db, roots)
    first.unlink()
    second = roots["personal"] / "-proj-b" / f"{sid}.jsonl"
    second.parent.mkdir(parents=True)
    second.write_bytes(b'{}\n{"v":1}\r\n')
    assert sync(db, roots).failed_files == 1
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT raw FROM messages WHERE session_id = ? AND seq = 1", (sid,)).fetchone() == (
        '{"v":1}\r',
    )


def test_waiting_for_a_provisional_line_keeps_a_passed_deferred_check(tmp_path):
    db, roots = _env(tmp_path, "dw")
    path = _write(roots["personal"], b'{}\n{"cwd":"x"}')
    sync(db, roots)
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO meta VALUES ('deferred:personal:ssss-0001', 'v9')")
    conn.commit()
    conn.close()
    path.write_bytes(b'{}\n{"cwd":"x"}{')
    sync(db, roots)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM meta WHERE key LIKE 'deferred:%'").fetchone()[0] == 0
