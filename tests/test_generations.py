"""A rewritten, truncated or recreated source never overwrites what was archived.

The session mirrors the file as it is now; the archived version is kept as a
copy in ``_quarantine/replaced/<id>`` (``~2``, ``~3`` for later ones).
"""

import json
import os
import sqlite3
import time

import pytest

from funes import archiver
from funes.archiver import _frame, recall, sync


def _line(text):
    return json.dumps({"type": "user", "message": {"role": "user", "content": text}})


def _env(tmp_path):
    roots = {"personal": tmp_path / "personal", "work": tmp_path / "work"}
    for root in roots.values():
        root.mkdir()
    path = roots["personal"] / "-proj" / "s1.jsonl"
    path.parent.mkdir()
    return tmp_path / "funes.db", roots, path


def _write(path, *texts):
    path.write_text("".join(_line(t) + "\n" for t in texts))


def _texts(db, session_id="s1"):
    conn = sqlite3.connect(db)
    try:
        return [r[0] for r in conn.execute(
            "SELECT text FROM messages WHERE session_id = ? ORDER BY seq", (session_id,))]
    finally:
        conn.close()


def _copies(db):
    conn = sqlite3.connect(db)
    try:
        return [r[0] for r in conn.execute(
            "SELECT id FROM sessions WHERE substr(id, 1, 12) = '_quarantine/' ORDER BY id")]
    finally:
        conn.close()


def test_plain_growth_keeps_no_copy(tmp_path):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    _write(path, "alpha", "bravo")
    sync(db, roots)
    assert _texts(db) == ["alpha", "bravo"]
    assert _copies(db) == []


def test_rewrite_with_growth_never_archives_a_version_that_did_not_exist(tmp_path):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    _write(path, "bravo", "charlie")
    sync(db, roots)
    assert _texts(db) == ["bravo", "charlie"]
    assert _texts(db, "_quarantine/replaced/s1") == ["alpha"]


def test_rewrite_of_the_last_record_with_growth_keeps_a_copy(tmp_path):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha", "bravo")
    sync(db, roots)
    _write(path, "alpha", "BRAVO", "charlie")
    sync(db, roots)
    assert _texts(db) == ["alpha", "BRAVO", "charlie"]
    assert _texts(db, "_quarantine/replaced/s1") == ["alpha", "bravo"]


def test_truncation_to_zero_keeps_the_archived_version(tmp_path):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha", "bravo")
    sync(db, roots)
    path.write_bytes(b"")
    sync(db, roots)
    assert _texts(db) == []
    assert _texts(db, "_quarantine/replaced/s1") == ["alpha", "bravo"]


def test_same_size_rewrite_keeps_a_copy(tmp_path):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    _write(path, "ALPHA")
    sync(db, roots)
    assert _texts(db) == ["ALPHA"]
    assert _texts(db, "_quarantine/replaced/s1") == ["alpha"]


def test_deletion_keeps_the_session_and_reappearance_continues_it(tmp_path):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    path.unlink()
    sync(db, roots)
    assert _texts(db) == ["alpha"]
    _write(path, "alpha", "bravo")
    sync(db, roots)
    assert _texts(db) == ["alpha", "bravo"]
    assert _copies(db) == []


def test_reappearance_with_other_content_keeps_a_copy(tmp_path):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    path.unlink()
    sync(db, roots)
    _write(path, "zulu")
    sync(db, roots)
    assert _texts(db) == ["zulu"]
    assert _texts(db, "_quarantine/replaced/s1") == ["alpha"]


def test_every_replaced_version_is_kept(tmp_path):
    db, roots, path = _env(tmp_path)
    for version in ("one", "two", "three"):
        _write(path, version)
        sync(db, roots)
    assert _texts(db) == ["three"]
    assert _copies(db) == ["_quarantine/replaced/s1", "_quarantine/replaced/s1~2"]
    assert _texts(db, "_quarantine/replaced/s1") == ["one"]
    assert _texts(db, "_quarantine/replaced/s1~2") == ["two"]


