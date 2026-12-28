"""recall reads only the messages it returns, and returns what the one-pass version did.

The reference below is the selection rule applied to every match loaded into
Python: sessions with any match that is not a dump first, then by matches, then
most recent, then session id and source; inside a session, by bm25 with dumps pushed down, then
seq. recall must agree with it on a random corpus with many ties.
"""

import json
import random
import sqlite3
import tracemalloc

import pytest

from funes.archiver import _DUMP_PENALTY, _DUMP_SQL, _SPACE, _is_dump, recall, sync

WORDS = ["cache", "redis", "deploy", "logout", "ttl", "queue", "worker", "config", "timeout", "retry", "index", "query"]


def _write(root, project, sid, texts, stamp):
    d = root / project
    d.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps({"type": "user", "cwd": "/w", "timestamp": f"{stamp}:{i:02d}Z",
                    "message": {"role": "user", "content": t}})
        for i, t in enumerate(texts)
    ]
    (d / f"{sid}.jsonl").write_text("\n".join(lines) + "\n")


@pytest.fixture(scope="module")
def corpus(tmp_path_factory):
    rng = random.Random(11)
    base = tmp_path_factory.mktemp("rc")
    root = base / "projects"
    for n in range(40):
        texts = []
        for _ in range(rng.randint(3, 30)):
            words = " ".join(rng.choice(WORDS) for _ in range(rng.randint(1, 8)))
            texts.append('{"dump": "' + words + '"}' if rng.random() < 0.25 else words)
        # few distinct stamps, so equal match counts often tie on last_ts too
        stamp = f"2026-0{rng.randint(1, 3)}-01T10:{rng.choice([0, 0, 30]):02d}"
        _write(root, f"-p{n % 3}", f"s{n:02d}", texts, stamp)
    db = base / "funes.db"
    sync(db, {"personal": root})
    return db


def _reference(db, query, project, sessions, per_session):
    conn = sqlite3.connect(db)
    rows = conn.execute(
        """
        WITH fts AS MATERIALIZED (SELECT rowid, bm25(messages_fts) AS rank FROM messages_fts
                                  WHERE messages_fts MATCH ?)
        SELECT m.session_id, m.source, s.last_ts, m.seq, m.text, fts.rank
        FROM fts JOIN messages m ON m.rowid = fts.rowid
        JOIN sessions s ON s.id = m.session_id AND s.source = m.source
        WHERE (? IS NULL OR s.project_slug LIKE '%' || ? || '%')
        """,
        (query, project, project),
    ).fetchall()
    conn.close()
    groups, last = {}, {}
    for sid, src, last_ts, seq, text, rank in rows:
        groups.setdefault((sid, src), []).append((rank + (_DUMP_PENALTY if _is_dump(text) else 0), seq, text))
        last[(sid, src)] = last_ts or ""
    keys = sorted(groups, key=lambda k: (k[0], k[1]))
    keys = sorted(keys, key=lambda k: last[k], reverse=True)
    keys = sorted(keys, key=lambda k: len(groups[k]), reverse=True)
    keys = sorted(keys, key=lambda k: any(not _is_dump(t) for _, _, t in groups[k]), reverse=True)[:sessions]
    out = []
    for k in keys:
        top = sorted(groups[k])[:per_session]
        out.append((k[0], len(groups[k]), [(seq, text) for _, seq, text in sorted(top, key=lambda m: m[1])]))
    return out


@pytest.mark.parametrize("query", ["cache", "redis AND ttl", "deploy OR logout", "worker NOT queue", "retr*"])
@pytest.mark.parametrize("project", [None, "p1"])
@pytest.mark.parametrize(("sessions", "per_session"), [(1, 1), (3, 2), (50, 8)])
def test_matches_the_one_pass_selection(corpus, query, project, sessions, per_session):
    got = [
        (r.session_id, r.total_hits, [(m.seq, m.text) for m in r.messages])
        for r in recall(corpus, query, project=project, sessions=sessions, per_session=per_session)
    ]
    assert got == _reference(corpus, query, project, sessions, per_session)


def test_reads_only_the_messages_it_returns(tmp_path):
    # The worst case measured: one session, 3,000 matches of ~2 KiB each, one returned.
    text = "cache " + "x" * 2048
    _write(tmp_path / "projects", "-p", "big", [text] * 3000, "2026-01-01T10:00")
    db = tmp_path / "funes.db"
    sync(db, {"personal": tmp_path / "projects"})
    tracemalloc.start()
    found = recall(db, "cache", sessions=1, per_session=1)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert found[0].total_hits == 3000 and len(found[0].messages) == 1
    assert peak < 1 << 20  # the one-pass version held every match: ~7 MiB here


