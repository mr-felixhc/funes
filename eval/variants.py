"""Compare rules for how `recall` picks sessions, on the eval set (eval/README.md).

Each rule orders the sessions that match a question; ties always fall back to
the most recent session, then session id. "prose" = a matching message that is
not a dump (``_is_dump``); "penalised" = bm25 rank plus ``_DUMP_PENALTY`` for a
dump. Rankings are computed here in Python from every match, on the same
per-date archives eval/run.py builds, so a rule can be judged before funes
implements it.

    uv run python eval/variants.py
"""

from __future__ import annotations

import importlib.util
import logging
import sqlite3
import sys
import tempfile
from pathlib import Path

from funes.archiver import _DUMP_PENALTY, _fts_rows, _is_dump, _like

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("funes_eval", HERE / "run.py")
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)


def _penalised(m: tuple[float, bool]) -> float:
    return m[0] + (_DUMP_PENALTY if m[1] else 0)


RULES = {
    "A  matches (before)": lambda ms: (-len(ms),),
    "B  prose matches, then matches": lambda ms: (-sum(not d for _, d in ms), -len(ms)),
    "C  any prose match, then matches": lambda ms: (-any(not d for _, d in ms), -len(ms)),
    "D  best message, penalised": lambda ms: (min(map(_penalised, ms)),),
    "E  best 3 messages summed, penalised": lambda ms: (sum(sorted(map(_penalised, ms))[:3]),),
}


def rank_sessions(matches: dict[str, list[tuple[float, bool]]], last: dict[str, str], rule) -> list[str]:
    """Session ids ordered by ``rule``, then most recent, then id."""
    order = sorted(matches)
    order = sorted(order, key=lambda s: last[s], reverse=True)
    return sorted(order, key=lambda s: rule(matches[s]))


def measure() -> dict[str, dict[str, int | None]]:
    """Rank of the first relevant session per rule and scored question."""
    sessions = ev.load(HERE / "corpus.toml", "session")
    queries = [q for q in ev.load(HERE / "queries.toml", "query") if q["kind"] == "search"]
    out: dict[str, dict[str, int | None]] = {name: {} for name in RULES}
    logging.getLogger("funes").setLevel(logging.WARNING)
    with tempfile.TemporaryDirectory(prefix="funes-variants-") as tmp:
        for asked in sorted({q["asked"] for q in queries}):
            db = ev.build([s for s in sessions if s["start"][:10] < asked], Path(tmp) / asked)
            conn = sqlite3.connect(db)
            last = dict(conn.execute("SELECT id, COALESCE(last_ts, '') FROM sessions"))
            for q in (q for q in queries if q["asked"] == asked):
                # Same query handling as recall: the query as typed, sanitized only if
                # it does not parse; the project filter escaped like recall's.
                rows = _fts_rows(
                    conn,
                    """
                    WITH f AS MATERIALIZED (SELECT rowid, bm25(messages_fts) AS r FROM messages_fts
                                            WHERE messages_fts MATCH ?)
                    SELECT m.session_id, f.r, m.text FROM f
                    JOIN messages m ON m.rowid = f.rowid
                    JOIN sessions s ON s.id = m.session_id AND s.source = m.source
                    WHERE (? IS NULL OR s.project_slug LIKE '%' || ? || '%' ESCAPE '\\')
                      AND substr(s.id, 1, 12) != '_quarantine/'
                    """,
                    q["query"],
                    (q.get("project"), _like(q.get("project"))),
                )
                matches: dict[str, list[tuple[float, bool]]] = {}
                for sid, r, text in rows:
                    matches.setdefault(sid, []).append((r, _is_dump(text)))
                for name, rule in RULES.items():
                    out[name][q["id"]] = ev.first_rank(rank_sessions(matches, last, rule), q["relevant"])
            conn.close()
    return out


def main() -> int:
    """Print one row per rule: recall@5, MRR@10 and every rank that is not 1."""
    for name, ranks in measure().items():
        rs = list(ranks.values())
        hits = sum(1 for r in rs if r is not None and r <= ev.TOP)
        mrr = sum(1 / r for r in rs if r is not None) / len(rs)
        misses = " ".join(f"{i}:{r or '-'}" for i, r in ranks.items() if r != 1)
        print(f"{name:38} recall@5 {hits}/{len(rs)}  MRR@10 {mrr:.3f}  {misses}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
