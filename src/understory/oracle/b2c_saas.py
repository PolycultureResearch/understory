"""Reference metrics for the B2C SaaS vertical (White Cube).

Written from the plain-words definitions in the tenant's context document and
the raw tables, without reading the dbt models. Every query reads the raw
schemas only: `app_db`, `billing`, `product`, `web`, `ad_platform`.

Choices that are part of the reference:

- Every raw row is counted once: the latest load of each id is kept.
- A subscription's paid state is rebuilt from its event stream. A convert,
  direct convert, resurrect, upgrade or downgrade puts it on the event's
  `to_plan`; a cancel ends it. It is active on a day when its last event on
  or before that day left it on a plan. The `status`, `plan_id` and date
  columns on the subscription row are not read.
- A plan's MRR is its price, divided by twelve for an annual plan.
- MRR and active subscriptions are levels: over a window they are the value
  on its last day, and by month the value on each month's last day. ARPU is
  the ratio of those two levels.
- An MRR movement is dated by its event. New MRR is the plan's MRR on a
  trial convert, direct convert or resurrect. Expansion and contraction are
  the difference between the two plans on an upgrade or downgrade. Churned
  MRR is the cancelled plan's MRR. The movement's plan is the plan after the
  event, and for a cancel the plan that was cancelled.
- A trial is a `trial_start` event, dated by it. It converted when the same
  subscription has a `trial_convert` event, and its plan is the plan it
  converted to. It activated when its user uploaded work within seven days
  of the start.
- A subscription's paid start is its first trial convert, direct convert or
  resurrect. It comes up for renewal on each calendar anniversary of that
  start: every month on a monthly plan, every year on an annual plan, with a
  day the month lacks moved to the month's last day. The billing period is
  that of the plan it started on.
- A renewal that came due either happened or was prevented by a cancel. A
  cancel is counted once, on the renewal date it prevented. Renewals dated
  after the last day of the event stream are not counted yet.
- Customer churn rate is churned renewals over renewals that came due. Daily
  churn rate is cancels over subscription days, a rate per day, with the
  cancel counted on the day it happened.
- DAU is distinct active users per day. Over a longer period it is the mean
  of the daily values, never the distinct users of the whole period.
- Revenue is succeeded payments by payment date. Payment failure rate is
  failed attempts over all attempts.
- A session ended in a signup when it carries a user id.
"""

from __future__ import annotations

from typing import Any

from understory.oracle.base import (
    TIME,
    Custom,
    Derived,
    Fact,
    Level,
    Query,
    Ratio,
    Simple,
    Values,
    Vertical,
    period_start,
    simple_sql,
)


def _latest(table: str, key: str) -> str:
    return (
        f"select * from {table} "
        f"qualify row_number() over (partition by {key} order by _loaded_at desc) = 1"
    )


_EVENTS = _latest("app_db.subscription_events", "event_id")
_USERS = _latest("app_db.users", "user_id")

_PLANS = f"""
    select plan_id, name as plan,
           case when billing_period = 'annual' then price / 12.0 else price end as plan_mrr
    from ({_latest("app_db.plans", "plan_id")}) as p
"""

_USER_COLUMNS = "u.country, u.signup_channel, u.device_at_signup"

# The plan each subscription is on after each of its events, and until when.
_STATES = f"""
    select e.subscription_id, e.user_id,
           cast(e.occurred_at as date) as from_day,
           lead(cast(e.occurred_at as date)) over (
               partition by e.subscription_id order by e.occurred_at, e.event_id
           ) as until_day,
           case when e.event_type in
               ('trial_convert', 'direct_convert', 'resurrect', 'upgrade', 'downgrade')
           then e.to_plan_id end as plan_id
    from ({_EVENTS}) as e
"""

# One row per subscription per day it was on a paid plan.
SUBSCRIPTION_DAYS = f"""
    select days.day, s.subscription_id, p.plan, p.plan_mrr, {_USER_COLUMNS}
    from ({_STATES}) as s
    join ({_PLANS}) as p using (plan_id)
    left join ({_USERS}) as u using (user_id)
    join (
        select cast(unnest(generate_series(
            (select cast(min(occurred_at) as date) from app_db.subscription_events),
            (select cast(max(occurred_at) as date) from app_db.subscription_events),
            interval 1 day)) as date) as day
    ) as days
      on days.day >= s.from_day and (s.until_day is null or days.day < s.until_day)
"""

_STARTS = f"""
    select subscription_id, user_id, occurred_at as started_at, to_plan_id as start_plan_id
    from ({_EVENTS}) as e
    where event_type in ('trial_convert', 'direct_convert', 'resurrect')
    qualify row_number() over (partition by subscription_id order by occurred_at, event_id) = 1
"""