@pytest.mark.parametrize(("sessions", "per_session"), [(0, 1), (1, 0), (-1, 3)])
def test_limits_below_one_are_refused(corpus, sessions, per_session):
    with pytest.raises(ValueError):
        recall(corpus, "cache", sessions=sessions, per_session=per_session)


def test_ties_break_on_seq_and_session_id(tmp_path):
    root = tmp_path / "projects"
    for sid in ("tie-b", "tie-a", "tie-c"):  # same text, same count, same last_ts
        _write(root, "-p", sid, ["cache warm"] * 5, "2026-01-01T10:00")
    db = tmp_path / "funes.db"
    sync(db, {"personal": root})
    found = recall(db, "cache", sessions=2, per_session=2)
    assert [r.session_id for r in found] == ["tie-a", "tie-b"]
    assert [[m.seq for m in r.messages] for r in found] == [[0, 1], [0, 1]]


@pytest.mark.parametrize("text", [
    "", "plain words", '{"a": 1}', "   [1, 2]", "\n\t {x", "\u00a0\u2003[x", "\u200b[x",
    "x ########## y", 'a "fields" b', "PVTI_1", "itemId", "itemid", "#########", "text [not first",
    "\x1c\x1d[sep", "\u3000{ideographic", "\ufeff{bom",
])
def test_the_sql_dump_test_agrees_with_the_regex(text):
    conn = sqlite3.connect(":memory:")
    sql = "SELECT " + _DUMP_SQL.format(t="t") + " FROM (SELECT ? AS t)"
    (got,) = conn.execute(sql, (_SPACE, text)).fetchone()  # the expression's ? comes first
    assert bool(got) == _is_dump(text)


def test_a_sync_between_resolving_and_reading_is_not_seen(tmp_path, monkeypatch):
    from funes import archiver

    root = tmp_path / "projects"
    _write(root, "-p", "snap", ["cache one"], "2026-01-01T10:00")
    db = tmp_path / "funes.db"
    sync(db, {"personal": root})
    resolve = archiver._one_session

    def resolve_then_sync(conn, *args):
        found = resolve(conn, *args)
        _write(root, "-p", "snap", ["cache one", "cache two"], "2026-01-01T10:00")
        sync(db, {"personal": root})  # commits from another connection
        return found

    monkeypatch.setattr(archiver, "_one_session", resolve_then_sync)
    (found,) = recall(db, "cache", session="snap")
    assert found.total_hits == len(found.messages) == 1
    assert len(recall(db, "cache", session="snap")[0].messages) == 2  # the next call sees it


@pytest.mark.parametrize("filters", [{"project": "missing"}, {"source": "work"}, {}])
def test_an_invalid_query_is_an_error_even_when_nothing_could_match(corpus, tmp_path, filters):
    conn = sqlite3.connect(corpus)
    conn.execute("ANALYZE")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="invalid FTS5 query"):
        recall(corpus, "redis AND", **filters)
    empty = tmp_path / "empty.db"
    sync(empty, {"personal": tmp_path / "none"})
    with pytest.raises(ValueError, match="invalid FTS5 query"):
        recall(empty, "redis AND", **filters)


def test_a_large_discarded_dump_does_not_reach_python(tmp_path):
    big = '{"dump": "' + "cache " * 700_000 + '"}'  # ~4 MiB, matches, loses to the answer
    _write(tmp_path / "projects", "-p", "mix", ["cache answer", big], "2026-01-01T10:00")
    db = tmp_path / "funes.db"
    sync(db, {"personal": tmp_path / "projects"})
    tracemalloc.start()
    (found,) = recall(db, "cache", sessions=1, per_session=1)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert [m.text for m in found.messages] == ["cache answer"]
    assert peak < 1 << 20


def test_limits_past_sqlite_integers_mean_everything(corpus):
    huge = 2**63
    assert recall(corpus, "cache", sessions=huge, per_session=huge) == recall(
        corpus, "cache", sessions=1000, per_session=1000
    )


def test_the_same_session_id_in_both_profiles_stays_two_sessions(tmp_path):
    for source, text in (("personal", "cache from personal"), ("work", "cache from work")):
        _write(tmp_path / source, "-p", "same-id", [text, text + " again"], "2026-01-01T10:00")
    db = tmp_path / "funes.db"
    sync(db, {"personal": tmp_path / "personal", "work": tmp_path / "work"})
    found = recall(db, "cache", sessions=5, per_session=1)
    assert [(r.session_id, r.source, r.total_hits) for r in found] == [
        ("same-id", "personal", 2), ("same-id", "work", 2),
    ]
    assert [r.messages[0].text.split()[2] for r in found] == ["personal", "work"]


def test_the_whitespace_set_is_every_isspace_character():
    assert set(_SPACE) == {c for c in map(chr, range(0x110000)) if c.isspace()}
