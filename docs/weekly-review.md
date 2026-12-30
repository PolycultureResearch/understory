# Weekly review

A runbook for the weekly look at one client tenant's log. It takes 30 to 45
minutes. It answers four questions: are people using it, is it capturing
what they were told, what did it refuse, and what should the data team build
next.

Who: the Polyculture analyst and the client's data owner. The data owner
decides anything that changes a trap or a definition.

Where: everything here runs in the client's environment, against their
warehouse and their repository. Question text is client data and stays
there. Copy counts into notes, not questions.

## Before the meeting (10 minutes)

1. Build the log models. From the client's dbt project, with the
   `dbt_understory/` package from this repository installed (its dbt
   package name is `understory`):

   ```bash
   dbt build --select package:understory
   ```

2. Check the build is fresh: `select max(day) from <schema>.mart_eval_daily`
   should be yesterday or today. If it is older, the server is not writing
   or the build is not reading. Fix that first; the rest of the review would
   be about an old week.

3. Know who can read what. The marts built from `events` and `gaps` carry no
   question text beyond the gap's sample question and are for the data team.
   `stg_understory__text` holds every question and draft answer and is for
   restricted readers only.

## 1. Use and capture (5 minutes)

```sql
select day, questions, sessions, governed_share,
       sessions_with_log_answer, capture_rate,
       clarifications_returned, clarifications_abandoned,
       refusals, gaps
from <schema>.mart_eval_daily
where day >= current_date - 7
order by day;
```

With a handful of users, read the counts and ignore the rates. Five
questions in a week is a finding about adoption, whatever the rates say.

| look at | it means | do |
|---|---|---|
| `questions` near zero | nobody is asking | ask the users why before touching anything |
| `capture_rate` well under 1 | the chatbot is replying without `log_answer`, so numbers and disclosures in those replies were not checked | read a few of those sessions; check the connector instructions are installed as published; note the chatbot and model |
| `governed_share` falling | more answers come from ad hoc SQL | go to the backlog, section 4 |
| `clarifications_abandoned` above zero | someone was asked a question and gave up | section 3 |

Capture rate is the one to watch. A session with no `log_answer` is a reply
Understory never saw.

## 2. Refusals (10 minutes)

```sql
select reason, count(*) as refusals
from <schema>.fct_refusals
where refused_date >= current_date - 7
group by 1 order by 2 desc;
```

Then read them. At this volume read every one. A restricted reader joins
`fct_refusals` to `stg_understory__text` on `event_id` for the words.

For each refusal, decide which of these it is:

| reason | usually | do |
|---|---|---|
| `unanswerable`, and the data cannot answer | working as designed | nothing. Check the reason given names what to ask instead |
| `unanswerable`, and the data could answer | over-refusal: a registry phrase is too broad | propose narrowing the phrase. The data owner decides. Add an `over_refusal` item to the realistic set with the user's wording |
| `invalid` | a name the catalog does not have | a synonym if the thing exists under another name; a backlog row if it does not |
| `uncovered` | no metric fits | backlog |
| `sql_rejected` | the fallback SQL reached outside the scope | read the SQL. Widen the scope only if the table belongs there |
| `too_broad` | a query over the row or bytes cap | usually a missing time window; check whether the default window applied |

Count over-refusals separately and write the number down each week. It is
the failure users notice most and report least.

## 3. Clarifications (5 minutes)

`fct_clarifications` has one row per ask, with `trap_id`, `abandoned` and
`seconds_to_apply`.

- An ask that is answered the same way every time is a candidate for
  `prefer`. Bring the count to the data owner.
- An abandoned ask is worse than a wrong default. Read the session. If the
  question was reasonable, the ask is costing answers.
- A trap that never fires in a month is either well avoided or dead. Leave
  it unless the owner wants it gone.

Changing `ask` to `prefer`, or the reverse, is the data owner's decision.
Record who decided and why in the trap's `why`.

## 4. The backlog (10 minutes)

```sql
select kind, key, occurrences, users, first_seen, last_seen,
       sample_question, sample_reason, sample_sql
from <schema>.mart_semantic_backlog
order by users desc, occurrences desc
limit 20;
```

Each row is something the semantic layer could not answer. For each of the
top rows choose one:

- **Build it.** The `sample_sql` is a draft of the metric or dimension.
  Open a ticket in the client's tracker with the row.
- **Name it.** The thing exists under another name. Add a synonym.
- **Refuse it.** The data cannot answer and never will. Add an
  `unanswerable` entry with a reason that says what to ask instead.
- **Leave it.** One person, once, and not worth a metric.

Two cautions when reading the counts. `users` is 1 for everyone when the
tenant runs with `auth: none` or one shared token, so with shared access
rank on `occurrences`. And `any_value` picks the sample question, so a row
with many occurrences may hold several different questions; read them in
`fct_gaps` before deciding.

## 5. Promote the gaps (5 minutes)

From the tenant directory in the client's repository:

```bash
uv run understory promote-gaps --tenant . --relation <schema>.mart_semantic_backlog --dry-run
uv run understory promote-gaps --tenant . --relation <schema>.mart_semantic_backlog
```

Read the dry run first. `--min-users` and `--min-occurrences` keep one-off
questions out. The command appends open items to `golden/realistic.yml` and
only adds gaps it has not seen. Open a pull request in the client's
repository; the review of that pull request is where someone reads the
question text before it is committed.

An open item is listed by the evals and not scored. When the metric is
built, add the `spec`, then:

```bash
uv run understory fill --tenant . --set realistic
uv run understory eval --tenant . --set realistic --deterministic
```

The gap is closed when the item passes and someone has checked its number
against a report (`understory verify`).

## After the meeting

- Run the deterministic evals on the tenant after any change to
  `traps.yml`, the context document or the manifest. Report the before and
  after.
- Write a dated note in the client's repository with: questions and sessions
  for the week, capture rate, refusals by reason, over-refusals, the top
  five backlog rows and what was decided for each, and any trap change with
  the name of who decided.
- Carry anything that looks like an Understory bug back to this repository
  as an issue, with counts and without question text.

## What this review cannot see

- A chatbot that answered from memory without calling a tool. Nothing is
  logged. Low `questions` beside users who say they use it daily is the only
  sign.
- Whether a governed number is right. The log says what was returned. The
  golden set's verified items are the check on that.
- Who asked, beyond a hash. That is by design.
