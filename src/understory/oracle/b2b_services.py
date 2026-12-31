"""Reference metrics for the B2B services vertical (Meridian).

Written from the plain-words definitions in the tenant's context document and
the raw tables, without reading the dbt models. Every query reads the raw
schemas only: `crm` and `billing`.

Choices that are part of the reference:

- Every raw row is counted once: the latest load of each id is kept.
- A close is recorded in two places: the deal row (`stage` and `closed_at`)
  and the deal's `closed_won` or `closed_lost` stage event. Either one is
  enough. The outcome and the close date are read from the deal row, and
  from the stage event where the deal row lacks them. Each source has a
  planted fault (null close dates on the row, a week of dropped stage
  events), and the other source covers it.
- A deal's value and source come from the deal row. Its industry and size
  tier come from its account.
- Stage metrics count entries, so a deal that enters a stage twice counts
  twice.
- Sales cycle is whole calendar days from the creation date to the close date.
- A deal is open on a day when it was created on or before that day and had
  not closed by the end of it. A deal that closes on a day is not open on it.
  Open deals and open pipeline value are levels: over a window they are the
  value on its last day, and by month the value on each month's last day.
"""

from __future__ import annotations

from understory.oracle.base import Fact, Level, Ratio, Simple, Vertical

_DEALS = """
    select d.deal_id, d.account_id, d.source, d.amount, d.created_at,
           a.industry, a.size_tier, a.region
    from (
        select * from crm.deals
        qualify row_number() over (partition by deal_id order by _loaded_at desc) = 1
    ) as d
    left join (
        select * from crm.accounts
        qualify row_number() over (partition by account_id order by _loaded_at desc) = 1
    ) as a using (account_id)
"""

_STAGE_EVENTS = """
    select * from crm.deal_stage_events
    qualify row_number() over (partition by event_id order by _loaded_at desc) = 1
"""

# One row per deal that closed, with the outcome and the moment it closed.
_CLOSES = f"""
    select deal_id,
           coalesce(case when d.stage in ('closed_won', 'closed_lost') then d.stage end,
                    e.outcome) as outcome,
           coalesce(d.closed_at, e.closed_at) as closed_at
    from (
        select * from crm.deals
        qualify row_number() over (partition by deal_id order by _loaded_at desc) = 1
    ) as d
    left join (
        select deal_id, arg_min(stage, occurred_at) as outcome, min(occurred_at) as closed_at
        from ({_STAGE_EVENTS}) as s
        where stage in ('closed_won', 'closed_lost')
        group by deal_id
    ) as e using (deal_id)
    where coalesce(d.closed_at, e.closed_at) is not null
      and (d.stage in ('closed_won', 'closed_lost') or e.outcome is not null)
"""

DEALS = f"select * from ({_DEALS}) as d"

CLOSED_DEALS = f"""
    select d.*, c.outcome, c.closed_at,
           date_diff('day', cast(d.created_at as date), cast(c.closed_at as date)) as cycle_days
    from ({_CLOSES}) as c
    join ({_DEALS}) as d using (deal_id)
"""

STAGE_ENTRIES = f"""
    select e.event_id, e.stage, e.occurred_at, d.source, d.industry, d.size_tier
    from ({_STAGE_EVENTS}) as e
    join ({_DEALS}) as d using (deal_id)
"""

# One row per deal per day it was open.
OPEN_DEAL_DAYS = f"""
    select days.day, d.deal_id, d.amount, d.source, d.industry, d.size_tier
    from ({_DEALS}) as d
    left join (
        select deal_id, min(closed_at) as closed_at from ({_CLOSES}) as c group by deal_id
    ) as c using (deal_id)
    join (
        select cast(unnest(generate_series(
            (select cast(min(created_at) as date) from crm.deals),
            (select cast(max(occurred_at) as date) from crm.deal_stage_events),
            interval 1 day)) as date) as day
    ) as days
      on days.day >= cast(d.created_at as date)
     and (c.closed_at is null or days.day < cast(c.closed_at as date))
"""

INVOICES = """
    select * from billing.invoices
    qualify row_number() over (partition by invoice_id order by _loaded_at desc) = 1
"""

PAYMENTS = """
    select * from billing.payments
    qualify row_number() over (partition by payment_id order by _loaded_at desc) = 1
"""

_DEAL_DIMS = {"source": "source", "industry": "industry", "size_tier": "size_tier"}


def _dims(entity: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    return {f"{entity}__{name}": expr for name, expr in {**_DEAL_DIMS, **(extra or {})}.items()}


VERTICAL = Vertical(
    name="b2b_services",
    signature="crm.deal_stage_events",
    facts={
        "deals": Fact(sql=DEALS, time="created_at", dimensions=_dims("deal", {"region": "region"})),
        "closed_deals": Fact(
            sql=CLOSED_DEALS,
            time="closed_at",
            dimensions={
                **_dims("won_deal"),
                **_dims("closed_deal"),
                **_dims("deal", {"region": "region"}),
            },
        ),
        "stage_entries": Fact(
            sql=STAGE_ENTRIES, time="occurred_at", dimensions=_dims("stage_event")
        ),
        "open_deal_days": Fact(sql=OPEN_DEAL_DAYS, time="day", dimensions=_dims("deal_day")),
        "invoices": Fact(sql=INVOICES, time="issued_at"),
        "payments": Fact(sql=PAYMENTS, time="paid_at"),
    },
    metrics={
        "leads": Simple("deals", "count(*)"),
        "qualified_deals": Simple("stage_entries", "count(*)", where="stage = 'qualified'"),
        "proposals_sent": Simple("stage_entries", "count(*)", where="stage = 'proposal'"),
        "negotiations": Simple("stage_entries", "count(*)", where="stage = 'negotiation'"),
        "deals_won": Simple("closed_deals", "count(*)", where="outcome = 'closed_won'"),
        "deals_lost": Simple("closed_deals", "count(*)", where="outcome = 'closed_lost'"),
        "closed_deals": Simple("closed_deals", "count(*)"),
        "win_rate": Ratio("deals_won", "closed_deals"),
        "bookings": Simple("closed_deals", "sum(amount)", where="outcome = 'closed_won'"),
        "avg_deal_size": Ratio("bookings", "deals_won"),
        "sales_cycle_days": Simple(
            "closed_deals", "avg(cycle_days)", where="outcome = 'closed_won'"
        ),
        "open_deals": Level("open_deal_days", "count(*)"),
        "open_pipeline_value": Level("open_deal_days", "sum(amount)"),
        "invoiced_revenue": Simple("invoices", "sum(amount)"),
        "collected_cash": Simple("payments", "sum(amount)"),
    },
)