# One row per renewal that came due: the k-th anniversary of the paid start,
# for every k whose term began before the subscription was cancelled.
RENEWALS = f"""
    select r.subscription_id, r.k, r.renewal_at, r.billing_period,
           r.canceled_at is not null and r.canceled_at <= r.renewal_at as churned,
           (
               select p.plan from ({_EVENTS}) as e join ({_PLANS}) as p on p.plan_id = e.to_plan_id
               where e.subscription_id = r.subscription_id and e.occurred_at < r.renewal_at
                 and e.event_type in
                     ('trial_convert', 'direct_convert', 'resurrect', 'upgrade', 'downgrade')
               order by e.occurred_at desc, e.event_id desc limit 1
           ) as plan,
           {_USER_COLUMNS}
    from (
        select s.subscription_id, s.user_id, s.billing_period, s.canceled_at, k,
               s.started_at + to_months(k * s.months) as renewal_at,
               s.started_at + to_months((k - 1) * s.months) as term_start_at
        from (
            select st.*, pl.billing_period,
                   case when pl.billing_period = 'annual' then 12 else 1 end as months,
                   (select min(c.occurred_at) from ({_EVENTS}) as c
                    where c.subscription_id = st.subscription_id and c.event_type = 'cancel'
                   ) as canceled_at
            from ({_STARTS}) as st
            join ({_latest("app_db.plans", "plan_id")}) as pl on pl.plan_id = st.start_plan_id
        ) as s, generate_series(1, 400) as g(k)
        where s.started_at + to_months((k - 1) * s.months)
              <= (select max(occurred_at) from app_db.subscription_events)
    ) as r
    left join ({_USERS}) as u using (user_id)
    where (r.k = 1 or r.canceled_at is null or r.term_start_at < r.canceled_at)
      and cast(r.renewal_at as date)
          <= (select cast(max(occurred_at) as date) from app_db.subscription_events)
"""

MOVEMENTS = f"""
    select e.event_id, e.event_type, e.occurred_at,
           coalesce(t.plan, f.plan) as plan,
           coalesce(t.plan_mrr, 0) as to_mrr, coalesce(f.plan_mrr, 0) as from_mrr,
           {_USER_COLUMNS}
    from ({_EVENTS}) as e
    left join ({_PLANS}) as t on t.plan_id = e.to_plan_id
    left join ({_PLANS}) as f on f.plan_id = e.from_plan_id
    left join ({_USERS}) as u using (user_id)
    where e.event_type in
        ('trial_convert', 'direct_convert', 'resurrect', 'upgrade', 'downgrade', 'cancel')
"""

TRIALS = f"""
    select t.event_id, t.occurred_at as trial_start_at, c.plan,
           c.subscription_id is not null as converted,
           exists (
               select 1 from product.events as w
               where w.user_id = t.user_id and w.event_name = 'upload_work'
                 and w.occurred_at >= t.occurred_at
                 and w.occurred_at < t.occurred_at + interval 7 day
           ) as activated,
           {_USER_COLUMNS}
    from ({_EVENTS}) as t
    left join (
        select e.subscription_id, any_value(p.plan) as plan
        from ({_EVENTS}) as e
        join ({_PLANS}) as p on p.plan_id = e.to_plan_id
        where e.event_type = 'trial_convert'
        group by e.subscription_id
    ) as c using (subscription_id)
    left join ({_USERS}) as u using (user_id)
    where t.event_type = 'trial_start'
"""

PRODUCT_EVENTS = _latest("product.events", "event_id")


def _user_dims(*entities: str) -> dict[str, str]:
    columns = {
        "country": "country",
        "signup_channel": "signup_channel",
        "device": "device_at_signup",
    }
    return {f"{e}__{name}": expr for e in entities for name, expr in columns.items()}


def _dau(conn: Any, query: Query) -> Values:
    """Distinct active users per day, averaged over each period asked for."""
    others = tuple(d for d in query.group_by if d != TIME)
    daily_query = Query(
        group_by=(TIME, *others),
        where=query.where,
        start=query.start,
        end=query.end,
        grain="day",
    )
    sql, params = simple_sql(
        VERTICAL, Simple("product_events", "count(distinct user_id)"), daily_query
    )
    sums: dict[tuple, list[float]] = {}
    for day, *rest in conn.execute(sql, params).fetchall():
        *dims, value = rest
        parts = iter(dims)
        key = tuple(
            period_start(day, query.time_grain) if dim == TIME else next(parts)
            for dim in query.group_by
        )
        sums.setdefault(key, []).append(float(value))
    return {key: sum(values) / len(values) for key, values in sums.items()}


def _net(new: float | None, up: float | None, down: float | None, churn: float | None) -> float:
    return (new or 0.0) + (up or 0.0) - (down or 0.0) - (churn or 0.0)


