"""Deep recall: top-K relevant messages per session, not one bm25 snippet.

Regression coverage for shallow recall: a rich session
got collapsed to a single short, dense (often config) snippet, hiding the
narrative that actually answered the question.
"""

import json

import pytest

from funes.archiver import recall, search, sync


def _line(role, text, seq):
    return json.dumps(
        {
            "type": role,
            "uuid": f"u{seq}",
            "parentUuid": None,
            "timestamp": f"2026-06-11T10:00:{seq:02d}Z",
            "cwd": "/home/dev/work/acme",
            "gitBranch": "main",
            "message": {"role": role, "content": [{"type": "text", "text": text}]},
        }
    )


def _write_session(root, slug, session_id, texts):
    project = root / slug
    project.mkdir(parents=True, exist_ok=True)
    path = project / f"{session_id}.jsonl"
    path.write_text(
        "\n".join(_line(role, text, i) for i, (role, text) in enumerate(texts)) + "\n"
    )
    return path


@pytest.fixture
def roots(tmp_path):
    personal = tmp_path / "personal"
    work = tmp_path / "work"
    personal.mkdir()
    work.mkdir()
    return {"personal": personal, "work": work}


# The bug, encoded: a dense config line outranks the narrative under bm25, so
# the single search() snippet shows config; recall must surface the narrative.
def test_recall_surfaces_narrative_that_search_snippet_misses(tmp_path, roots):
    db = tmp_path / "f.db"
    _write_session(
        roots["personal"], "-work-acme", "sid-1",
        [
            ("user", "domain domain domain field config values P1 P2"),
            ("assistant",
             "The nightly export kept failing because the domain of the "
             "report server changed and the old certificate no longer matched, "
             "so every retry started from scratch."),
        ],
    )
    sync(db, roots)

    snippet = search(db, "domain")[0].snippet or ""
    assert "P1 P2" in snippet  # search shows the dense config line
    assert "kept failing" not in snippet

    res = recall(db, "domain", per_session=5)
    assert len(res) == 1
    joined = " ".join(m.text for m in res[0].messages)
    assert "kept failing" in joined  # recall surfaces the narrative
    assert res[0].total_hits == 2


def test_recall_deprioritizes_dumps(tmp_path, roots):
    db = tmp_path / "f.db"
    _write_session(
        roots["personal"], "-work-acme", "sid-1",
        [
            ("user", '{"settings":{"report domain":"X"}} domain domain domain'),
            ("assistant",
             "The export kept failing after the report server moved to a new "
             "domain, until we renewed its certificate."),
        ],
    )
    sync(db, roots)
    res = recall(db, "domain", per_session=1)
    # at K=1 the narrative must beat the short, dense JSON dump
    assert "kept failing" in res[0].messages[0].text


def test_recall_orders_messages_by_seq(tmp_path, roots):
    db = tmp_path / "f.db"
    _write_session(
        roots["personal"], "-work-acme", "sid-1",
        [
            ("user", "first domain mention"),
            ("assistant", "second domain mention"),
            ("user", "third domain mention"),
        ],
    )
    sync(db, roots)
    res = recall(db, "domain", per_session=5)
    seqs = [m.seq for m in res[0].messages]
    assert seqs == sorted(seqs)


def test_recall_filters_by_session(tmp_path, roots):
    db = tmp_path / "f.db"
    _write_session(roots["personal"], "-a", "sid-aaa", [("user", "domain here")])
    _write_session(roots["personal"], "-b", "sid-bbb", [("user", "domain there")])
    sync(db, roots)
    res = recall(db, "domain", session="sid-bbb")
    assert len(res) == 1 and res[0].session_id == "sid-bbb"


def test_recall_limits_number_of_sessions(tmp_path, roots):
    db = tmp_path / "f.db"
    _write_session(roots["personal"], "-a", "sid-a", [("user", "domain " * 5)])
    _write_session(roots["personal"], "-b", "sid-b", [("user", "domain " * 3)])
    _write_session(roots["personal"], "-c", "sid-c", [("user", "domain " * 1)])
    sync(db, roots)
    res = recall(db, "domain", sessions=2)
    assert len(res) == 2  # only the top-2 sessions by hit count


def test_recall_sanitizes_like_search(tmp_path, roots):
    """`read-only AND dev` is malformed FTS5; search sanitized it, recall phrase-quoted it and found nothing."""
    _write_session(roots["personal"], "-p", "s-ro", [("user", "make the read-only replica the dev default")])
    db = tmp_path / "f.db"
    sync(db, roots)
    assert search(db, "read-only AND dev")
    assert recall(db, "read-only AND dev")


def test_recall_unparseable_query_raises(tmp_path, roots):
    _write_session(roots["personal"], "-p", "s-x", [("user", "anything")])
    db = tmp_path / "f.db"
    sync(db, roots)
    with pytest.raises(ValueError):
        recall(db, "AND OR NOT")


def test_recall_cli_shows_decisive_text_and_marks_truncation(tmp_path, roots, monkeypatch, capsys):
    from funes import cli

    decision = "DECISION: keep the alias for one release"
    long_text = "context " * 40 + decision  # decisive part sits past char 280
    huge = "dump line " * 400  # 4000 chars
    _write_session(roots["personal"], "-p", "s-cli", [("user", long_text), ("assistant", "alias " + huge)])
    db = tmp_path / "f.db"
    sync(db, roots)
    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    monkeypatch.setattr("sys.argv", ["funes", "recall", "alias", "--k", "5"])
    cli.main()
    out = capsys.readouterr().out
    assert decision in out
    assert "more chars" in out  # the 4000-char message is cut with a visible marker
    monkeypatch.setattr("sys.argv", ["funes", "recall", "alias", "--k", "5", "--max-chars", "0"])
    cli.main()
    assert "more chars" not in capsys.readouterr().out
