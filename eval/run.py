"""Retrieval eval on the synthetic corpus: which session answers each question, and at what rank.

Builds a throwaway archive from eval/corpus.toml, runs every question in
eval/queries.toml through `search` (one row per session, best bm25 match
first) and through `recall`'s session selection, and prints the rank of the
first relevant session, recall@5 and MRR@10. Method and caveats: eval/README.md.

    uv run python eval/run.py            # table and summary
    uv run python eval/run.py --json     # machine-readable, as in eval/results.json
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import tempfile
import tomllib
from datetime import datetime, timedelta
from pathlib import Path

from funes import archiver

HERE = Path(__file__).resolve().parent
DEPTH = 10  # ranks past this count as not found (MRR@10)
TOP = 5  # recall@5


def load(path: Path, key: str) -> list[dict]:
    """The `[[key]]` tables of a TOML file."""
    with path.open("rb") as f:
        return tomllib.load(f)[key]


def build(sessions: list[dict], workdir: Path) -> Path:
    """Write each session as a transcript, sync them into a new archive, return its path."""
    root = workdir / "claude" / "projects"
    for s in sessions:
        project = root / s["project"]
        project.mkdir(parents=True, exist_ok=True)
        start = datetime.fromisoformat(s["start"].replace("Z", "+00:00"))
        lines = []
        for minute, (role, text) in enumerate(s["messages"]):
            ts = (start + timedelta(minutes=minute)).strftime("%Y-%m-%dT%H:%M:%SZ")
            lines.append(json.dumps({
                "type": role,
                "cwd": "/home/dev/" + s["project"].rsplit("-", 1)[-1],
                "timestamp": ts,
                "message": {"role": role, "content": text},
            }))
        (project / f"{s['id']}.jsonl").write_text("\n".join(lines) + "\n")
    db = workdir / "archive" / "funes.db"
    stats = archiver.sync(db, {"personal": root})
    if stats.failed_files or stats.bad_lines:
        raise SystemExit(f"the corpus did not archive cleanly: {stats}")
    return db


def first_rank(ranked: list[str], relevant: list[str]) -> int | None:
    """1-based rank of the first relevant session within DEPTH, else None."""
    for i, sid in enumerate(ranked[:DEPTH], start=1):
        if sid in relevant:
            return i
    return None


def ask(db: Path, q: dict) -> dict:
    """One question against an archive that holds only the sessions eligible for it."""
    project = q.get("project")
    row = {"id": q["id"], "kind": q["kind"], "query": q["query"], "relevant": q["relevant"]}
    if q["kind"] == "anchored":
        ids = [h.session_id for h in archiver.refs_lookup(db, q["query"], limit=DEPTH)]
        row["refs"] = first_rank(ids, q["relevant"])
        return row
    search_ids = [h.session_id for h in archiver.search(db, q["query"], project=project, limit=DEPTH)]
    if q["kind"] == "unarchived":
        row["returned"] = len(search_ids)
        return row
    found = archiver.recall(db, q["query"], project=project, sessions=DEPTH, per_session=1)
    recall_ids = [f.session_id for f in found]
    row["search"] = first_rank(search_ids, q["relevant"])
    row["recall"] = first_rank(recall_ids, q["relevant"])
    row["search_top"] = search_ids[:3]
    row["recall_top"] = recall_ids[:3]
    return row


def summarize(rows: list[dict]) -> dict:
    """recall@TOP and MRR@DEPTH per method, over the questions of kind ``search``."""
    scored = [r for r in rows if r["kind"] == "search"]
    summary = {"scored": len(scored)}
    for method in ("search", "recall"):
        ranks = [r[method] for r in scored]
        summary[method] = {
            f"recall@{TOP}": sum(1 for r in ranks if r is not None and r <= TOP),
            f"mrr@{DEPTH}": round(sum(1 / r for r in ranks if r is not None and r <= DEPTH) / len(ranks), 3),
        }
    return summary


def evaluate(sessions: list[dict], queries: list[dict], workdir: Path) -> dict:
    """Run every question; return per-question ranks and the summary per method.

    The time cut is applied when the archive is built, not after ranking: bm25
    uses corpus-wide statistics, so a session that did not exist yet would still
    move the ranking of those that did. One archive per distinct ``asked`` date,
    holding only the sessions that started before it.
    """
    ids = [q["id"] for q in queries]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise ValueError(f"duplicate question ids: {', '.join(duplicates)}")
    rows = {}
    for asked in sorted({q["asked"] for q in queries}):
        eligible = [s for s in sessions if s["start"][:10] < asked]
        db = build(eligible, workdir / asked)
        for q in queries:
            if q["asked"] == asked:
                rows[q["id"]] = ask(db, q)
    ordered = [rows[q["id"]] for q in queries]
    return {"queries": ordered, "summary": summarize(ordered)}


def show(result: dict) -> None:
    """Print the per-question table and the summary."""
    def rank(r: int | None) -> str:
        return "-" if r is None else str(r)

    print(f"{'id':4} {'kind':10} {'search':>6} {'recall':>6}  query")
    for r in result["queries"]:
        if r["kind"] == "anchored":
            cells = f"{'refs ' + rank(r['refs']):>13}"
        elif r["kind"] == "unarchived":
            cells = f"{str(r['returned']) + ' returned':>13}"
        else:
            cells = f"{rank(r['search']):>6} {rank(r['recall']):>6}"
        print(f"{r['id']:4} {r['kind']:10} {cells}  {r['query']}")
    s = result["summary"]
    print(f"\n{s['scored']} scored questions (kind = search):")
    for method in ("search", "recall"):
        m = s[method]
        print(f"  {method:6}  recall@{TOP} {m[f'recall@{TOP}']}/{s['scored']}   MRR@{DEPTH} {m[f'mrr@{DEPTH}']:.3f}")


def run() -> dict:
    """Build the archive in a temporary directory and evaluate; nothing outside it is touched."""
    sessions = load(HERE / "corpus.toml", "session")
    queries = load(HERE / "queries.toml", "query")
    logging.getLogger("funes").setLevel(logging.WARNING)
    with tempfile.TemporaryDirectory(prefix="funes-eval-") as tmp:
        return evaluate(sessions, queries, Path(tmp))


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = parser.parse_args(argv)
    result = run()
    if args.json:
        json.dump(result, sys.stdout, indent=2)
        print()
    else:
        show(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
