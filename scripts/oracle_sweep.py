"""Every metric of every fixture tenant against the oracle, in three shapes.

The golden sets check the shapes people ask for. This checks the rest: each
metric over one month, by month over a quarter, and by day over a week, with
no traps in the way (the spec goes straight to the semantic layer).

    uv run python scripts/oracle_sweep.py            # one line per check that is not exact
    uv run python scripts/oracle_sweep.py --all      # every check

About ten minutes on a cold compile cache, seconds on a warm one.
"""

from __future__ import annotations

import sys
from collections import Counter
from datetime import date

from understory.oracle.base import NotCovered, Query, compute
from understory.oracle.check import _governed, _rel_diff, connect, vertical_of
from understory.oracle.report import EXACT, TOLERANCE
from understory.server.service import Service
from understory.tenant import load_tenant, tenants_dir
from understory.types import MetricSpec

TENANTS = ["bristlecone", "meridian", "alpenglow", "white_cube"]
SHAPES = {
    "month": Query(start=date(2025, 5, 1), end=date(2025, 5, 31)),
    "by month": Query(
        group_by=("metric_time",), grain="month", start=date(2025, 7, 1), end=date(2025, 9, 30)
    ),
    "by day": Query(
        group_by=("metric_time",), grain="day", start=date(2025, 10, 1), end=date(2025, 10, 7)
    ),
}


def main(show_all: bool) -> None:
    totals: dict[str, Counter] = {}
    for tenant in TENANTS:
        service = Service(load_tenant(tenants_dir() / tenant))
        conn = connect(service)
        vertical = vertical_of(conn)
        count = totals.setdefault(tenant, Counter())
        try:
            for metric in sorted(service.catalog.metrics):
                for shape, q in SHAPES.items():
                    spec = MetricSpec(
                        metrics=[metric],
                        group_by=list(q.group_by),
                        time={"grain": q.grain, "start": q.start, "end": q.end},
                        question=metric,
                    )
                    try:
                        compiled = service.semantic.compile(spec)
                        result = service.warehouse.run(compiled.sql, timeout_s=120, row_cap=500)
                        governed = _governed(result, [metric], q)[metric]
                    except Exception as e:  # MetricFlow refuses some shapes
                        count["refused by the semantic layer"] += 1
                        print(f"{tenant} {metric} [{shape}] refused: {str(e).splitlines()[0][:90]}")
                        continue
                    try:
                        oracle = compute(conn, vertical, metric, q)
                    except NotCovered as e:
                        count["not covered"] += 1
                        if show_all:
                            print(f"{tenant} {metric} [{shape}] not covered: {e}")
                        continue
                    keys = {*governed, *oracle}
                    worst = max(
                        (_rel_diff(governed.get(k), oracle.get(k)) for k in keys), default=0
                    )
                    verdict = (
                        "exact" if worst <= EXACT else "agree" if worst <= TOLERANCE else "disagree"
                    )
                    count[verdict] += 1
                    if verdict != "exact" or show_all:
                        k = max(keys, key=lambda k: _rel_diff(governed.get(k), oracle.get(k)))
                        print(
                            f"{tenant} {metric} [{shape}] {verdict} {worst:.3g}: "
                            f"governed {governed.get(k)}, oracle {oracle.get(k)}"
                            f"{f' at {k[0]}' if k else ''}"
                        )
        finally:
            conn.close()
            service.close()
    print()
    for tenant, count in totals.items():
        print(tenant, dict(count))


if __name__ == "__main__":
    main("--all" in sys.argv[1:])
