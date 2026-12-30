# The harness hands an unchecked draft back

2026-12-30. Follow-up to `number-check-pool-2026-12-29.md`, which left this
alone until it was measured.

## What changed

The harness's closing step (`checked` in `src/understory/harness/agent.py`)
already handed a reply back to the model when `log_answer` found a number
with no source. It let a reply through when the review came back
`no_results_in_session` with figures listed. In the harness the session is
never lost, so that review means the model answered with a figure and ran
no query.

Now that reply goes back once, with the review's own instruction: run the
query the figures came from, then check the draft again. This applies
whether the closing step ran the check or the model called `log_answer`
itself and then sent the draft anyway.

It goes back once only. A figure the user gave, or one from `get_context`,
needs no query, so the second reply may be correct and is let through. A
reply with no figures (a refusal, a clarifying question) is never handed
back.

It is part of `--enforce-check`, so it is on for the harness and off for
BYO and for `--no-enforce-check`. A connector has no such hook. A BYO
chatbot gets the same instruction in the `log_answer` response and can
ignore it.

## What it does to eval numbers

Nothing measured so far. In the live run of 2026-12-29 (113 item runs,
Sonnet 5, six multi-turn runs and four BYO trap runs) a draft with figures
and an empty pool occurred 0 times, so this change would have altered no
score in that run.

What it can change on another model or set: an item where the model
answers from memory now costs one more model turn and one query, and
passes or fails on the checked answer. Harness numbers stay an upper bound
on a connector, and this widens the gap between the two only on items
where the model skipped the query.

The deterministic evals call no model and do not reach this code.

## Tests

`tests/test_harness.py`: a reply with a figure and no query goes back and
the model queries (both when the closing step checked it and when the
model checked it itself); a model that repeats the figure is let through
on the second reply; a refusal is not handed back. The existing BYO and
`--no-enforce-check` test still shows no check at all.

## Before and after

| | before (main) | after |
|---|---|---|
| tests | 443 passed, 1 skipped | 446 passed, 1 skipped |
| deterministic sets | 12 of 12 pass | 12 of 12 pass, same counts |

## Left alone

A draft the model checked itself and then sent with unsourced numbers or a
missing disclosure still passes through the closing step unchanged, as
before. The eval scores that reply as it stands
(`test_narrated_number_does_not_pass_and_reply_is_not_clean`). Only the
empty-pool case is handed back.
