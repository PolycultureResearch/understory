"""Check a tenant's golden items against the raw-table oracle.

For each item that ends in rows, three things are in play:

- the governed result: what the semantic layer returns for the item's spec,
  after traps and the default window;
- the oracle result: the same question answered from raw tables;
- the item's expected numbers, a snapshot of an earlier governed result.

The governed result against the oracle is semantic-layer accuracy. An item is
fit to be marked verified when the two agree on every cell and the expected
numbers are among the oracle's values.
"""

from __future__ import annotations

from typing import Any

import duckdb

from understory.harness.golden import GoldenItem
from understory.oracle import b2b_services, b2c_saas, cpg_wholesale, retail_dtc
from understory.oracle.base import TIME, Filter, NotCovered, Query, Values, Vertical, compute
from understory.oracle.base import normalize as _norm
from understory.oracle.report import EXACT, TOLERANCE, ItemCheck, Mismatch, OracleReport
from understory.server.service import Service
from understory.traps.match import check as check_traps
from understory.types import MetricSpec, Result, Status
from understory.warehouse.duckdb import LOCKDOWN

VERTICALS: dict[str, Vertical] = {
    v.name: v
    for v in (
        cpg_wholesale.VERTICAL,
        b2b_services.VERTICAL,
        retail_dtc.VERTICAL,
        b2c_saas.VERTICAL,
    )
}


def vertical_of(conn: Any) -> Vertical | None:
    """The vertical whose raw tables this warehouse holds, when the oracle has one."""
    tables = {
        f"{schema}.{name}"
        for schema, name in conn.execute(
            "select table_schema, table_name from information_schema.tables"
        ).fetchall()
    }
    return next((v for v in VERTICALS.values() if v.signature in tables), None)


def connect(service: Service) -> Any:
    """A second handle on the tenant's DuckDB file, with the service's settings.

    DuckDB shares one database instance per file in a process and refuses a
    second connection whose configuration differs.
    """
    cfg = service.tenant.warehouse
    if cfg.type != "duckdb":
        raise NotCovered("the oracle reads fake_companies DuckDB files only")
    return duckdb.connect(cfg.path, read_only=cfg.read_only, config=LOCKDOWN)


def check_items(service: Service, items: list[GoldenItem]) -> OracleReport:
    """Check every item. A warehouse the oracle cannot read gives a report with no vertical."""
    try:
        conn = connect(service)
    except NotCovered:
        return OracleReport(tenant=service.tenant.name, vertical=None)
    try:
        vertical = vertical_of(conn)
        report = OracleReport(
            tenant=service.tenant.name, vertical=vertical.name if vertical else None
        )
        for item in items:
            report.items.append(_check(service, conn, vertical, item))
        return report
    finally:
        conn.close()


def _check(service: Service, conn: Any, vertical: Vertical | None, item: GoldenItem) -> ItemCheck:
    out = ItemCheck(id=item.id, verdict="not_applicable", verified=item.verified)
    if item.spec is None or not item.expected.resolves:
        out.why = "the item ends without rows"
        return out
    if vertical is None:
        out.verdict, out.why = "not_covered", "no oracle for this warehouse"
        return out

    spec = item.metric_spec(with_answers=True)
    session = service.sessions.get(f"oracle:{item.id}")
    response = service.query_metrics(session, spec)
    if response.status != Status.resolved or response.result is None:
        out.why = f"the governed run returned {response.status}"
        return out
    prov = response.provenance
    assert prov is not None and prov.applied_time is not None
    out.metrics = list(prov.metrics)

    # The spec as it ran: traps may have swapped a metric or a dimension.
    final = _after_traps(service, spec)
    query = Query(
        group_by=tuple(prov.dimensions),
        where=tuple(Filter(w.dimension, w.op, tuple(w.values)) for w in final.where),
        start=prov.applied_time.start,
        end=prov.applied_time.end,
        grain=prov.applied_time.grain,
    )

    oracle: dict[str, Values] = {}
    try:
        for metric in prov.metrics:
            oracle[metric] = compute(conn, vertical, metric, query)
    except NotCovered as e:
        out.verdict, out.why = "not_covered", str(e)
        return out

    governed = _governed(response.result, prov.metrics, query)
    worst = 0.0
    agree = True
    for metric in prov.metrics:
        theirs, ours = governed[metric], oracle[metric]
        keys = set(theirs) if response.result.truncated else {*theirs, *ours}
        for key in sorted(keys, key=str):
            g, o = theirs.get(key), ours.get(key)
            out.cells += 1
            diff = _rel_diff(g, o)
            worst = max(worst, diff)
            if diff > TOLERANCE:
                agree = False
                out.mismatches.append(
                    Mismatch(metric=metric, group=[str(k) for k in key], governed=g, oracle=o)
                )
    out.max_rel_diff = worst
    out.exact = worst <= EXACT
    out.verdict = "agree" if agree else "disagree"

    pool = [v for values in oracle.values() for v in values.values() if v is not None]
    out.expected_missing = [e for e in item.expected.numbers if not _held(e, pool)]
    return out


def _after_traps(service: Service, spec: MetricSpec) -> MetricSpec:
    outcome = check_traps(
        spec,
        service.registry,
        service.catalog,
        max_clarifications=service.tenant.limits.max_clarifications,
        spec_disclosures=service.tenant.checks.spec_disclosures,
    )
    return outcome.spec


def _governed(result: Result, metrics: list[str], query: Query) -> dict[str, Values]:
    """The governed rows as values by group key, in the oracle's key order."""
    names = [c.name for c in result.columns]
    key_cols: list[int] = []
    for dim in query.group_by:
        match = [
            i
            for i, n in enumerate(names)
            if n == dim or (dim == TIME and n.startswith(f"{TIME}__"))
        ]
        if not match:
            raise NotCovered(f"no column for {dim} in the governed result")
        key_cols.append(match[0])
    out: dict[str, Values] = {}
    for metric in metrics:
        col = names.index(metric)
        out[metric] = {
            tuple(_norm(row[i]) for i in key_cols): (None if row[col] is None else float(row[col]))
            for row in result.rows
        }
    return out


def _rel_diff(governed: float | None, oracle: float | None) -> float:
    """Relative difference. Nothing and zero are the same amount: a day with no
    upgrades is a zero from MetricFlow and no row from the oracle. A null
    against any other number is a full disagreement."""
    if (governed or 0.0) == (oracle or 0.0):
        return 0.0
    if governed is None or oracle is None:
        return 1.0
    if governed == oracle:
        return 0.0
    return abs(governed - oracle) / max(abs(governed), abs(oracle))


def _held(expected: float, pool: list[float]) -> bool:
    """Is the snapshot number one of the oracle's values, to the digits it was written with?"""
    text = repr(float(expected))
    decimals = len(text.split(".")[1]) if "." in text and "e" not in text else 0
    slack = 0.5 * 10 ** (-decimals)
    return any(
        abs(v - expected) <= slack
        or (expected != 0 and abs(v - expected) / abs(expected) <= TOLERANCE)
        for v in pool
    )