def test_a_rewrite_in_the_middle_of_a_small_file_keeps_a_copy(tmp_path):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha", "bravo", "charlie")
    sync(db, roots)
    _write(path, "alpha", "BRAVO", "charlie", "delta")
    sync(db, roots)
    assert _texts(db) == ["alpha", "BRAVO", "charlie", "delta"]
    assert _texts(db, "_quarantine/replaced/s1") == ["alpha", "bravo", "charlie"]


def test_a_rewrite_in_the_middle_of_a_large_file_that_keeps_both_ends_is_an_append(tmp_path):
    """The documented limit: past the 64 KiB windows only the first and last records are compared."""
    db, roots, path = _env(tmp_path)
    filler = "x" * 40_000
    _write(path, "alpha", "bravo " + filler, "charlie " + filler, "delta")
    sync(db, roots)
    _write(path, "alpha", "BRAVO " + filler, "charlie " + filler, "delta", "echo")
    sync(db, roots)
    assert _texts(db)[1] == "bravo " + filler
    assert _texts(db)[-1] == "echo"
    assert _copies(db) == []


def test_a_replaced_version_is_reachable_by_recall_but_not_in_general_results(tmp_path):
    db, roots, path = _env(tmp_path)
    _write(path, "the original wording")
    sync(db, roots)
    _write(path, "a new wording entirely, longer")
    sync(db, roots)
    assert [s.session_id for s in recall(db, "original")] == []
    hits = recall(db, "original", session="_quarantine/replaced/s1")
    assert [s.session_id for s in hits] == ["_quarantine/replaced/s1"]


def test_rewrite_of_the_first_record_with_growth_keeps_a_copy(tmp_path):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha", "bravo")
    sync(db, roots)
    _write(path, "ALPHA", "bravo", "charlie")  # same length: the last record still ends at the cursor
    sync(db, roots)
    assert _texts(db) == ["ALPHA", "bravo", "charlie"]
    assert _texts(db, "_quarantine/replaced/s1") == ["alpha", "bravo"]


def _rejected_offsets(db, session_id):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(
            "SELECT seq, byte_offset FROM rejected_lines WHERE session_id = ? ORDER BY seq", (session_id,)
        ).fetchall()
    finally:
        conn.close()


def _raws(db, session_id):
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT seq, raw FROM messages WHERE session_id = ? UNION ALL "
            "SELECT seq, raw FROM rejected_lines WHERE session_id = ? ORDER BY seq", (session_id, session_id))
        return [raw if isinstance(raw, bytes) else raw.encode() for _, raw in rows]
    finally:
        conn.close()


_X = b'{"x":1}'
_F = b'{"x":"' + b"a" * 65_536 + b'"}\n'  # one record longer than the edge window
EDGE_CASES = {
    "rejected last record moved, past the windows": (_F + b"\nbad\n", _F + b"bad\n\n{}\n"),
    "rejected line moved to another offset": (b"\nbad\n", b"bad\n\n{}\n"),
    "one record, then a second copy of it past the windows": (
        _X + b"\n" + b"\n" * 70_000,
        _X + b"\n" + b"\n" * (70_000 - len(_X) - 1) + _X + b"\n" + b'{"y":2}\n',
    ),
    "one record left matches both ends": (b"{}\n{}\n", b'{}\n  \n{"x":1}\n'),
    "cursor inside a rewritten record": (b"{}\n{}\n", b'{}\n{"x":1}\n'),
    "crlf normalized before an append": (b"{}\r\n{}\r\n", b'{}\n{}\n{"y":2}\n'),
    "blank lines removed before an append": (b'{}\n\n\n{"a":1}\n', b'{}\n{"a":1}\n{"b":2}\n'),
    "blank-only prefix rewritten": (b"\n\n", b'{"a":1}\n{"b":2}\n'),
    "repeated records": (b'{"a":1}\n{"a":1}\n', b'{"a":1}\n{"a":1}\n{"a":1}\n'),
}


