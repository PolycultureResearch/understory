"""What ad hoc SQL used that the semantic layer does not expose.

An `ungoverned_sql` gap is keyed on what was missing, like the other gap
kinds, so the backlog groups questions by the thing the data team would have
to build. The answer comes from the SQL and the catalog alone:

1. a table no semantic model covers: the relation
2. columns on a covered table that no dimension, measure or entity is built
   on: the columns
3. every column governed, so the measure or the combination is missing: the
   relations and the aggregates
4. none of these (a row listing, `select *`): the relations

Design and trade-offs: knowledge/gap-key-2026-12-29.md.
"""

from __future__ import annotations

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from understory.types import Catalog


def sql_gap(
    sql: str, *, dialect: str, catalog: Catalog, relations: list[str]
) -> tuple[str, list[str]]:
    """`(key, missing)` for an `ungoverned_sql` gap.

    `relations` is what the guard saw the SQL read. `missing` holds the
    uncovered tables and ungoverned columns, and is empty under rules 3 and 4.
    """
    touched = ",".join(relations) or "sql"
    try:
        stmt = parse_one(sql, read=dialect)
        missing = _missing(stmt, catalog, relations)
    except (SqlglotError, ValueError, AttributeError, KeyError, TypeError):
        # The guard already accepted this SQL. A key is never worth an error.
        return touched, []
    if missing:
        return ",".join(missing), missing
    aggregates = _aggregates(stmt, dialect)
    if aggregates:
        return f"{touched}: {', '.join(aggregates)}", []
    return touched, []


def _missing(stmt: exp.Expression, catalog: Catalog, relations: list[str]) -> list[str]:
    governed = _Governed(catalog)
    out = {r for r in relations if governed.columns(r) is None}
    select_aliases = {a.alias.lower() for a in stmt.find_all(exp.Alias) if a.alias}

    for scope in traverse_scope(stmt):
        tables = [_dotted(s) for s in scope.sources.values() if isinstance(s, exp.Table)]
        for column in scope.columns:
            name = column.name.lower()
            if column.table:
                source = scope.sources.get(column.table)
                if not isinstance(source, exp.Table):
                    continue  # a CTE or subquery column; its own scope names the real one
                candidates = [_dotted(source)]
            elif name in select_aliases:
                continue  # `order by n`, not a column of any table
            else:
                candidates = tables
            covered = [r for r in candidates if governed.columns(r) is not None]
            if not covered:
                continue  # only uncovered tables in reach, and the table is the key
            if any(name in governed.columns(r) for r in covered):  # type: ignore[operator]
                continue
            out.add(f"{candidates[0]}.{name}" if len(candidates) == 1 else name)
    return sorted(out, key=str.lower)


def _aggregates(stmt: exp.Expression, dialect: str) -> list[str]:
    """Each aggregate as text, without table qualifiers, so aliases do not split a key."""
    out: set[str] = set()
    for agg in stmt.find_all(exp.AggFunc):
        bare = agg.copy()
        for column in bare.find_all(exp.Column):
            column.set("table", None)
        out.add(bare.sql(dialect=dialect).lower())
    return sorted(out)


def _dotted(table: exp.Table) -> str:
    return ".".join(p for p in (table.catalog, table.db, table.name) if p)


def _parts(relation: str) -> tuple[str, ...]:
    return tuple(p.strip('"`[] ').lower() for p in relation.split(".") if p.strip('"`[] '))


class _Governed:
    """Governed columns by relation, however much of the relation the SQL spelled out."""

    def __init__(self, catalog: Catalog) -> None:
        self._by_parts = {_parts(r): set(cols) for r, cols in catalog.columns.items()}
        self._seen: dict[str, set[str] | None] = {}

    def columns(self, relation: str) -> set[str] | None:
        """None when no semantic model is built on the relation."""
        if relation not in self._seen:
            want = _parts(relation)
            found: set[str] | None = None
            for have, cols in self._by_parts.items():
                n = min(len(want), len(have))
                if n and want[-n:] == have[-n:]:
                    found = (found or set()) | cols
            self._seen[relation] = found
        return self._seen[relation]
