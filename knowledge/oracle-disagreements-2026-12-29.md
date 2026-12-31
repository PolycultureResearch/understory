# The oracle's first pass: where the semantic layer and the raw tables differ

2026-12-29. Item 3 of the correctness round. The oracle
(`src/understory/oracle/`) recomputes each golden item from the raw tables
fake_companies writes, without dbt or MetricFlow, and compares the result
with what the semantic layer returns for the same spec. Run on the four
fixture tenants at the pinned fake_companies commit (0618547).

Nothing in a dbt model was changed. This note is the list to review first.

## Result

140 golden items carry numbers. The oracle covers all of them.

| tenant | set | agree | disagree |
|---|---|---|---|
| bristlecone | trap | 11 | 0 |
| bristlecone | realistic | 19 | 0 |
| meridian | trap | 11 | 0 |
| meridian | realistic | 16 | 3 |
| alpenglow | trap | 8 | 0 |
| alpenglow | realistic | 22 | 1 |
| alpenglow | multiturn | 10 | 0 |
| white_cube | trap | 9 | 2 |
| white_cube | realistic | 24 | 4 |
| total | | 130 | 10 |

Every agreement is to float precision (relative difference under 1e-9), on
every cell of the result, not only on the expected numbers. The 130 are now
`verified: true` with `verified_by: oracle`. The ten are left unverified.

Semantic-layer accuracy on the golden sets is therefore 130/140, 93%. Agent
fidelity is what the evals measured before and is unchanged.

The ten items come from six causes. Three are bugs in fake_companies dbt
models or semantic models, three are definition questions. None is an oracle
bug that I could find; the checks on the oracle itself are at the end.

## Bugs in the dbt project

### 1. White Cube: subscriptions that start without a trial are never active

Item: `mrr_2025_01_31`. Governed 14,655.83, oracle 15,583.67.

`fct_subscription_days.sql:19` rebuilds each subscription's active plan from
its events and lists `trial_convert`, `upgrade`, `downgrade` and `resurrect`
as the events that put it on a plan. `direct_convert` is missing. A
subscription that starts paid with no trial (1,191 events in the data) has no
active days until its first upgrade or downgrade, if it ever has one.

On 2025-01-31 the mart holds 902 active subscriptions and the oracle 963. All
61 of the difference began with a `direct_convert`, and the other 902 match
to the cent. MRR is 6% low on that day.

It reaches every metric built on subscription days: `mrr`,
`active_subscriptions`, `subscription_day_count`, `arpu` and the denominator
of `customer_churn_rate`. The gap grows with the share of direct starts: by
2025-10-07 MRR is 43,386 governed against 48,040, 10% low. It also breaks the identity the context document
states: `new_mrr` does count direct conversions, so net new MRR over a window
no longer equals the change in MRR. On the oracle the identity holds to 1e-6
(`test_net_new_mrr_is_the_change_in_mrr`).

Still present on fake_companies main.

### 2. White Cube: MRR and ARPU by month add up the days

Items: `mrr_by_month_h1_2025`, `mrr_by_month_2026_q2`, `arpu_2025_07`.

| item | period | governed | oracle |
|---|---|---|---|
| `mrr_by_month_2026_q2` | April 2026 | 2,394,136.83 | 91,551.33 |
| `mrr_by_month_h1_2025` | January 2025 | 419,992 | 15,583.67 |
| `arpu_2025_07` | July 2025 | 483.80 | 17.03 |

The `mrr` measure is a plain sum over subscription days with no non-additive
dimension, so a month is the sum of its daily values, about thirty times the
level. The context document says the opposite in so many words: "the MRR for
a month is the value on its last day, and adding daily values together is
meaningless." ARPU divides that sum by a distinct count of subscriptions, so
it comes out at $484 on plans that cost $12 to $29 a month.

The one-day items (`mrr_2025_01_31`) do not show this, which is why the trap
set never caught it. The snapshot recorded the wrong number and has passed
ever since.

fake_companies main adds `non_additive_dimension: date_day, window_choice:
max` to the stock measures (commit 94a1286). Read, not run. Moving the pin
would fix this one and leave bug 1.