@pytest.mark.parametrize("old,new", EDGE_CASES.values(), ids=EDGE_CASES.keys())
def test_a_changed_file_ends_as_a_full_load_and_keeps_what_it_lost(tmp_path, old, new):
    db, roots, path = _env(tmp_path)
    path.write_bytes(old)
    sync(db, roots)
    path.write_bytes(new)
    sync(db, roots)
    expected = [r.raw for r in _frame(new, 0)[0]]
    assert _raws(db, "s1") == expected
    assert _rejected_offsets(db, "s1") == [(seq, r.offset) for seq, r in enumerate(_frame(new, 0)[0]) if r.obj is None]
    before = [r.raw for r in _frame(old, 0)[0]]
    if expected[: len(before)] == before:
        assert _copies(db) == []
    else:
        assert _raws(db, "_quarantine/replaced/s1") == before


def test_a_null_cursor_never_skips_the_check(tmp_path):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE sessions SET committed_offset = NULL")  # a pre-v6 row, checked by no copy
    conn.commit()
    conn.close()
    _write(path, "bravo")
    sync(db, roots)
    assert _texts(db) == ["bravo"]
    assert _texts(db, "_quarantine/replaced/s1") == ["alpha"]


def test_a_file_replaced_between_check_and_read_is_not_mixed_in(tmp_path, monkeypatch):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    _write(path, "alpha", "bravo")
    replacement = path.with_suffix(".new")
    _write(replacement, "bravo", "delta")
    assert replacement.stat().st_size == path.stat().st_size
    real = archiver._edges_intact

    def replace_after_check(*args):
        result = real(*args)
        if replacement.exists():
            os.replace(replacement, path)
        return result

    monkeypatch.setattr(archiver, "_edges_intact", replace_after_check)
    sync(db, roots)
    monkeypatch.undo()
    # The unlink moved the checked inode's ctime: the append is dropped and the
    # new file is read whole. Never alpha, delta.
    assert _texts(db) == ["bravo", "delta"]
    assert _texts(db, "_quarantine/replaced/s1") == ["alpha"]


def test_a_file_overwritten_in_place_while_read_is_not_mixed_in(tmp_path, monkeypatch):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    _write(path, "alpha", "bravo")
    rewritten = "".join(_line(t) + "\n" for t in ("bravo", "delta")).encode()
    assert len(rewritten) == path.stat().st_size
    real = archiver._edges_intact

    def overwrite_after_check(*args):
        result = real(*args)
        with path.open("r+b") as f:  # same inode, same size
            f.write(rewritten)
        return result

    monkeypatch.setattr(archiver, "_edges_intact", overwrite_after_check)
    sync(db, roots)
    monkeypatch.undo()
    assert _texts(db) == ["bravo", "delta"]
    assert _texts(db, "_quarantine/replaced/s1") == ["alpha"]


def test_a_same_size_recreation_with_the_old_mtime_keeps_a_copy(tmp_path):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    old = path.stat()
    path.unlink()
    _write(path, "bravo")
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    assert (path.stat().st_size, path.stat().st_mtime) == (old.st_size, old.st_mtime)
    sync(db, roots)
    assert _texts(db) == ["bravo"]
    assert _texts(db, "_quarantine/replaced/s1") == ["alpha"]


def test_rows_from_before_v10_are_trusted_once_and_stamped(tmp_path):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE sessions SET file_stamp = NULL")
    conn.commit()
    conn.close()
    assert sync(db, roots).unchanged == 1
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT file_stamp FROM sessions").fetchone()[0] is not None
    conn.close()
    assert sync(db, roots).unchanged == 1


def _set_stamp(db, stamp):
    conn = sqlite3.connect(db)
    conn.execute("UPDATE sessions SET file_stamp = ?", (stamp,))
    conn.commit()
    conn.close()


def test_the_stamp_leaves_out_the_device_number(tmp_path):
    """btrfs gives a subvolume a new anonymous device number on a reboot."""
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    st = path.stat()
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT file_stamp FROM sessions").fetchone()[0] == f"{st.st_ino}:{st.st_ctime_ns}"
    conn.close()


