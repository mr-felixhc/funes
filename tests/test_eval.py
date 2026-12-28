"""The retrieval eval (eval/run.py) reproduces its committed results.

A change to search or recall ranking shows up here as a diff against
eval/results.json: rerun `uv run python eval/run.py --json > eval/results.json`
and commit the new numbers with the change that moved them, so the effect is
reviewed instead of absorbed.
"""

import importlib.util
import json
import tempfile
from pathlib import Path

EVAL = Path(__file__).resolve().parents[1] / "eval"


def _module():
    spec = importlib.util.spec_from_file_location("funes_eval", EVAL / "run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_results_match_the_committed_file():
    assert _module().run() == json.loads((EVAL / "results.json").read_text())


def test_first_rank_counts_only_within_depth():
    ev = _module()
    ranked = [f"s{i}" for i in range(1, 20)]
    assert ev.first_rank(ranked, ["s3", "s7"]) == 3
    assert ev.first_rank(ranked, [f"s{ev.DEPTH}"]) == ev.DEPTH
    assert ev.first_rank(ranked, [f"s{ev.DEPTH + 1}"]) is None
    assert ev.first_rank([], ["s1"]) is None


def _q05(ev):
    return [q for q in ev.load(EVAL / "queries.toml", "query") if q["id"] == "q05"]


def test_the_time_cut_keeps_a_later_recap_out():
    # The June retro restates the decision. Before it existed the query matches
    # nothing; asked after it, the retro is the only match. The judgement stays
    # as frozen: the retro is not counted as the answer either way.
    ev = _module()
    sessions = ev.load(EVAL / "corpus.toml", "session")
    with tempfile.TemporaryDirectory() as tmp:
        cut = ev.evaluate(sessions, _q05(ev), Path(tmp) / "cut")["queries"][0]
        late = [dict(_q05(ev)[0], asked="2099-01-01")]
        uncut = ev.evaluate(sessions, late, Path(tmp) / "uncut")["queries"][0]
    assert cut["search_top"] == cut["recall_top"] == []
    assert uncut["search_top"] == uncut["recall_top"] == ["shop-retro-june"]
    assert cut["search"] is uncut["search"] is None


def test_a_later_session_cannot_move_an_earlier_ranking():
    # bm25 uses corpus-wide statistics: a session from after every question,
    # full of one query term, must still leave every result as it was.
    ev = _module()
    sessions = ev.load(EVAL / "corpus.toml", "session")
    queries = ev.load(EVAL / "queries.toml", "query")
    future = {
        "id": "shop-future-noise",
        "project": "-home-dev-shop",
        "start": "2099-01-01T00:00:00Z",
        "messages": [["user", "redis"]] * 11 + [["user", "gather extractor postgres upgrade"]],
    }
    with tempfile.TemporaryDirectory() as tmp:
        with_future = ev.evaluate(sessions + [future], queries, Path(tmp))
    assert with_future == json.loads((EVAL / "results.json").read_text())


def test_scores_at_the_rank_boundaries():
    ev = _module()
    assert (ev.TOP, ev.DEPTH) == (5, 10)
    rows = [
        {"kind": "search", "search": r, "recall": r} for r in (1, 5, 6, 10, 11, None)
    ] + [{"kind": "anchored", "refs": 1}, {"kind": "unarchived", "returned": 0}]
    summary = ev.summarize(rows)
    assert summary["scored"] == 6
    assert summary["search"]["recall@5"] == 2  # ranks 1 and 5; 6 is outside
    # 1 + 1/5 + 1/6 + 1/10, with 11 past the depth and None counting 0
    assert summary["search"]["mrr@10"] == round((1 + 1 / 5 + 1 / 6 + 1 / 10) / 6, 3)


def test_the_chosen_variant_ranks_as_recall_does():
    # eval/variants.py judges rules outside funes; its rule C must be what recall does.
    spec = importlib.util.spec_from_file_location("funes_variants", EVAL / "variants.py")
    variants = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(variants)
    chosen = variants.measure()["C  any prose match, then matches"]
    committed = json.loads((EVAL / "results.json").read_text())["queries"]
    assert chosen == {q["id"]: q["recall"] for q in committed if q["kind"] == "search"}


def test_duplicate_question_ids_are_refused():
    ev = _module()
    queries = ev.load(EVAL / "queries.toml", "query")
    twice = queries + [dict(queries[4], id=queries[0]["id"])]
    with tempfile.TemporaryDirectory() as tmp:
        try:
            ev.evaluate([], twice, Path(tmp))
        except ValueError as e:
            assert "q01" in str(e)
        else:
            raise AssertionError("a duplicate id was accepted")


def test_every_judged_session_exists():
    ev = _module()
    ids = {s["id"] for s in ev.load(EVAL / "corpus.toml", "session")}
    for q in ev.load(EVAL / "queries.toml", "query"):
        assert set(q["relevant"]) <= ids, q["id"]
        assert (q["kind"] == "unarchived") == (q["relevant"] == []), q["id"]