Meridian's `open_deals` and `open_pipeline_value` are the same kind of
measure with the same problem: open deals for May 2025 comes back as 23,925
against 855 on the last day. Their golden items use one-day windows and
agree, so the sets never saw it.

### 3. Meridian: deals whose close date failed to load are dropped

Items: `deals_2025_08` (governed 117 won, oracle 127),
`bookings_by_size_tier_2025`, `deals_won_by_source_2025`.

The generator plants a null fault on `crm.deals.closed_at` for deals created
2025-07-14 to 2025-07-17 (`deals_closed_at_nulls` in `meta.ground_truth`).
`fct_won_deals.sql` keeps `stage = 'closed_won' and closed_date is not null`,
so a won deal with no close date on its row is dropped with no trace. The
stage event stream has the close: the oracle reads `closed_won` and
`closed_lost` events and finds them all.

| | deals | value | closed between |
|---|---|---|---|
| won, no close date on the row | 11 | $388,900 | 2025-08-04 and 2025-09-02 |
| lost, no close date on the row | 147 | $6,673,100 | 2025-07-16 and 2025-10-11 |

Three things follow, and they pull in different directions.

- **Won deals are dropped.** Bookings for 2025 are $388,900 low, and
  `deals_won`, `avg_deal_size` and `sales_cycle_days` are off in August and
  September 2025 (117 won in August governed, 127 on the oracle).
- **Lost deals are counted correctly**, because `deals_lost` and
  `closed_deals` are counted from stage events, as the oracle counts them. So `win_rate`
  has a short numerator over a full denominator: 7.27% governed against
  7.89% for August 2025.
- **All 158 stay open forever.** `fct_deal_days.sql:21` treats a missing
  close date as still open. From mid July 2025 on, `open_deals` and
  `open_pipeline_value` carry deals that closed months ago: on 2025-10-05
  the governed figure is 747 open deals worth $32.8M, the oracle 590 worth
  $25.9M. Open pipeline is 27% too high and stays that way. The golden item
  for open pipeline is dated 2025-06-30, two weeks before the fault, which
  is why it agrees.

This one is arguable as a data fault that the model should surface, not
repair. Either way a silent drop is the worst of the three choices, and it is
the shape of error Understory exists to catch: a plausible number, governed,
and wrong. The volume check does not see it because the rows are there.

Still present on fake_companies main.

## Definition questions

These need a decision from you. The oracle follows the context document in
each case, and the semantic layer does something else that is defensible.

### 4. Alpenglow: is fulfillment time elapsed time or midnights crossed?

Item: `avg_fulfillment_days_2025_08`. Governed 4.983, oracle 4.897.

`fct_orders.sql:22` uses `date_diff('day', placed_at, delivered_at)`, which
counts day boundaries crossed: an order placed at 23:00 and delivered at
01:00 two days later counts as 2 days, and so does one placed at 01:00 and
delivered at 23:00 the next day but one. The oracle takes delivery time minus
order time in days with fractions. The context document says "the mean time
from order to delivery". The two differ by 0.09 days, 1.7%.

Meridian's `sales_cycle_days` uses the same function and the oracle agrees
there, because its reference uses calendar days too: a sales cycle in whole
days is the natural reading, and a fulfillment time in hours is. That
asymmetry is my judgment and you may want one rule for both.

### 5. White Cube: what is DAU over a month?

Item: `active_users_prefer_may_2025`. Governed 10,388, oracle 938.5.

`dau` is a distinct count of users. Asked for May with no daily grouping,
MetricFlow counts distinct users over the whole month, which is monthly
active users, and returns it under the name DAU. The oracle returns the mean
of the 31 daily values. At day grain the two agree.

This is a trap-set item: "active users" prefers `dau`, and the snapshot of
10,388 is what a user asking "how many active users did we have in May" gets
today. That may be the right answer to the question and the wrong name for
it. Options: leave it and add a disclosure, refuse `dau` without a day grain,
or add a `mau` metric and prefer it when the window is a month.

### 6. White Cube: customer churn rate over a month

Item: `customer_churn_rate_2026_06`. Governed 0.0458, oracle 0.00144.

