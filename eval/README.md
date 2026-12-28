# Retrieval eval

A small, synthetic, rerunnable check of how well funes finds the session that
answers a question. It exists for two reasons: to let a reader rerun the
synthetic baseline committed in `eval/results.json` with the method described in
[docs/retrieval.md](../docs/retrieval.md), and to make any
change to ranking show its effect as a diff (`tests/test_eval.py` fails until
`eval/results.json` is regenerated and committed with the change).

```sh
uv run python eval/run.py            # table and summary
uv run python eval/run.py --json     # what eval/results.json holds
```

It builds a throwaway archive in a temporary directory; it never reads a real
profile or archive.

## What is in it

- `corpus.toml`: 36 made-up sessions in five made-up projects (35 of them exist
  by the latest question date). They are written
  to contain the cases that make retrieval hard in a real archive: a decision
  stated in a long human sentence while a config dump repeats the same words; a
  name shared by unrelated code in another project; the search tool's own
  documentation, archived like any other session; a later recap that restates a
  decision.
- `queries.toml`: 22 questions, each with the FTS5 query a caller would type and
  the sessions that answer it. The queries are frozen:
  changing one to raise a number defeats the eval. This repository starts after
  they were written, so the order below is the author's account, not something
  the history can show.
- `results.json`: the committed output.

## Method

- **Unit of judgement: the session.** A question is answered when a session
  listed in `relevant` is returned; any one of them counts. Messages are not
  judged.
- **Time cut.** Each question has an `asked` date. The runner builds one
  archive per date, holding only the sessions that started before it, and asks
  that date's questions there. Filtering a ranking afterwards is not enough:
  bm25 uses corpus-wide statistics, so a session that did not exist yet would
  still reorder the ones that did. Without the cut, the June retro, which
  restates the Postgres decision, becomes q05's only match (`tests/test_eval.py`
  checks both, and that a later session cannot move any earlier ranking).
- **Two rankings per question.** `search` ranks sessions by their best bm25
  message (what `funes search` prints). `recall` ranks sessions the way
  `funes recall` selects them.
- **Metrics,** over the questions of kind `search` only (n = 19):
  - rank = position of the first relevant session in the ranking, counted to a
    depth of 10; past that, not found;
  - recall@5 = number of questions whose rank is 5 or better;
  - MRR@10 = mean over the questions of 1/rank, with 0 for not found.
- **Not scored.** `anchored` questions carry a PR or issue reference, which
  `funes refs` resolves exactly; ranking plays no part. `unarchived` questions
  ask about something older than the archive; no retriever can answer them, and
  any session returned would be a false positive. Both are reported so they are
  never mixed into the ranking numbers.

## Results

| | recall@5 | MRR@10 |
|---|---|---|
| `search` | 18/19 | 0.759 |
| `recall` | 18/19 | 0.895 |

q18–q22 were added later to test how `recall` picks sessions when
repeated tool output (board snapshots, listings) matches a question more often
than the one human answer ("Session selection" below). On the first 14
questions the numbers did not change: `search` 13/14 and MRR 0.833, `recall`
13/14 and 0.893.

Per question, from `results.json`:

| id | what it tests | search | recall |
|---|---|---|---|
| q01 | the reason vs a config dump and a later bug in the same words | 3 | 2 |
| q02 | two sessions answer; either counts | 1 | 1 |
| q04 | a hyphenated term (`read-only`) in the query | 1 | 1 |
| q05 | the decision is spread over three messages | not found | not found |
| q06 | a name (`gather`) used by other projects | 3 | 1 |
| q07 | the same question scoped with `--project notes` | 1 | 1 |
| q08 | the tool's own docs contain the query | 1 | 1 |
| q09–q15 | one clear session each | 1 | 1 |
| q18, q19 | three board dumps vs the one narrative answer | 2 | 1 |
| q20 | control: the answer's own session is mostly dumps | 1 | 1 |
| q21 | control: the answer's session (two dumps, one answer) vs three sessions that mention the words in passing | 4 | 1 |
| q22 | a board whose own prompts match the query, vs the answer | 2 | 2 |

