# Checklist: the golden interview on a real tenant

The `golden-interview` skill (`.claude/skills/golden-interview/SKILL.md`)
turns an hour with a client's data owner into golden items. The skill says
what to ask and how to write the items. This checklist is what changes when
the tenant is real: the data is theirs, nobody can regenerate it, and there
is no oracle.

## A week before

- [ ] The tenant directory exists in the client's dbt repository, beside
      `dbt_project.yml` (ADR 0001, `docs/tenant-directory.md`). Work happens
      there, in their environment. Nothing from the interview is copied into
      the Understory repository.
- [ ] `understory draft-golden` has run, so the trap set and the canonical
      items exist. Read `traps.yml`, `context.md` and both golden files. The
      hour is for what they do not already say.
- [ ] The data owner is booked for one hour, and knows it is an interview
      about the questions people ask, not a demo.
- [ ] Ask the owner to bring the reports their numbers come from: the board
      deck, the weekly email, the investor update. Twenty numbers with a
      source each. Without these nothing can be verified.
- [ ] Ask whether there is a help channel or inbox where people ask for
      numbers, and whether an export is allowed. Real wording beats recalled
      wording.
- [ ] Agree how the session is recorded and where the transcript lives. It
      stays in the client's systems.
- [ ] Confirm who can approve a change to a trap policy. It may not be the
      person in the interview.

## In the hour

- [ ] Follow the skill's four questions in order: what people ask every
      week, which words mean two things, what you refuse to answer, which
      twenty numbers matter.
- [ ] Take questions down word for word, including the vague ones. "How are
      we doing" is an item.
- [ ] For each word with two meanings, get the story. A word with a safe
      default is a `prefer`. A word that has caused a bad decision is an
      `ask`, and the story is its `why`.
- [ ] For each of the twenty numbers, write down the figure, the period,
      the report, and any filter the report bakes in (a region, a product
      line, a currency).
- [ ] Note every phrase the owner uses that the catalog does not list.
      These are synonyms.
- [ ] Do not write down names of customers or employees that come up in
      examples. Reword the question to keep its shape.

## Writing the items

- [ ] Each question becomes an item with `source: interview`, the wording
      as spoken, a `spec` you are sure of, and the status a correct run
      should return. Leave `numbers` empty.
- [ ] Dates in questions are fixed dates, not "last month", so the item
      means the same thing next year.
- [ ] Each refusal from the interview is an `unanswerable` entry in
      `traps.yml` with a reason that says what to ask instead, and a trap
      item that expects the refusal.
- [ ] Add at least three `over_refusal` items: questions that sit near a
      refusal phrase and should be answered.
- [ ] Trap policies from the interview are proposals until the person who
      can approve them has. Mark them in the pull request.

## Filling and verifying

- [ ] Run in the client's environment, with their warehouse credentials:

      ```bash
      uv run understory fill --tenant . --set realistic
      uv run understory eval --tenant . --set realistic --deterministic
      uv run understory eval --tenant . --set trap --deterministic
      ```

- [ ] An item `fill` leaves empty has a wrong spec or needs server work.
      Fix the spec, or keep the item and say why in `notes`.
- [ ] For each of the twenty numbers, compare the snapshot with the
      owner's figure. A match, or a difference you can explain and the
      owner accepts, is verified:

      ```bash
      uv run understory verify --tenant . --set realistic <id> [<id>...]
      ```

- [ ] A difference you cannot explain is a finding. Leave the item
      unverified, write the two numbers and the report in `notes`, and take
      it to the owner before anything is deployed. It is either a bug in a
      model, a filter the report applies, or two definitions of one word.
      The third kind becomes a trap.
- [ ] There is no oracle on a real tenant. `verified: true` means a person
      checked the number against a named report. Say which report in
      `notes`.

## Before it ships

- [ ] Both sets pass the deterministic eval, or each failing item carries a
      note saying why.
- [ ] The pull request is in the client's repository and the data owner
      reviews it. The question text is theirs to approve.
- [ ] Every trap added or changed has a `why` and the name of who decided.
- [ ] A live eval run costs the client's or Polyculture's API credit. Give
      an estimate (item count times about four cents on Sonnet, as measured
      in October) and get a yes before running it.
- [ ] Write a dated note in the client's repository: how many items came
      from the interview, how many are verified, the findings, and the
      synonyms handed to the data team.

## Done when

Every question from the interview is an item or a synonym note. Every trap
from the interview is in `traps.yml` and approved or marked as a proposal.
The owner's numbers are verified or written up as findings. The first weekly
review ([weekly-review.md](weekly-review.md)) is on the calendar.
