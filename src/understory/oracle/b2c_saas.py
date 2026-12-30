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
- Customer churn rate is cancels over subscription days, a rate per day, as
  the context document describes it.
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
        "customer_churn_rate": Ratio("churned_subscriptions", "subscription_day_count"),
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
        "sessions": Simple("sessions", "count(*)"),
        "signup_sessions": Simple("sessions", "count(*)", where="user_id is not null"),
        "visit_signup_rate": Ratio("signup_sessions", "sessions"),
        "marketing_spend": Simple("ad_spend", "sum(spend)"),
    },
)
