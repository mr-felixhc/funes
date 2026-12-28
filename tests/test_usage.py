"""funes usage: token ledger deduplicated by API message id.

Claude Code writes one jsonl line per content block and repeats the message's
`usage` on each, so a per-line sum overcounts (about 2x on a real archive). These
tests pin the dedupe, the grouping and the context-size share.
"""

import json

import pytest

from funes.archiver import sync, usage


def _assistant(mid, block, ts, model="claude-opus-5-5", cr=0, cw=0, inp=0, out=0):
    return json.dumps({
        "type": "assistant",
        "uuid": f"{mid}-{block}",
        "timestamp": ts,
        "cwd": "/home/u/repo",
        "message": {
            "id": mid, "role": "assistant", "model": model,
            "content": [{"type": "text", "text": f"block {block}"}],
            "usage": {"input_tokens": inp, "output_tokens": out,
                      "cache_read_input_tokens": cr, "cache_creation_input_tokens": cw},
        },
    })


def _user(ts):
    return json.dumps({"type": "user", "uuid": "u-" + ts, "timestamp": ts,
                       "message": {"role": "user", "content": "hi"}})


@pytest.fixture
def db(tmp_path):
    personal = tmp_path / "personal"
    work = tmp_path / "work"
    main = personal / "-home-u-repo" / "s-main.jsonl"
    sub = personal / "-home-u-repo" / "s-main" / "subagents" / "agent-1.jsonl"
    other = work / "-home-u-other" / "s-other.jsonl"
    for p in (main, sub, other):
        p.parent.mkdir(parents=True, exist_ok=True)
    main.write_text("\n".join([
        _user("2026-09-01T10:00:00Z"),
        # one API response written as two content-block lines (same id, same usage)
        _assistant("m1", 0, "2026-09-01T10:00:01Z", cr=100_000, cw=1_000, inp=10, out=500),
        _assistant("m1", 1, "2026-09-01T10:00:01Z", cr=100_000, cw=1_000, inp=10, out=500),
        _assistant("m2", 0, "2026-09-02T10:00:00Z", cr=500_000, cw=0, inp=5, out=300),
    ]) + "\n")
    sub.write_text(_assistant("m3", 0, "2026-09-02T11:00:00Z", model="claude-haiku-4-5", cr=20_000, out=100) + "\n")
    other.write_text(_assistant("m4", 0, "2026-10-01T09:00:00Z", cr=50_000, out=50) + "\n")
    path = tmp_path / "f.db"
    sync(path, {"personal": personal, "work": work})
    return path


def _by(rows):
    return {r.key: r for r in rows}


def test_dedupes_repeated_usage_lines(db):
    rows = _by(usage(db, by="source"))
    p = rows["personal"]
    assert p.calls == 3  # m1 once, m2, m3
    assert p.output == 500 + 300 + 100
    assert p.cache_read == 100_000 + 500_000 + 20_000


def test_groups_and_main_vs_subagent(db):
    by_model = _by(usage(db, by="model"))
    assert by_model["claude-haiku-4-5"].calls == 1
    main_only = _by(usage(db, by="source", subagents="exclude"))
    assert main_only["personal"].calls == 2
    only_sub = _by(usage(db, by="source", subagents="only"))
    assert only_sub["personal"].calls == 1 and "work" not in only_sub


def test_context_share_and_hit_rate(db):
    p = _by(usage(db, by="source", subagents="exclude"))["personal"]
    assert p.share_ge_400k == pytest.approx(0.5)  # m2 had 500k context, m1 ~101k
    assert p.hit_rate == pytest.approx((600_000) / (600_000 + 1_000 + 15))


def test_filters_by_date_source_and_project(db):
    assert _by(usage(db, by="month", since="2026-10-01")).keys() == {"2026-10"}
    assert _by(usage(db, by="source", source="work")).keys() == {"work"}
    assert _by(usage(db, by="project", project="other")).keys() == {"-home-u-other"}


def test_rejects_unknown_grouping(db):
    with pytest.raises(ValueError):
        usage(db, by="color")