def test_an_old_stamp_with_another_device_number_is_still_unchanged(tmp_path):
    """A stamp from before the device number was dropped must not make every file look changed."""
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    st = path.stat()
    _set_stamp(db, f"{st.st_dev + 1}:{st.st_ino}:{st.st_ctime_ns}")
    stats = sync(db, roots)
    assert (stats.unchanged, stats.ingested) == (1, 0)


def test_an_old_stamp_of_another_inode_is_a_change(tmp_path):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    st = path.stat()
    _set_stamp(db, f"{st.st_dev}:{st.st_ino + 1}:{st.st_ctime_ns}")
    assert sync(db, roots).unchanged == 0


@pytest.mark.parametrize("legacy", [False, True], ids=["ino:ctime", "dev:ino:ctime"])
def test_a_new_ctime_alone_is_a_change(tmp_path, legacy):
    """Same inode, size and mtime: only ctime tells the rewrite apart."""
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    old = path.stat()
    if legacy:
        _set_stamp(db, f"{old.st_dev}:{old.st_ino}:{old.st_ctime_ns}")
    time.sleep(0.05)
    with path.open("r+b") as f:
        data = f.read()
        f.seek(0)
        f.write(data.replace(b"alpha", b"ALPHA"))
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    new = path.stat()
    assert (new.st_ino, new.st_size, new.st_mtime_ns) == (old.st_ino, old.st_size, old.st_mtime_ns)
    assert new.st_ctime_ns != old.st_ctime_ns, "precondition: the rewrite moved ctime"

    sync(db, roots)

    assert _texts(db) == ["ALPHA"]
    assert _texts(db, "_quarantine/replaced/s1") == ["alpha"]


@pytest.mark.parametrize("unstamped", [False, True], ids=["stamped", "before-v10"])
def test_a_large_file_recreated_on_another_inode_is_not_an_append(tmp_path, unstamped):
    """Its edges may match, but a new inode is a new file: it is read whole."""
    db, roots, path = _env(tmp_path)
    filler = "x" * 40_000
    _write(path, "alpha", "bravo " + filler, "charlie " + filler, "delta")
    sync(db, roots)
    if unstamped:
        _set_stamp(db, None)
    old_ino = path.stat().st_ino
    fresh = path.with_name(path.name + ".new")
    _write(fresh, "alpha", "BRAVO " + filler, "charlie " + filler, "delta", "echo")
    os.replace(fresh, path)
    assert path.stat().st_ino != old_ino, "precondition: another inode"

    sync(db, roots)

    assert _texts(db)[1] == "BRAVO " + filler
    assert _texts(db)[-1] == "echo"


def test_recall_of_a_copy_offers_no_resume(tmp_path, monkeypatch, capsys):
    from funes import cli

    db, roots, path = _env(tmp_path)
    record = lambda text: json.dumps({"type": "user", "cwd": "/proj", "message": {"content": text}})  # noqa: E731
    path.write_text(record("the original wording") + "\n")
    sync(db, roots)
    path.write_text(record("a new wording entirely, longer") + "\n")
    sync(db, roots)
    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    monkeypatch.setattr("sys.argv", ["funes", "recall", "original", "--session", "_quarantine/replaced/s1"])
    cli.main()
    out = capsys.readouterr().out
    assert "_quarantine/replaced/s1" in out
    assert "claude --resume" not in out
    assert "not a resumable session" in out


def test_an_unstamped_row_is_checked_before_it_is_stamped(tmp_path):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE sessions SET file_stamp = NULL")  # archived before v10
    conn.commit()
    conn.close()
    old = path.stat()
    path.unlink()
    _write(path, "bravo")
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    sync(db, roots)
    assert _texts(db) == ["bravo"]
    assert _texts(db, "_quarantine/replaced/s1") == ["alpha"]


def _overwrite(path, data):
    with path.open("r+b") as w:  # same inode, same size
        w.write(data)