q03 (anchored) resolves at rank 1 through `refs`; q16 and q17 (unarchived)
return nothing.

What the misses show:

- **q05:** FTS5 matches messages, not sessions. `postgres AND upgrade AND
  (postpone OR partman)` needs all three terms in one message, and the decision
  session states them across three. A query with fewer terms finds it; the
  frozen query stays as written, because that is the failure a caller meets.
- **q01:** `search` ranks the config dump first: its best message is denser in
  the query words than the human sentence that holds the reason. `recall`
  de-ranks dumps, but ranks the later TTL-bug session above the decision: it
  orders sessions by how many of their messages match (ties go to the most
  recent), and the bug session mentions the words more often. Ranking sessions
  by match count rather than by relevance is a known open problem.
- **q06/q07:** the project filter, not a better ranking, is what fixes a name
  shared across projects.
- **q18/q19/q21:** `search` ranks one snippet per session and has no notion of
  dumps; `recall` does (next section).
- **q22:** the board session's own prompts ("show the index rebuild board")
  are not dumps, so no counting rule separates it from the answer.

## Session selection

`recall` used to pick sessions by how many of their messages match, then by
recency, so a session of three repeated dumps outranked the one message that
answers (q18, q19). It now puts sessions with at least one match that is not a
dump before sessions whose matches are all dumps, and keeps the old order
inside each group.

The rules were compared with `uv run python eval/variants.py`, which holds
their exact formulas. Every rule falls back to recency, then session id.

| rule | first 14 | q18 | q19 | q20 | q21 | q22 | all 19: recall@5, MRR@10 |
|---|---|---|---|---|---|---|---|
| A matches (before) | 13/14, 0.893 | 2 | 2 | 1 | 1 | 2 | 18/19, 0.842 |
| B prose matches, then matches | 13/14, 0.893 | 1 | 1 | 1 | 4 | 2 | 18/19, 0.855 |
| **C any prose match, then matches (now)** | 13/14, 0.893 | 1 | 1 | 1 | 1 | 2 | 18/19, 0.895 |
| D best message, penalised | 13/14, 0.845 | 1 | 1 | 2 | 4 | 2 | 18/19, 0.794 |
| E best 3 messages summed, penalised | 13/14, 0.893 | 2 | 1 | 1 | 4 | 2 | 18/19, 0.829 |

How it was decided, in order:

- The first 14 questions were measured for every rule before any question
  was added; they did not separate the rules, so they count as exploratory.
- q18–q20 were added, and B was chosen. A second look showed that q20 could
  not fail (it has two candidate sessions) and that C scored the same with a
  smaller change.
- q21 (a control with three competing sessions), q22 and `variants.py` were
  written, together with the decision criteria, before this table was
  measured. The criteria: the first 14 do not drop against A; q18 and q19
  rank first; q20 and q21 rank no worse than under A; q22 is reported, not
  required. Among rules that pass, the smallest change from A wins.
- Only C passes. Five added questions are still a thin basis: C is the
  conservative choice, not a proven gain in general.

## Limits

The same person wrote the corpus, the queries, the judgements and the code under
test, and the corpus was built around failure modes already known. The queries
were written knowing the answers, and several use words the question does not
(`partman`, `readability`, `bm25`), so the set does not test how well a caller
turns a question into keywords; the historical run did. These
numbers are a regression baseline for this set, not an estimate of quality on a
real archive. They are not comparable to the historical numbers in
`docs/retrieval.md`, which came from real questions, and they cover two of its
three metrics (recall@5 and MRR, at a depth of 10; no precision).

There is no embedding arm here: it would add a model download and a dependency
to a project that has none. To compare another retriever, produce a ranked list
of session ids per question and score it with `first_rank` and the formulas
above.