def test_cli_prints_table_and_json(db, monkeypatch, capsys):
    from funes import cli

    monkeypatch.setenv("FUNES_DB", str(db))
    monkeypatch.setattr("sys.argv", ["funes", "usage", "--by", "source"])
    cli.main()
    out = capsys.readouterr().out
    assert "personal" in out and "counted once" in out
    monkeypatch.setattr("sys.argv", ["funes", "usage", "--by", "model", "--json"])
    cli.main()
    data = json.loads(capsys.readouterr().out)
    assert {d["key"] for d in data} == {"claude-opus-5-5", "claude-haiku-4-5"}


def _sync_files(tmp_path, files):
    personal = tmp_path / "p"
    work = tmp_path / "w"
    work.mkdir(parents=True, exist_ok=True)
    for rel, lines in files.items():
        f = personal / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("\n".join(lines) + "\n")
    path = tmp_path / "x.db"
    sync(path, {"personal": personal, "work": work})
    return path


def test_copy_in_a_subagent_file_belongs_to_the_main_thread(tmp_path):
    resp = _assistant("mx", 0, "2026-09-01T10:00:00Z", cr=1000, out=20)
    db = _sync_files(tmp_path, {
        "-repo/zz-main.jsonl": [resp],
        "-repo/zz-main/subagents/agent-copy.jsonl": [_assistant("my", 0, "2026-09-01T10:05:00Z", out=5), resp],
    })
    assert _by(usage(db, by="source", subagents="exclude"))["personal"].calls == 1
    assert _by(usage(db, by="source", subagents="only"))["personal"].calls == 1  # only its own response


def test_resumed_copy_in_another_project_keeps_the_origin(tmp_path):
    origin = _assistant("mo", 0, "2026-09-01T10:00:00Z", out=20)
    db = _sync_files(tmp_path, {
        "-repo-b/zz-origin.jsonl": [origin],
        # lexically smaller id, later session, other project, same response copied
        "-repo-a/aa-resumed.jsonl": [_user("2026-09-05T09:00:00Z"), origin],
    })
    assert _by(usage(db, by="project")).keys() == {"-repo-b"}


def test_response_spanning_midnight_counts_once_across_windows(tmp_path):
    db = _sync_files(tmp_path, {"-repo/s.jsonl": [
        _assistant("mm", 0, "2026-09-30T23:59:59Z", out=20),
        _assistant("mm", 1, "2026-10-01T00:00:01Z", out=20),
    ]})
    sep = usage(db, by="source", since="2026-09-01", until="2026-10-01")
    octo = usage(db, by="source", since="2026-10-01", until="2026-11-01")
    assert sum(r.calls for r in sep + octo) == 1


def test_missing_message_id_dedupes_copies_by_record_uuid(tmp_path):
    rec = json.loads(_assistant("ignored", 0, "2026-09-01T10:00:00Z", out=20))
    del rec["message"]["id"]
    line = json.dumps(rec)
    db = _sync_files(tmp_path, {"-repo/s1.jsonl": [line], "-repo/s2.jsonl": [_user("2026-09-02T00:00:00Z"), line]})
    total = usage(db, by="source")[0]
    assert (total.calls, total.output) == (1, 20)


def test_streamed_blocks_report_growing_output_take_the_final_count(tmp_path):
    """Early content-block lines carry partial output_tokens; the response's count is the largest."""
    db = _sync_files(tmp_path, {"-repo/s.jsonl": [
        _assistant("ms", 0, "2026-09-01T10:00:00Z", cr=1000, out=5),
        _assistant("ms", 1, "2026-09-01T10:00:02Z", cr=1000, out=480),
    ]})
    assert usage(db, by="source")[0].output == 480


def test_response_longer_than_a_day_keeps_its_final_count_under_a_date_filter(tmp_path):
    db = _sync_files(tmp_path, {"-repo/s.jsonl": [
        _assistant("ml", 0, "2026-09-30T23:59:59Z", out=5),
        _assistant("ml", 1, "2026-10-03T00:00:01Z", out=480),
    ]})
    sep = usage(db, by="source", since="2026-09-01", until="2026-10-01")
    assert sep[0].output == 480