def _append(path, data):
    with path.open("ab") as w:
        w.write(data)


def _race(monkeypatch, path, *writers):
    """Each of the next whole-file reads reads half, lets the next writer run, then reads the rest."""
    real = archiver._pread_exact
    pending = list(writers)

    def racing(fd, length, offset):
        if not pending or offset != 0 or length != path.stat().st_size or length < 2:
            return real(fd, length, offset)
        first = real(fd, length // 2, 0)
        pending.pop(0)()
        return first + real(fd, length - length // 2, length // 2)

    monkeypatch.setattr(archiver, "_pread_exact", racing)


def test_a_full_read_that_races_an_in_place_rewrite_stores_nothing_mixed(tmp_path, monkeypatch):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha", "cello")
    sync(db, roots)
    rewritten = "".join(_line(t) + "\n" for t in ("bravo", "delta")).encode()
    assert len(rewritten) == path.stat().st_size
    path.write_bytes(path.read_bytes())  # same bytes, new ctime: the full path runs
    _race(monkeypatch, path, lambda: _overwrite(path, rewritten))
    sync(db, roots)
    monkeypatch.undo()
    # The busy read is dropped and repeated: the quiet one is the new version.
    assert _texts(db) == ["bravo", "delta"]
    assert _texts(db, "_quarantine/replaced/s1") == ["alpha", "cello"]


def test_a_rewrite_spread_over_two_reads_is_never_stored(tmp_path, monkeypatch):
    """The writer changes the second half during one read and the first half during the next."""
    db, roots, path = _env(tmp_path)
    _write(path, "alpha", "cello")
    sync(db, roots)
    old = path.read_bytes()
    new = "".join(_line(t) + "\n" for t in ("bravo", "delta")).encode()
    assert len(new) == len(old)
    half = len(old) // 2
    path.write_bytes(old)  # same bytes, new ctime: the full path runs

    def second_half():
        with path.open("r+b") as w:
            w.seek(half)
            w.write(new[half:])

    def first_half():
        with path.open("r+b") as w:
            w.write(new[:half])

    _race(monkeypatch, path, second_half, first_half)
    sync(db, roots)
    monkeypatch.undo()
    assert _texts(db) == ["bravo", "delta"]  # never alpha, delta
    assert _texts(db, "_quarantine/replaced/s1") == ["alpha", "cello"]
    assert _copies(db) == ["_quarantine/replaced/s1"]


def test_a_file_never_quiet_while_read_is_left_as_archived(tmp_path, monkeypatch):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha", "cello")
    sync(db, roots)
    path.write_bytes(path.read_bytes())
    busy = [lambda: os.utime(path)] * archiver._SETTLE_TRIES
    _race(monkeypatch, path, *busy)
    assert sync(db, roots).ingested == 0
    monkeypatch.undo()
    assert _texts(db) == ["alpha", "cello"]
    assert _copies(db) == []


def test_a_replacement_of_another_size_after_the_check_is_read_whole_next(tmp_path, monkeypatch):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    _write(path, "alpha", "bravo")
    replacement = path.with_suffix(".new")
    _write(replacement, "zulu " * 40)
    real = archiver._edges_intact

    def replace_after_check(*args):
        result = real(*args)
        if replacement.exists():
            os.replace(replacement, path)
        return result

    monkeypatch.setattr(archiver, "_edges_intact", replace_after_check)
    sync(db, roots)
    monkeypatch.undo()
    assert _texts(db) == ["zulu " * 40]  # read whole, at its own size
    assert _texts(db, "_quarantine/replaced/s1") == ["alpha"]


def test_an_unstamped_row_with_a_moved_rejected_line_is_rebuilt(tmp_path):
    db, roots, path = _env(tmp_path)
    path.write_bytes(b"\nbad\n")
    sync(db, roots)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE sessions SET file_stamp = NULL")  # archived before v10
    conn.commit()
    conn.close()
    old = path.stat()
    path.write_bytes(b"bad\n\n")  # same size, same records, another offset
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    sync(db, roots)
    assert _rejected_offsets(db, "s1") == [(0, 0)]


def test_an_append_during_a_full_read_is_not_a_rewrite(tmp_path, monkeypatch):
    """A live transcript grows while it is read: the bytes read are still the file's."""
    db, roots, path = _env(tmp_path)
    _write(path, "alpha", "cello")
    sync(db, roots)
    path.write_bytes(path.read_bytes())  # same bytes, new ctime: the full path runs
    _race(monkeypatch, path, lambda: _append(path, (_line("delta") + "\n").encode()))
    assert sync(db, roots).ingested == 1  # not deferred: the quiet retry read it whole
    monkeypatch.undo()
    assert _texts(db) == ["alpha", "cello", "delta"]  # at the retry's own size
    assert _copies(db) == []
    assert sync(db, roots).ingested == 0


def test_bytes_buffered_before_a_rewrite_never_join_bytes_read_after_it(tmp_path, monkeypatch):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    head = (_line("alpha") + "\n").encode()
    pad = 8192 - len(head) - len(_line("bravo") + "\n")
    bravo = (_line("bravo" + "." * pad) + "\n").encode()
    assert len(head + bravo) == 8192  # the second record ends at a read-buffer boundary
    path.write_bytes(head + bravo + (_line("cello") + "\n").encode())
    rewritten = head + (_line("delta" + "." * pad) + "\n").encode() + (_line("eagle") + "\n").encode()
    assert len(rewritten) == path.stat().st_size
    real = archiver._edges_intact
    state = {"done": False}

    def rewrite_after_check(*args):
        result = real(*args)
        if not state["done"]:
            state["done"] = True
            _overwrite(path, rewritten)
        return result

    monkeypatch.setattr(archiver, "_edges_intact", rewrite_after_check)
    sync(db, roots)
    monkeypatch.undo()
    assert [t[:5] for t in _texts(db)] == ["alpha", "delta", "eagle"]
    assert _copies(db) == []


def test_a_file_that_grows_by_a_rewrite_during_a_read_is_read_at_its_new_size(tmp_path, monkeypatch):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha", "cello")
    sync(db, roots)
    old = path.read_bytes()
    path.write_bytes(old)  # same bytes, new ctime: the full path runs
    _race(monkeypatch, path, lambda: path.write_bytes(b"\n\n" + old))
    assert sync(db, roots).ingested == 1
    monkeypatch.undo()
    assert _texts(db) == ["alpha", "cello"]
    assert _copies(db) == []  # same records: nothing was replaced
    assert sync(db, roots).ingested == 0


def test_a_file_replaced_by_a_larger_one_during_a_read_is_read_whole(tmp_path, monkeypatch):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha", "cello")
    sync(db, roots)
    old = path.read_bytes()
    path.write_bytes(old)
    bigger = (_line("zulu " * 30) + "\n").encode()
    assert len(bigger) > len(old)
    _race(monkeypatch, path, lambda: path.write_bytes(bigger))
    sync(db, roots)
    monkeypatch.undo()
    assert _texts(db) == ["zulu " * 30]
    assert _texts(db, "_quarantine/replaced/s1") == ["alpha", "cello"]
    assert sync(db, roots).ingested == 0


def test_a_deferred_repair_whose_read_waits_keeps_one_copy(tmp_path, monkeypatch):
    db, roots, path = _env(tmp_path)
    _write(path, "alpha")
    sync(db, roots)
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO meta VALUES ('deferred:personal:s1', 'v9')")
    conn.commit()
    conn.close()
    _write(path, "bravo")
    _race(monkeypatch, path, *[lambda: os.utime(path)] * archiver._SETTLE_TRIES)
    assert sync(db, roots).ingested == 0  # repaired and copied, the read waits
    monkeypatch.undo()
    sync(db, roots)
    assert _texts(db) == ["bravo"]
    assert _copies(db) == ["_quarantine/pre-v9/s1"]
