# The `default` session key: design

2026-12-29. Item 5 of the correctness round, second of four. Grill issue 17.
Written before the code.

## The problem

`mcp.py:66` picks a session by `Mcp-Session-Id` and falls back to the fixed
key `default` when the header is absent. A session holds two things: the
results the number check may match a draft against, and the `session_id`
written on every event.

The fallback is right in one case and wrong in another, and the code cannot
tell them apart today.

- **stdio and in-memory.** One connection per process. A fixed key is
  correct.
- **HTTP with no session header.** This happens when the server runs
  stateless (which more than one Cloud Run instance needs, see the pool
  note) or when a client drops the header. With `auth: none` every caller
  then shares one session. A draft from one person passes the number check
  against a result another person fetched, and every event carries the same
  `session_id`, so per-conversation marts count the whole company as one
  conversation. With auth on, the key is `<subject>:default`: one person's
  conversations merge, which is milder.

The SDK already separates the two: `ctx.headers` is `None` on stdio and a
mapping on HTTP.

## The change

| transport | session header | subject | session |
|---|---|---|---|
| stdio, in-memory | n/a | any | one per process, as today |
| HTTP | present | any | one per header (and subject), as today |
| HTTP | absent | present | one per subject |
| HTTP | absent | absent | one for this request only, not stored |

The last row is the fix. A request-only session is never shared, so the
number check cannot match someone else's result. `log_answer` on such a
request finds no results and returns `no_results_in_session`, which is the
true state: this server cannot tie the draft to a query. Each event gets its
own `session_id`.

The server logs one warning the first time it serves an HTTP request with
no session header, naming the consequence, so an operator who turned on
stateless mode by accident finds out.

## What it does not do

- It does not make the number check work without a session. That needs the
  pool to live outside the process or the result to travel with the request,
  which is the next item (grill issue 16).
- It does not refuse the request. A query with disclosures and no number
  check is still a governed answer.
- The per-subject row keeps merging one person's conversations. Their own
  results are the only ones in reach, so the check is weaker and not wrong.

## Tests

One per row of the table, against `_session` with a fake context, plus: two
header-less anonymous requests do not see each other's results, and the
request-only session is not kept in the store.

## As built

`_session` in `src/understory/server/mcp.py`. Tests in
`tests/test_session_key.py`, one per row of the table. The grill's case is
`test_one_callers_result_cannot_source_anothers_draft`: before the change a
header-less anonymous draft quoting 1,043,396.05 passed the number check on
another caller's result; now it returns `no_results_in_session`.

Tests 364 to 371, 1 skipped. Deterministic evals unchanged on all nine sets;
the eval runner makes its own sessions and does not go through this code.

The server still starts stateful (`run_streamable_http_async` default), so
an SDK client always sends the header and none of this is reached in the
current deployment shape. It matters the day the server runs stateless.
