# Multi-turn sets for the other three tenants

2026-12-29. Item 4 of the correctness round. Alpenglow had the only
multi-turn set, so the follow-up result in `followup-question-2026-10-12.md`
rested on one vertical and one trap registry. Bristlecone, Meridian and White
Cube now have `golden/multiturn.yml` with the same mix: four carry-over,
three synonym, three explicit, ten items each.

## What is in them

| tenant | swaps tested | the ask | explicit candidates |
|---|---|---|---|
| bristlecone | revenue to wholesale net revenue (5), spend to trade spend (1) | units, twice (carry-over and "volume") | POS dollars, shipped cases, marketing spend |
| meridian | deals to deals won (4), pipeline to open pipeline value (1) | revenue, twice (carry-over and "sales") | bookings, collected cash, leads |
| white_cube | churn to churned MRR (3), conversion to trial conversion rate (2), active users to DAU (1) | revenue, once (carry-over) | net new MRR, churned subscriptions, trial conversions |

Each tenant's one ask is in the set with its word in an earlier turn only,
because a skipped ask is the failure the data owner would mind most. Each
spec names the metric a model would plausibly send once the trap word was
gone, so the deterministic run shows the traps check repairing it when it
can hear everything the user said.

Windows avoid the planted faults and the periods where the oracle found the
semantic layer wrong (`oracle-disagreements-2026-12-29.md`): no MRR over a
month, no Meridian window from July 2025 on, DAU on one day.

## Deterministic result

| tenant | passed | first-turn | asks |
|---|---|---|---|
| bristlecone | 10/10 | 80% | 2 |
| meridian | 10/10 | 80% | 2 |
| white_cube | 10/10 | 90% | 1 |

First-turn is below 100% only by the asks, which are expected. The other
nine sets are unchanged: trap 11/11, 14/14, 14/14, 14/14; realistic 23/23,
20/20, 20/20, 28/28; alpenglow multi-turn 10/10. Tests 364 to 370, 1 skipped.

## One thing the authoring found: a swap the server cannot make

On Meridian, "how many deals in Q1" then "split that by source" has no
repair if the model sends the wrong metric. `deals_won` lives on the won
deals model and `leads`, `closed_deals` and `open_deals` on the deals model,
and the two share no dimension. A spec of `leads` by `deal__source` cannot
be swapped to `deals_won`, so the server keeps leads and says so:

    'deals' is read as Leads because of the group by deal__source, which
    Deals Won does not carry.

That is the designed behaviour and the sentence is honest. The number is
1,707 leads for one source where the first turn's answer counted 114 won
deals, so the sentence is carrying a lot. The two grouped Meridian items
(`deals_then_by_source`, `deals_by_channel_q1_2025`) therefore hold the
right spec, won deals by the won deal's source, and a live run measures
whether the model sends it. Alpenglow does not have this shape: gross and
net revenue share every dimension.

Not changed here. Options if it matters: join the won deals model to the
deal's dimensions in fake_companies, or have the server ask when a prefer
cannot be honoured. The second is a trap-policy change and yours to make.

## Live run: command and cost, not run

```bash
for t in bristlecone meridian white_cube; do
  uv run understory eval --tenant tenants/$t --set multiturn          # harness
  uv run understory eval --tenant tenants/$t --set multiturn --byo    # connector surfaces only
done
```

Thirty items, two modes, one repeat: 60 item runs on the default model
(`anthropic/claude-sonnet-5`). With `ANTHROPIC_API_KEY` set these go straight
to Anthropic and spend that credit. The October runs on Alpenglow's
multi-turn set cost 3.4 to 4.3 cents per item, so the estimate is $2 to $3.
Adding `--repeat 5`, which is what the October comparison used, is 300 item
runs and $10 to $13. Prices are from October and not rechecked.

## Not done

- No live run, so nothing here says how often a model loses the word on
  these tenants. That is what the command above measures.
- The items are unverified on this branch. Once the oracle PR is merged,
  `understory oracle --tenant tenants/<t> --set multiturn --mark` checks them
  against the raw tables.
- Dimension-role carry-over (the role word in an earlier turn, a different
  metric later) is covered once per tenant at most.
