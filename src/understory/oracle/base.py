"""The oracle's small query builder.

A vertical file declares facts and metrics. A fact is one SELECT over the raw
schemas the generator wrote, deduplicated, one row per business event, with a
date column and the dimensions a question can group or filter by. A metric is
an aggregate over one fact, a ratio of two metrics, or a function of several.

Nothing here reads dbt's output or the semantic manifest. The only thing the
oracle shares with the semantic layer is its vocabulary: metric names and
dimension names, which is how a golden spec says what it wants.

A golden spec maps onto a reference query the plain way: rows whose date falls
inside the window, filtered, grouped, aggregated. A dimension a fact does not
declare is `NotCovered`, never guessed.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

Key = tuple[Any, ...]
Values = dict[Key, float | None]

GRAINS = ("day", "week", "month", "quarter", "year")
TIME = "metric_time"

_OPS = {"eq": "=", "ne": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}


class NotCovered(Exception):
    """The oracle has no reference for this metric, dimension or shape."""


@dataclass(frozen=True)
class Fact:
    sql: str
    """SELECT over raw schemas. One row per business event, duplicates removed."""
    time: str
    """Column of `sql` holding the event's date or timestamp."""
    dimensions: dict[str, str] = field(default_factory=dict)
    """Semantic dimension name to a SQL expression over the columns of `sql`."""


@dataclass(frozen=True)
class Simple:
    fact: str
    expr: str
    """An aggregate over the fact's columns, e.g. `sum(cases)`."""
    where: str | None = None
    """A row filter that is part of the metric's definition."""


@dataclass(frozen=True)
class Level:
    """A stock, such as MRR or open pipeline: a value as of each day.

    Its value for a period is its value on the period's last day inside the
    window, and for a window with no time grouping, on the window's last day.
    Daily values are never added together.
    """

    fact: str
    """A fact with one row per thing per day it counts."""
    expr: str
    where: str | None = None


@dataclass(frozen=True)
class Ratio:
    numerator: str
    denominator: str
    """Names of two metrics of the same vertical. Each side is aggregated on
    its own, over the same window, filters and grouping, then divided."""


@dataclass(frozen=True)
class Derived:
    inputs: tuple[str, ...]
    combine: Callable[..., float | None]
    """Called per group with the inputs' values in order. A missing input is None."""


@dataclass(frozen=True)
class Custom:
    run: Callable[..., Values]
    """For a metric the builder cannot express, such as a rolling distinct
    count. Called as `run(conn, query)` and returns values by group key."""


Reference = Simple | Level | Ratio | Derived | Custom


@dataclass(frozen=True)
class Vertical:
    name: str
    facts: dict[str, Fact]
    metrics: dict[str, Reference]
    signature: str = ""
    """A raw table only this vertical's warehouses hold, as `schema.table`."""


@dataclass(frozen=True)
class Filter:
    dimension: str
    op: str
    values: tuple[Any, ...]


@dataclass(frozen=True)
class Query:
    """What a golden spec asks for, after traps and the default window."""

    group_by: tuple[str, ...] = ()
    where: tuple[Filter, ...] = ()
    start: date | None = None
    end: date | None = None
    grain: str | None = None

    @property
    def time_grain(self) -> str:
        return self.grain or "day"


def compute(conn: Any, vertical: Vertical, metric: str, query: Query) -> Values:
    """The metric's value per group, from raw tables."""
    ref = vertical.metrics.get(metric)
    if ref is None:
        raise NotCovered(f"no reference for metric {metric}")
    if isinstance(ref, Simple):
        return _simple(conn, vertical, ref, query)
    if isinstance(ref, Level):
        return _level(conn, vertical, ref, query)
    if isinstance(ref, Ratio):
        top = compute(conn, vertical, ref.numerator, query)
        bottom = compute(conn, vertical, ref.denominator, query)
        return {
            key: (_div(top.get(key), bottom.get(key))) for key in {*top, *bottom} if key in bottom
        }
    if isinstance(ref, Derived):
        parts = [compute(conn, vertical, name, query) for name in ref.inputs]
        keys = {key for part in parts for key in part}
        return {key: ref.combine(*[part.get(key) for part in parts]) for key in keys}
    return ref.run(conn, query)


def _div(top: float | None, bottom: float | None) -> float | None:
    if bottom in (None, 0):
        return None
    return (top or 0.0) / bottom


