# Counting each API response once

`funes usage` reports tokens by day, month, project, model or session. Summing
the `usage` field of every transcript line gives a number about twice too high
(measured on a real archive), and the error is not uniform: it lands
on whichever sessions were resumed or forked. This note says why, what funes
counts instead, and what it still gets wrong.

## Why a plain sum is wrong

Claude Code writes one transcript line per content block of a response (text,
then each tool call), and every one of those lines repeats the response's
`usage`. A response with a text block and two tool calls appears three times.

Responses are also copied between files:

- a **resumed** session starts a new transcript that contains the earlier
  conversation, with the original timestamps and a new session id;
- a **forked subagent** gets a copy of the main thread's recent responses in its
  own file.

And a **streamed** response can write its blocks with partial counts: an early
block reports the output tokens produced so far, a later one the final number.

## What funes counts

One response is one row, chosen before anything is filtered:

1. **Identity.** A response is its `message.id`; without one, the record's
   `uuid`; without that, the session and line number. Identities are kept per
   source (a personal and a work profile are separate accounts).
2. **Owner.** Among all the lines that carry the response, the owner is a
   main-thread session before a subagent, then the session that started
   earliest, then the smaller session id. Project, session and the
   subagent/main split come from the owner.
3. **Date.** The response's timestamp is its earliest line.
4. **Counts.** Each field (input, cache read, cache write, output) is the
   largest value any of its lines reports, which is the final count of a
   streamed response.
5. **Then the filters:** date range, project and subagent filters apply to the
   owner and the date chosen above.

The order matters. Filtering first and deduplicating after gets two things
wrong:

- A streamed response whose first block is written at 23:59 on September 30 and
  its last at 00:01 on October 1: with a filter for October applied first, only
  the last block is left, so the response is counted in October as well as in
  September. If the blocks carry growing counts, September gets the partial count
  of the first block and October the final one: the response is counted twice,
  with two different numbers.
- A response copied into a subagent's file or into a session of another project:
  with a project filter applied first, the copy becomes the owner, and the
  response is counted under the wrong project.

Choosing the owner and the date over all lines, then filtering, puts every
response in exactly one window and one project.

## What it still gets wrong

A resumed session copies history with the original timestamps. When two
main-thread sessions hold the same response and started at the same instant,
the owner is the smaller session id: the response is still counted once, but
which of the two sessions (and projects) it is attributed to is arbitrary.

It does not price tokens: prices change and differ by plan, and a ledger of
counts stays correct when they do. Responses that never reached a transcript
(a crash before the line was written) are not counted.

## Tests

Each rule above has a test in `tests/test_usage.py`: repeated block lines, a
copy in a subagent file, a resumed copy in another project, a response spanning
midnight, a missing `message.id`, streamed blocks with growing counts, and a
response longer than a day under a date filter.