The governed number is 243 cancels divided by 5,305 distinct subscriptions
active at any time in June. The context document says churn rate "divides
churn events by a daily snapshot, so read it at day grain or treat a monthly
figure as a rate per day". The oracle takes that literally: 243 cancels over
the month's subscription days, a rate per day.

Neither is the usual monthly churn (cancels over subscriptions active at the
start of the month). The governed number is close to it and readable; the
documented one is not what a person means by "churn in June". I would change
the context document and the metric to the usual definition. Bug 1 also
touches this metric's denominator.

## Beyond the golden sets: every metric, three shapes

The golden sets cover 57 of the 83 metrics, in the shapes people ask for.
`scripts/oracle_sweep.py` checks every metric over one month (May 2025), by
month over a quarter (Q3 2025) and by day over a week (2025-10-01 to 07),
with the spec sent straight to the semantic layer so no trap is in the way.

| tenant | checks | exact | within 0.5% | disagree | no reference | refused by MetricFlow |
|---|---|---|---|---|---|---|
| bristlecone | 24 | 24 | 0 | 0 | 0 | 0 |
| meridian | 45 | 34 | 0 | 11 | 0 | 0 |
| alpenglow | 66 | 63 | 0 | 3 | 0 | 0 |
| white_cube | 114 | 73 | 1 | 16 | 23 | 1 |
| total | 249 | 194 | 1 | 30 | 23 | 1 |

The 30 disagreements are twelve metrics, and every one falls under the six
causes above. The sweep found no seventh. What it added is reach: the
permanent inflation of Meridian's open pipeline, the summed stocks on
Meridian, and the size of the White Cube MRR gap later in the timeline.

The 23 without a reference are eight White Cube metrics no golden item uses
(`wau`, `member_activity_rate`, `paying_active_users`, `paying_user_days`,
`trial_active_days`, `trial_days_active`, `new_arpu`, `churn_arpu`).

## What to do with the ten items

They stay unverified and keep passing the deterministic run, because that run
compares the semantic layer with its own snapshot. `tests/test_oracle.py`
pins the list (`KNOWN_DISAGREEMENTS`): a new disagreement fails the test, and
so does a fix that is not taken off the list. When a model is fixed, the
order is: fix in fake_companies, move the pin, regenerate the manifest, run
`fill`, run `oracle --mark`, take the item off the list.

## Checks on the oracle itself

- **Independence.** The reference files read raw schemas only and import
  nothing but the oracle's own builder. Two tests enforce it. The references
  were written from the context documents and the raw tables; I read dbt
  model SQL only after a disagreement, to explain it.
- **Different inputs where the raw data allows.** A shipment's category comes
  from the product table and not the copy on the line. Net revenue is gross
  less discount and not the line's `net_amount`. A first order is found by
  ranking a customer's orders and not from `is_first_order`. A deal's close
  comes from stage events and not `closed_at`. Subscription state comes from
  events and not the subscription row. Each of these agreed with the
  semantic layer except where a finding above explains it.
- **It can fail.** A reference nudged by 2% turns its items to `disagree`
  (`test_a_wrong_reference_is_a_disagreement`). Raw shipments counted without
  removing duplicate loads differ from the deduplicated total
  (`test_duplicate_loads_would_show`).
- **Internal consistency.** Net new MRR over a window equals the change in
  the MRR level on the oracle, which is the identity the dbt model breaks.

## Limits

- Agreement shows two implementations match. Both could share a wrong reading
  of a definition. The references follow the context document, which was
  written from the same dbt project.
- Group-bys and filters are checked only where a golden item uses them. The
  sweep covers time shapes and no other dimension.
- Eight White Cube metrics have no reference, `wau` among them. No golden
  item with numbers uses any of them.
- One comparison rule is a judgment: nothing and zero count as the same
  amount, because MetricFlow returns 0 for a day with no upgrades and the
  oracle returns no row.
- The oracle reads DuckDB files from fake_companies. A client tenant has no
  oracle; its verified items come from a person and a known report.

## Update, same day

All six causes were fixed in fake_companies (PRs 11 to 16) and the pin was
moved. See `pin-move-2026-12-29.md` for the result and for the two
disagreements that remain outside the golden sets.
