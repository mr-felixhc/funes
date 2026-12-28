# Why funes searches with FTS5 and not a vector index

funes answers "in which session did we decide X?" with SQLite FTS5: the caller
(usually a model) turns the question into a few keywords and funes ranks
sessions by bm25. Adding semantic search, an embedding index next to the text
index, is the obvious next step, and it was measured before being built. The
measurement did not justify it. This note gives the method, the numbers and the
result that would change the decision.

## What was measured (2026-08)

**The questions came from the archive, not from a benchmark.** All human turns
in the archive's main-thread sessions (about 36,000, harness messages excluded)
were scanned for recall patterns ("what did we decide…", "where did we…"). That
gave 86 candidates and 41 episodic questions, after dropping the ones that look
for a file rather than a memory ("where is the config for…"). Then:

| | questions | what happened to them |
|---|---|---|
| anchored | 10 | they carry a PR or issue URL; `funes refs` answers them exactly, ranking plays no part |
| reminders | 7 | "remind me what…": already answered by curated memory files |
| unusable | 4 | an image, a writing task, a pasted file |
| **real searches** | **20** | |
| of which, older than the archive | 5 | the session they ask about was never archived: no retriever can answer them |
| **scored** | **15** | |

The five older-than-the-archive questions are not ranking failures and are not
counted as misses: they are reported apart so that a gap in coverage is never
read as a gap in ranking.

**Three ways of answering each question,** over the same documents:

| | what it is | why it is there |
|---|---|---|
| A | the real pipeline: a model writes FTS5 keywords, `funes search` ranks sessions | the baseline, what happens today; feeding raw natural language to FTS5 would be a straw man |
| B | FTS5 over a re-chunked index (about 27,700 chunks over 560 of the 564 main-thread sessions) | a control: does chunking alone change anything? |
| C | BGE-m3 embeddings over the same chunks | the proposal |

**Time cut.** Each question was ranked only against sessions that existed when
it was asked, so a later session restating the decision could not answer it.

**Unit of judgement: the session.** A question counts as answered when a
session that answers it is in the ranking. The results of the three arms were
pooled, shuffled by hash and judged with the arm labels hidden.

**Metrics,** over the 15 scored questions: recall@5 = questions with an answering
session in the top 5; MRR = mean of 1/rank of the first answering session (0 when
none is returned); precision@5 = the share of the top 5 that answer. The run
recorded the values but not every detail of the calculation: the ranking depth
of the MRR, and the denominator and rounding of precision@5 (a plain mean over
15 × 5 results cannot give arm B's 0.30 exactly), are not recoverable.

## Results

| | A (keywords + FTS5) | B (FTS5, re-chunked) | C (BGE-m3) |
|---|---|---|---|
| recall@5 | 13/15 | 10/15 | 13/15 |
| MRR | 0.689 | 0.491 | 0.633 |
| precision@5 | 0.33 | 0.30 | 0.35 |

Per question, the two misses of A are the same two questions that B and C miss.
Both ask for an artefact by a common name inside one project ("the gather
command"), and both lose to unrelated code elsewhere that uses the same word. A
project filter answers them; a different ranking does not. The other 13 are
found by A and by C.

## What this does and does not show

It shows that on this sample, embeddings found nothing the keyword pipeline
missed, and that the cost of running a second index (a 1.2 GB model, embedding
every new message, keeping a vector store consistent with deletions and
replaced transcripts) bought no measurable gain. A difference of 0.056 in MRR
over 15 questions is noise.

It does not show that FTS5 is as good as embeddings in general, or better. n is
15. The same person wrote the keywords for arm A and judged relevance; hiding the
arm labels bounds that bias but does not remove it. The questions are one
person's, in a mix of Spanish and English, about one person's work.

Three things the run found mattered more than the comparison:

- a query with an unquoted hyphen (`read-only`) failed to parse and returned
  "no matches" with exit 0; funes now quotes such tokens and keeps the boolean
  structure, and an invalid query is an error, never a silent zero;
- the search tool's own documentation came back as a result: Claude Code pastes a
  skill's whole text into the transcript each time it runs, and its example
  queries outranked the sessions they describe; funes no longer indexes that
  injected text;
- false positives on shared words (`gather`, `extractor`) were not fixed by
  embeddings either; `--project` was.

## What would change the decision

These criteria were not part of the 2026-08 run; they are written here
(2026-12), before any new measurement, so that a future result cannot be
argued into a decision after the fact:

- **A larger, representative set:** at least 50 scored questions drawn the same
  way, with relevance judged by someone who did not write the keywords.
- **A minimum gain:** embeddings (alone or hybrid) at least 10 points of recall@5
  above the keyword pipeline on that set, with MRR no worse.
- **Disagreements, not averages:** questions that the embedding arm answers and
  the keyword pipeline cannot, because the question shares no words with the
  answer. The 2026-08 run had none; a cluster of them is the real case for
  embeddings.
- **The operating cost staying small:** embedding new messages within the sync
  interval on a CPU, and no second store that can drift from the archive.

## Rerunning it

The historical questions are private and are not published. A synthetic set
built around the same failure modes is in [eval/](../eval/README.md):
`uv run python eval/run.py` reproduces its own committed numbers, with recall@5
and MRR@10 and the same time cut and unit of judgement. They are a regression
baseline for funes's own ranking, not comparable to the table above.