def _simple(conn: Any, vertical: Vertical, ref: Simple, query: Query) -> Values:
    sql, params = simple_sql(vertical, ref, query)
    rows = conn.execute(sql, params).fetchall()
    out: Values = {}
    for row in rows:
        *key, value = row
        out[tuple(normalize(k) for k in key)] = None if value is None else float(value)
    return out


def _level(conn: Any, vertical: Vertical, ref: Level, query: Query) -> Values:
    others = tuple(d for d in query.group_by if d != TIME)
    daily = _simple(
        conn,
        vertical,
        Simple(ref.fact, ref.expr, ref.where),
        replace(query, group_by=(TIME, *others), grain="day"),
    )
    if not daily:
        return {}
    last = query.end or max(key[0] for key in daily)
    by_time = TIME in query.group_by
    out: Values = {}
    for (day, *rest), value in daily.items():
        period = period_start(day, query.time_grain) if by_time else None
        closes = min(period_end(day, query.time_grain), last) if by_time else last
        if day != closes:
            continue
        parts = iter(rest)
        key = tuple(period if dim == TIME else next(parts) for dim in query.group_by)
        out[key] = value
    return out


def period_start(day: date, grain: str) -> date:
    if grain == "week":
        return day - timedelta(days=day.weekday())
    if grain == "month":
        return day.replace(day=1)
    if grain == "quarter":
        return date(day.year, 3 * ((day.month - 1) // 3) + 1, 1)
    if grain == "year":
        return date(day.year, 1, 1)
    return day


def period_end(day: date, grain: str) -> date:
    start = period_start(day, grain)
    if grain == "week":
        return start + timedelta(days=6)
    if grain == "month":
        months = 1
    elif grain == "quarter":
        months = 3
    elif grain == "year":
        months = 12
    else:
        return day
    month = start.month - 1 + months
    return date(start.year + month // 12, month % 12 + 1, 1) - timedelta(days=1)


def simple_sql(vertical: Vertical, ref: Simple, query: Query) -> tuple[str, list[Any]]:
    """The reference query for an aggregate metric, and its parameters."""
    fact = vertical.facts[ref.fact]
    day = f"cast({fact.time} as date)"
    select: list[str] = []
    for dim in query.group_by:
        if dim == TIME:
            if query.time_grain not in GRAINS:
                raise NotCovered(f"grain {query.time_grain}")
            select.append(f"cast(date_trunc('{query.time_grain}', {day}) as date)")
        else:
            select.append(_dimension(fact, ref.fact, dim))
    conditions: list[str] = []
    params: list[Any] = []
    if ref.where:
        conditions.append(f"({ref.where})")
    if query.start is not None:
        conditions.append(f"{day} >= ?")
        params.append(query.start)
    if query.end is not None:
        conditions.append(f"{day} <= ?")
        params.append(query.end)
    for f in query.where:
        expr = _dimension(fact, ref.fact, f.dimension)
        if f.op in ("in", "not_in"):
            marks = ", ".join("?" for _ in f.values)
            conditions.append(f"{expr} {'not in' if f.op == 'not_in' else 'in'} ({marks})")
            params.extend(f.values)
        elif f.op in _OPS and len(f.values) == 1:
            conditions.append(f"{expr} {_OPS[f.op]} ?")
            params.append(f.values[0])
        else:
            raise NotCovered(f"filter {f.op} with {len(f.values)} values")
    sql = f"select {', '.join([*select, ref.expr + ' as value'])}\nfrom (\n{fact.sql}\n) as f"
    if conditions:
        sql += "\nwhere " + "\n  and ".join(conditions)
    if select:
        sql += "\ngroup by " + ", ".join(str(i + 1) for i in range(len(select)))
    return sql, params


def _dimension(fact: Fact, fact_name: str, dim: str) -> str:
    expr = fact.dimensions.get(dim)
    if expr is None:
        raise NotCovered(f"dimension {dim} on {fact_name}")
    return f"({expr})"


def normalize(value: Any) -> Any:
    """A group value in the form both sides compare on: dates as dates, text as text."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, str) and len(value) >= 10 and value[4:5] == "-" and value[7:8] == "-":
        try:
            return datetime.fromisoformat(value).date()
        except ValueError:
            return value
    return value
