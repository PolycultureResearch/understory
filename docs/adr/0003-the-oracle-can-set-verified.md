---
status: accepted
date: 2026-12-29
---

# The oracle can set `verified`, and says so

`verified: true` on a golden item meant a person had checked its numbers against a known report. On the fake tenants nobody had, so no item was verified and a full deterministic pass said only that Understory agreed with its earlier self. The fake tenants have something a client never will: raw tables and seeded ground truth. A second implementation of each metric, written from the plain-words definition against the raw tables and never through dbt or MetricFlow, is an independent check. Where it agrees with the governed result on every cell, and the item's expected numbers are among its values, `understory oracle --mark` sets `verified: true` and records `verified_by: oracle`. An item a person verified has no `verified_by` and the command never touches it.

The flag now means "checked against something other than Understory", and `verified_by` says what. Reports state semantic-layer accuracy (governed metric against the oracle) apart from agent fidelity (the reply against the semantic layer), because a perfect score on the second says nothing about the first.

This is hard to reverse because the flag is in every golden file and its meaning is in the glossary; a client's set will carry person-verified items beside it.

## Considered options

A separate flag, `oracle_checked`, would have kept `verified` for people only. It would also have left the fake tenants with nothing verified forever, and two flags for one idea. Having the oracle overwrite the expected numbers with its own was rejected: a disagreement is a finding to review, and the snapshot has to stay what the semantic layer returned until someone decides which side is wrong.