_NEW = "event_type in ('trial_convert', 'direct_convert', 'resurrect')"

VERTICAL = Vertical(
    name="b2c_saas",
    signature="app_db.subscription_events",
    facts={
        "subscription_days": Fact(
            sql=SUBSCRIPTION_DAYS,
            time="day",
            dimensions={"subscription_day__plan": "plan", **_user_dims("user")},
        ),
        "renewals": Fact(
            sql=RENEWALS,
            time="renewal_at",
            dimensions={
                "renewal__plan": "plan",
                "renewal__billing_period": "billing_period",
                **_user_dims("user"),
            },
        ),
        "movements": Fact(
            sql=MOVEMENTS,
            time="occurred_at",
            dimensions={"mrr_movement__plan": "plan", **_user_dims("user")},
        ),
        "trials": Fact(
            sql=TRIALS,
            time="trial_start_at",
            dimensions={"trial__plan": "plan", **_user_dims("trial", "user")},
        ),
        "users": Fact(sql=_USERS, time="created_at", dimensions=_user_dims("user")),
        "payments": Fact(sql=_latest("billing.payments", "payment_id"), time="created_at"),
        "product_events": Fact(
            sql=PRODUCT_EVENTS,
            time="occurred_at",
            dimensions={
                "product_event__plan": "plan_at_event",
                "product_event__country": "country",
                "product_event__device": "device",
            },
        ),
        "sessions": Fact(
            sql=_latest("web.sessions", "session_id"),
            time="started_at",
            dimensions={
                "session__channel": "channel",
                "session__device": "device",
                "session__country": "country",
            },
        ),
        "ad_spend": Fact(
            sql=_latest("ad_platform.ad_spend", "spend_id"),
            time="date",
            dimensions={"spend__channel": "channel"},
        ),
    },
    metrics={
        "mrr": Level("subscription_days", "sum(plan_mrr)"),
        "active_subscriptions": Level("subscription_days", "count(distinct subscription_id)"),
        "arpu": Ratio("mrr", "active_subscriptions"),
        "subscription_day_count": Simple("subscription_days", "count(*)"),
        "new_mrr": Simple("movements", "sum(to_mrr)", where=_NEW),
        "expansion_mrr": Simple(
            "movements", "sum(to_mrr - from_mrr)", where="event_type = 'upgrade'"
        ),
        "contraction_mrr": Simple(
            "movements", "sum(from_mrr - to_mrr)", where="event_type = 'downgrade'"
        ),
        "churned_mrr": Simple("movements", "sum(from_mrr)", where="event_type = 'cancel'"),
        "net_new_mrr": Derived(
            ("new_mrr", "expansion_mrr", "contraction_mrr", "churned_mrr"), _net
        ),
        "new_subscriptions": Simple("movements", "count(*)", where=_NEW),
        "reactivations": Simple("movements", "count(*)", where="event_type = 'resurrect'"),
        "direct_conversions": Simple(
            "movements", "count(*)", where="event_type = 'direct_convert'"
        ),
        "churned_subscriptions": Simple("movements", "count(*)", where="event_type = 'cancel'"),
        "daily_churn_rate": Ratio("churned_subscriptions", "subscription_day_count"),
        "subscriptions_up_for_renewal": Simple("renewals", "count(*)"),
        "churned_renewals": Simple("renewals", "count(*)", where="churned"),
        "customer_churn_rate": Ratio("churned_renewals", "subscriptions_up_for_renewal"),
        "trials_started": Simple("trials", "count(*)"),
        "trial_conversions": Simple("trials", "count(*)", where="converted"),
        "trial_conversion_rate": Ratio("trial_conversions", "trials_started"),
        "activated_trials": Simple("trials", "count(*)", where="activated"),
        "trial_activation_rate": Ratio("activated_trials", "trials_started"),
        "signups": Simple("users", "count(*)"),
        "revenue": Simple("payments", "sum(amount)", where="status = 'succeeded'"),
        "payments": Simple("payments", "count(*)"),
        "failed_payments": Simple("payments", "count(*)", where="status = 'failed'"),
        "payment_failure_rate": Ratio("failed_payments", "payments"),
        "product_events": Simple("product_events", "count(*)"),
        "dau": Custom(_dau),
        "active_user_days": Simple(
            "product_events", "count(distinct (user_id, cast(occurred_at as date)))"
        ),
        "days_with_activity": Simple("product_events", "count(distinct cast(occurred_at as date))"),
        "sessions": Simple("sessions", "count(*)"),
        "signup_sessions": Simple("sessions", "count(*)", where="user_id is not null"),
        "visit_signup_rate": Ratio("signup_sessions", "sessions"),
        "marketing_spend": Simple("ad_spend", "sum(spend)"),
    },
)
