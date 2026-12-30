# Grill audit: what is fixed on main and what is left

2026-12-29. Every issue in `grill-2026-10-05.md` checked against main at
ee5a175, after the followup-question (#15), run-sql-scope (#16) and
anthropic-direct (#17) merges. Read: the code at the lines cited. Run: the
grill's own probe cases against the alpenglow fixture through `Service`, with
no model in the loop. Nothing was run on BigQuery or through a real connector;
the rows that rest on reading alone say so.

Main was healthy before the audit: 364 tests pass and 1 skips (the live test),
and the deterministic trap, realistic and multi-turn sets pass in full on all
four tenants.

## Summary

22 issues. 8 fixed, 4 partly fixed, 10 open.

| # | issue | status |
|---|---|---|
| 1 | `question` is optional | fixed |
| 2 | a follow-up carries no trap word | partly fixed |
| 3 | a paraphrase skips a prefer, an ask or an unanswerable | open, by design |
| 4 | all golden items are single-turn | partly fixed |
| 5 | `log_answer` rejects arithmetic | fixed |
| 6 | `log_answer` status ignores disclosures | fixed |
| 7 | `Session.disclosures` only grows | fixed |
| 8 | sync work on the event loop | fixed |
| 9 | `run_sql` reads personal columns, scope is the whole schema | partly fixed |
| 10 | DuckDB external access and settings functions | fixed |
| 11 | catalog part of a three-part name unchecked | fixed |
| 12 | no BigQuery bytes cap | fixed |
| 13 | `daily_counts` and `latest_date` unbounded, partition filter untested | open |
| 14 | `ungoverned_sql` gap keyed on tables touched | open |
| 15 | `users` is 1 under no auth or a shared token | open |
| 16 | number-check pool in memory | open |
| 17 | `default` session key | open |
| 18 | flush drops a batch on a write failure | open |
| 19 | bypass is not observable in the log | open |
| 20 | spec-keyed disclosure source not in telemetry | open |
| 21 | `--spec-disclosures both` has no end-to-end test | partly fixed |
| 22 | expectations are unverified snapshots | open, worse than the grill said |

## Fixed

**1. `question` is required.** The published schema marks it required
(`types.py:112-150`) and `query_metrics` refuses a spec without it before
anything runs (`service.py:207`). Probe: `gross_revenue` and `margin_rate` with
no question both come back `invalid` with "spec.question is missing". Test:
`test_server_mcp.py:83`.

**5, 6, 7. `log_answer`.** Probe, same draft the grill used: "Net revenue was
997,759 in January and 951,336 in February, a change of -4.7% (-46,424)" has
no unsourced number. A draft with a causal claim and no disclosures returns
`missing_disclosures`. A second question in the same session owes only its own
disclosures. Code: derivations at `session.py:222-246`, owed disclosures at
`session.py:307-313`, status at `session.py:314-321`. Tests:
`test_server_session.py:78`, `:97`, `:119`, `:134`.

**8. Tools run off the event loop.** Every tool body goes through `_off_loop`
onto a pool of 16 (`mcp.py:49-55`). Test: `test_server_mcp.py:95`.

**10. DuckDB is locked at connect.** `LOCKDOWN` sets external access off and
locks the configuration (`warehouse/duckdb.py:53-58`, applied at `:90`). Probe:
the setting reads `false`, a direct `read_csv` on the connection fails with a
permission error, and `SET enable_external_access=true` is refused.
`duckdb_settings()` and `duckdb_tables()` are refused by the guard's prefix
list (`guard/sql.py:81-95`). The list is now the first line of defence and the
lock is what holds when the list falls behind.

**11. The catalog part is checked.** A three-part name must use a catalog the
semantic catalog's relations name (`guard/sql.py:186-189`, `:275-277`). Probe:
`other.main_marts.fct_orders` is refused, `alpenglow.main_marts.fct_orders`
runs. Test: `test_guard.py:207`. On BigQuery this holds only when the manifest
relations are three-part, which dbt-bigquery writes. Read, not run.

**12. BigQuery bytes cap.** `BigQueryConfig.maximum_bytes_billed` defaults to
10 GiB (`tenant.py:57`) and is set on every job (`warehouse/bigquery.py:172`).
Test: `test_warehouse_bigquery.py:79`. Read and unit-tested, not run.

## Partly fixed

**2. The follow-up.** The new `earlier` field carries the user's previous
messages and the matcher reads it with the question (`types.py:137-154`,
`traps/match.py:97`). Probe: "and split that by country" with
`earlier: ["what was revenue in Q1 2025"]` swaps to net revenue and discloses.
The same follow-up with `earlier` empty still returns gross revenue with no
revenue disclosure. So the fix depends on the chatbot filling the field. The
live measure in `followup-question-2026-10-12.md` is 1 material bypass in 50
BYO runs on Sonnet, on one tenant. Haiku was not run.

**4. Multi-turn items.** Alpenglow has ten (`tenants/alpenglow/golden/multiturn.yml`).
Bristlecone, meridian and white_cube have none. Item 4 of this round.

**9. Personal columns.** `deny_columns` exists (`tenant.py:117`,
`guard/sql.py:193-204`, `:257-272`) and is set on alpenglow and white_cube.
Probe on alpenglow: `select email`, `select *` and `select c from
dim_customers c` are refused, `select country` runs. Tests:
`test_guard.py:175`, `:189`. What is left:

- Bristlecone and meridian set no `deny_columns` or `deny_relations`. Their
  marts were checked for this audit: they hold account and product names
  (`dim_accounts.name`, `dim_products.product_name`) and a `contact_id` on
  meridian's `fct_deals`, and no email, phone or person name. Nothing to deny
  on the fixtures. A real tenant needs the same review at setup.
- The scope is still the whole schema, and `information_schema` is always
  allowed (`guard/sql.py:51`). Probe: `select table_schema, table_name from
  information_schema.tables` lists the raw schemas (`shop_db`, `payments`),
  and `information_schema.columns` lists the denied column names. Names only,
  no rows: the raw schemas themselves are refused.

**21. The `both` arm.** `_spec_arms` has a unit test (`test_replay_scoring.py:168`)
and the comparison is tested on built reports (`:157`). No test runs
`eval --spec-disclosures both` end to end.

## Open

**3. Paraphrase.** The matcher reads the model's copy of the user's words, so a
rewording past the phrase list fires nothing. Probe: `margin_rate` with "how
profitable were we in Q1 2025" resolves with no ask, and `net_revenue` with
"what is a customer worth over their lifetime" resolves with no refusal. This
is the traded-away choice the grill names (no model in the core path), listed
here so the count is honest. The spec-keyed disclosure that would label the
margin case is built and off (`checks.spec_disclosures`).

**13. Volume and anchor queries.** `daily_counts` is still a group-by over the
whole table with no date bound (`warehouse/duckdb.py:120-129`,
`warehouse/bigquery.py:119-128`), run inline once per five minutes per time
dimension (`service.py:567-585`). `latest_date` is a bare `MAX`
(`bigquery.py:112`). A table that requires a partition filter fails both; the
failures are caught and logged (`service.py:523`, `:583`), leaving no anchor
and no volume check. No test covers that. One new interaction: these queries
now run under the 10 GiB cap, so a large table can fail them on cost too.

**14. The `ungoverned_sql` gap key.** `service.py:407` still keys on
`",".join(g.relations)`. Probe: three different questions against
`fct_orders` ("how many orders used a promo code", "what share of orders
shipped late", "average items per order") all land on the key
`main_marts.fct_orders`, one backlog row. A second finding from the probe: a
query against `information_schema` writes a gap keyed
`information_schema.tables`, which is backlog noise. The `invalid` kind is
keyed on what was missing (`service.py:615`, probe key `order__promo_code`).

**15. `users`.** `mart_semantic_backlog` counts distinct `user_hash` joined
from events. With auth `none` every event carries `anonymous`
(`service.py:654`), and with one shared static token every user has one hash
(`auth.py:27`). Probe: one distinct value, `anonymous`.

**16. The number-check pool.** `SessionStore` is a dict in the process
(`session.py:113-135`), one hour TTL. A restart, scale to zero or a second
instance loses it, and `log_answer` then returns `no_results_in_session`
(`session.py:263`). Not tested.

**17. The `default` key.** `mcp.py:66` falls back to `"default"` when the
request has no `Mcp-Session-Id`. With auth the key is prefixed by the subject
(`mcp.py:68`), so the sharing is per token. With auth `none`, or one shared
token, every client that omits the header shares one pool, and one user's
numbers can source another's draft. No test.

**18. The flush.** `_write` drops the batch on any exception
(`telemetry/writer.py:271-274`), and the thread is a daemon
(`writer.py:155-157`, `daemon=True` at `:156`). The drop is tested as intended behaviour
(`test_telemetry.py:250`). `Service.close` flushes (`service.py:119`) and the
serve CLI calls it (`server/cli.py:41`, `:68`), so a clean shutdown is
covered. A kill between flushes loses up to five seconds, and a transient GCS
error loses the whole batch, gaps included.

**19. Bypass is not observable.** No mart can count a trap that did not fire.
The oracle replay measures it in the harness only. Unchanged.

**20. The spec-keyed source.** No event or gap column carries a disclosure
source (probe: event columns are `event_id, tenant, user_hash, session_id, ts,
event, tool, status, governed, latency_ms, trap_id, reason, payload, dt`). The
upper-bound counter the grill describes cannot be built until it does. It is
a Parquet schema change and new staging columns.

**22. Verified items.** The grill said at most four items were verified. On
main none are: 0 of 154 across the nine golden files, 140 of which carry
numbers. Item 3 of this round.

## What this means for the fix list

Item 5 of this round names 14, 16, 17 and 18. The audit adds four that are
small and not on that list:

- 13: bound `daily_counts` and `latest_date` by a lookback window, and test the
  partition-filter failure. Needed before a BigQuery tenant of any size.
- 9: decide whether `information_schema` should stay readable. It shows table
  and column names outside the scope, and no rows.
- 14, second half: write no gap for a query that reads only
  `information_schema`.
- 20: carry the disclosure source in telemetry. It is the only route to any
  production number for 19.

Items 3 and 15 are properties of the design and of the auth mode. They need a
decision, not a patch.
