# The in-memory number-check pool: design

2026-12-29. Item 5 of the correctness round, fourth of four. Grill issue 16.
Written before the code.

## The problem, and what looking at it found

The number check matches the figures in a draft against the results the
session has seen. Those results live in process memory (`session.py:113`),
keyed by session, for an hour. They are gone after a restart, a scale to
zero, the TTL, or on a second instance.

The grill called this a state problem. Reading `log_answer` shows what it
costs. When the pool is empty the review comes back
`no_results_in_session`, and `_how_to_read_review` (`service.py:690`) gives
that status the same instruction as a pass:

    Your next message is this draft, addressed to the user.

So the check fails open. After any of the four events above, a draft full
of figures is waved through, and the `answer_logged` event records zero
checked and zero unsourced. The same holds for a chatbot that never ran a
query and answered from memory: no results, so nothing to check, so send
it. That second case does not need a restart.

## Three ways to fix it

1. **A shared store** (Redis, Firestore, a bucket the server can read).
   The pool survives everything. It adds a service to run per tenant, puts
   result values somewhere new, and the log identity is write-only by
   design. Hard to reverse.
2. **Results that travel.** `log_answer` takes result ids and the id is a
   signed token the server can rebuild the result from. No store. It
   changes the tool surface every client chatbot sees and asks the model to
   carry long ids.
3. **Fail closed and let the chatbot refill the pool.** An empty pool with
   figures in the draft is not a pass. The review lists the figures and
   tells the chatbot to run the query again and log again. Running the
   query puts the result in the pool of whichever process answered, so the
   second `log_answer` checks for real.

This PR does 3. It needs no decision about infrastructure, it closes the
hole on one instance and on many, and it also closes the never-queried
case, which 1 and 2 do not. Options 1 and 2 stay open for you; 3 does not
get in their way.

## The change

`review_answer` with an empty pool:

| draft | status | instruction |
|---|---|---|
| no figures that need a source | `no_results_in_session` | send the draft (as today: refusals and clarifying questions are logged this way) |
| figures that need a source | `no_results_in_session`, figures listed in `unsourced` | run the query again, then `log_answer` again |

"Needs a source" is the rule the check already uses: years, small counts
and dates are prose.

The status name does not change, so nothing that reads it breaks. The
`answer_logged` event now carries the count in `numbers_unsourced`, so the
weekly review can count answers the server could not check: tool status
`no_results_in_session` with `numbers_unsourced > 0`.

## What it does not do

- The pool is still in memory. A restart costs the chatbot one repeated
  query, which the compile cache makes cheap.
- It cannot force anything. A BYO chatbot that ignores the instruction
  sends the draft, as it can ignore every other instruction. The event
  records that it happened.
- More than one instance still needs session affinity for the MCP session
  itself. That is a hosting note, not this PR.

## Risk

The instruction is new text on a surface a model reads, and a refusal that
quotes a figure from the context document ("the last 90 days") will now be
told the figure is unchecked. The wording has to let that through. No
deterministic eval reaches this path, so the effect on a live model is
unmeasured until a live run.

## Tests

Empty pool and a draft with figures lists them and does not say send.
Empty pool and a refusal draft still says send. After the query is run
again the same draft passes. The event carries the count. The harness
hands the review back to the model the way it does for unsourced numbers.
