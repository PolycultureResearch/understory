"""The ground-truth oracle: reference metrics from raw tables.

The unit tests build a tiny warehouse in memory. The tests marked `fake_db`
run the four tenants' golden sets and hold the list of known disagreements,
so a new one fails here and a fixed one has to be taken off the list.
"""

from __future__ import annotations

import ast
import shutil
from datetime import date
from pathlib import Path

import duckdb
import pytest
from typer.testing import CliRunner

import understory.oracle as oracle_pkg
from understory.cli import app
from understory.harness.authoring import set_verified
from understory.harness.deterministic import run_deterministic
from understory.harness.golden import load_golden, split_open
from understory.oracle import b2b_services, b2c_saas, cpg_wholesale, retail_dtc
from understory.oracle.base import (
    Derived,
    Fact,
    Filter,
    Level,
    NotCovered,
    Query,
    Ratio,
    Simple,
    Vertical,
    compute,
    period_end,
    period_start,
)
from understory.oracle.check import _governed, _rel_diff, check_items, connect, vertical_of
from understory.oracle.report import TOLERANCE
from understory.server.service import Service
from understory.tenant import load_tenant, tenants_dir
from understory.types import MetricSpec

VERTICALS = [cpg_wholesale, b2b_services, retail_dtc, b2c_saas]

# Every disagreement between the semantic layer and the oracle on a golden
# item, by tenant and set. There are none at fake_companies c878f32: the six
# causes in knowledge/oracle-disagreements-2026-12-29.md were fixed upstream.
KNOWN_DISAGREEMENTS: dict[tuple[str, str], set[str]] = {}

# Two disagreements remain outside the golden sets. Each is a planted fault
# that one side reads through and the other does not. They are written up in
# knowledge/pin-move-2026-12-29.md.
PLANTED_FAULT_SPLITS = [
    # Half the stage events for 2025-10-06 to 10-12 are dropped. The governed
    # closed_deals counts stage events; the oracle also reads the deal row.
    ("meridian", "closed_deals", date(2025, 10, 6), date(2025, 10, 12)),
    # 60% of order lines for 2025-09-15 to 09-17 are dropped. The governed
    # margin_rate divides line margin by order revenue; the oracle divides
    # line margin by line revenue.
    ("alpenglow", "margin_rate", date(2025, 9, 1), date(2025, 9, 30)),
]


# --------------------------------------------------------------------------- #
# The builder, on a warehouse small enough to check by hand
# --------------------------------------------------------------------------- #


@pytest.fixture
def tiny():
    conn = duckdb.connect()
    conn.execute("create schema raw")
    conn.execute(
        "create table raw.sales (id int, day date, region varchar, amount double, units int,"
        " _loaded_at timestamp)"
    )
    conn.execute(
        """insert into raw.sales values
        (1, '2025-01-05', 'west', 100, 1, '2025-01-06'),
        (2, '2025-01-20', 'east', 50, 2, '2025-01-21'),
        (2, '2025-01-20', 'east', 50, 2, '2025-01-22'),
        (3, '2025-02-03', 'west', 30, 3, '2025-02-04'),
        (4, '2025-03-01', 'east', 999, 9, '2025-03-02')"""
    )
    conn.execute("create table raw.stock (day date, item varchar, on_hand int)")
    conn.execute(
        """insert into raw.stock values
        ('2025-01-30', 'a', 5), ('2025-01-31', 'a', 7), ('2025-01-31', 'b', 1),
        ('2025-02-27', 'a', 9), ('2025-02-28', 'a', 4)"""
    )
    sales = Fact(
        sql="select * from raw.sales"
        " qualify row_number() over (partition by id order by _loaded_at desc) = 1",
        time="day",
        dimensions={"sale__region": "region"},
    )
    vertical = Vertical(
        name="tiny",
        facts={"sales": sales, "stock": Fact(sql="select * from raw.stock", time="day")},
        metrics={
            "revenue": Simple("sales", "sum(amount)"),
            "units": Simple("sales", "sum(units)"),
            "west_revenue": Simple("sales", "sum(amount)", where="region = 'west'"),
            "price": Ratio("revenue", "units"),
            "rest": Derived(("revenue", "west_revenue"), lambda a, b: (a or 0) - (b or 0)),
            "on_hand": Level("stock", "sum(on_hand)"),
        },
    )
    yield conn, vertical
    conn.close()


Q1 = {"start": date(2025, 1, 1), "end": date(2025, 2, 28)}


def test_a_duplicate_load_is_counted_once(tiny):
    conn, v = tiny
    assert compute(conn, v, "revenue", Query(**Q1)) == {(): 180.0}


def test_the_window_is_inclusive_and_bounds_the_rows(tiny):
    conn, v = tiny
    q = Query(start=date(2025, 1, 20), end=date(2025, 2, 3))
    assert compute(conn, v, "revenue", q) == {(): 80.0}


def test_grouping_by_time_and_a_dimension(tiny):
    conn, v = tiny
    q = Query(group_by=("metric_time", "sale__region"), grain="month", **Q1)
    assert compute(conn, v, "revenue", q) == {
        (date(2025, 1, 1), "west"): 100.0,
        (date(2025, 1, 1), "east"): 50.0,
        (date(2025, 2, 1), "west"): 30.0,
    }


def test_a_filter_applies_to_both_sides_of_a_ratio(tiny):
    conn, v = tiny
    q = Query(where=(Filter("sale__region", "eq", ("west",)),), **Q1)
    assert compute(conn, v, "price", q) == {(): 130.0 / 4}


def test_a_derived_metric_combines_per_group(tiny):
    conn, v = tiny
    q = Query(group_by=("sale__region",), **Q1)
    assert compute(conn, v, "rest", q) == {("west",): 0.0, ("east",): 50.0}


def test_a_level_is_the_last_day_and_never_a_sum(tiny):
    conn, v = tiny
    assert compute(conn, v, "on_hand", Query(**Q1)) == {(): 4.0}
    by_month = Query(group_by=("metric_time",), grain="month", **Q1)
    assert compute(conn, v, "on_hand", by_month) == {
        (date(2025, 1, 1),): 8.0,
        (date(2025, 2, 1),): 4.0,
    }
    # A window that ends inside a month reads the window's last day.
    clipped = Query(start=date(2025, 1, 1), end=date(2025, 2, 27))
    assert compute(conn, v, "on_hand", clipped) == {(): 9.0}


def test_what_the_oracle_lacks_is_not_covered(tiny):
    conn, v = tiny
    with pytest.raises(NotCovered, match="no reference for metric profit"):
        compute(conn, v, "profit", Query())
    with pytest.raises(NotCovered, match="dimension sale__channel on sales"):
        compute(conn, v, "revenue", Query(group_by=("sale__channel",)))
    with pytest.raises(NotCovered, match="dimension sale__region on stock"):
        compute(conn, v, "on_hand", Query(where=(Filter("sale__region", "eq", ("west",)),)))


@pytest.mark.parametrize(
    ("day", "grain", "start", "end"),
    [
        (date(2025, 2, 12), "day", date(2025, 2, 12), date(2025, 2, 12)),
        (date(2025, 2, 12), "week", date(2025, 2, 10), date(2025, 2, 16)),
        (date(2024, 2, 12), "month", date(2024, 2, 1), date(2024, 2, 29)),
        (date(2025, 11, 30), "quarter", date(2025, 10, 1), date(2025, 12, 31)),
        (date(2025, 12, 31), "year", date(2025, 1, 1), date(2025, 12, 31)),
    ],
)
def test_periods(day, grain, start, end):
    assert (period_start(day, grain), period_end(day, grain)) == (start, end)


# --------------------------------------------------------------------------- #
# Independence: the references never read what dbt built
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("module", VERTICALS, ids=lambda m: m.VERTICAL.name)
def test_references_read_raw_schemas_only(module):
    text = Path(module.__file__).read_text().lower()
    for built in ("main_marts", "main_staging", "main.", "fct_", "dim_", "stg_"):
        assert built not in text, f"{module.__name__} mentions {built}"
    for fact in module.VERTICAL.facts.values():
        assert " from " in fact.sql.lower().replace("\n", " ")


def test_the_reference_modules_do_not_import_the_semantic_layer():
    root = Path(oracle_pkg.__file__).parent
    for name in ("base", "report", *(m.VERTICAL.name for m in VERTICALS)):
        tree = ast.parse((root / f"{name}.py").read_text())
        imported = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        } | {a.name for node in ast.walk(tree) if isinstance(node, ast.Import) for a in node.names}
        ours = {m for m in imported if m.startswith("understory")}
        assert ours <= {"understory.oracle.base"}, f"{name} imports {ours}"


# --------------------------------------------------------------------------- #
# The four tenants
# --------------------------------------------------------------------------- #


def _sets(cfg):
    for name in ("trap", "realistic", "multiturn"):
        path = cfg.golden_set_path(name)
        if path.exists():
            yield name, path, split_open(load_golden(path))[0]


@pytest.mark.fake_db
@pytest.mark.metricflow
def test_every_item_is_covered_and_the_disagreements_are_the_known_ones(tenant):
    service = Service(tenant)
    try:
        for name, _, items in _sets(tenant):
            report = check_items(service, items)
            assert report.vertical is not None
            uncovered = [c.id for c in report.items if c.verdict == "not_covered"]
            assert not uncovered, f"{tenant.name}/{name}: {uncovered}"
            disagree = {c.id for c in report.items if c.verdict == "disagree"}
            assert disagree == KNOWN_DISAGREEMENTS.get((tenant.name, name), set()), name
            # Where the two agree, they agree to float precision, not to the tolerance.
            assert all(c.exact for c in report.items if c.verdict == "agree"), name
    finally:
        service.close()


@pytest.mark.fake_db
@pytest.mark.metricflow
@pytest.mark.parametrize("case", PLANTED_FAULT_SPLITS, ids=lambda c: f"{c[0]}-{c[1]}")
def test_the_planted_faults_still_split_the_two_layers(case):
    """If this fails, upstream changed how the fault is read: update the note."""
    name, metric, start, end = case
    service = Service(load_tenant(tenants_dir() / name))
    conn = connect(service)
    try:
        query = Query(start=start, end=end)
        spec = MetricSpec(metrics=[metric], time={"start": start, "end": end}, question=metric)
        result = service.warehouse.run(
            service.semantic.compile(spec).sql, timeout_s=120, row_cap=500
        )
        governed = _governed(result, [metric], query)[metric]
        reference = compute(conn, vertical_of(conn), metric, query)
        assert _rel_diff(governed[()], reference[()]) > TOLERANCE
    finally:
        conn.close()
        service.close()


@pytest.mark.fake_db
@pytest.mark.metricflow
def test_verified_is_exactly_where_the_oracle_agrees(tenant):
    service = Service(tenant)
    try:
        for name, _, items in _sets(tenant):
            report = check_items(service, items)
            verifiable = {c.id for c in report.items if c.verifiable}
            marked = {i.id for i in items if i.verified}
            assert marked == verifiable, f"{tenant.name}/{name}"
            assert all(i.verified_by == "oracle" for i in items if i.verified)
            # A verified item is one the deterministic run passes, too.
            scores = {s.id: s.passed for s in run_deterministic(service, items).items}
            assert all(scores[i] for i in marked), f"{tenant.name}/{name}"
    finally:
        service.close()


@pytest.mark.fake_db
def test_net_new_mrr_is_the_change_in_mrr(tenants):
    """The context document's identity, checked on the oracle alone: movements
    over a window add up to the change in the level."""
    cfg = tenants["white_cube"]
    conn = duckdb.connect(cfg.warehouse.path, read_only=True)
    try:
        v = b2c_saas.VERTICAL
        start, end = date(2025, 2, 1), date(2025, 9, 30)
        before = compute(conn, v, "mrr", Query(start=date(2025, 1, 31), end=date(2025, 1, 31)))
        after = compute(conn, v, "mrr", Query(start=end, end=end))
        moved = compute(conn, v, "net_new_mrr", Query(start=start, end=end))
        assert after[()] - before[()] == pytest.approx(moved[()], abs=1e-6)
    finally:
        conn.close()


@pytest.mark.fake_db
@pytest.mark.metricflow
def test_a_wrong_reference_is_a_disagreement(tenants, monkeypatch):
    """The check can fail: nudge one reference and its items stop agreeing."""
    cfg = tenants["bristlecone"]
    wrong = dict(cpg_wholesale.VERTICAL.metrics)
    wrong["shipped_cases"] = Simple("shipments", "sum(cases) * 1.02")
    monkeypatch.setattr(
        "understory.oracle.check.VERTICALS",
        {
            "cpg_wholesale": Vertical(
                name="cpg_wholesale",
                signature=cpg_wholesale.VERTICAL.signature,
                facts=cpg_wholesale.VERTICAL.facts,
                metrics=wrong,
            )
        },
    )
    service = Service(cfg)
    try:
        items = split_open(load_golden(cfg.golden_set_path("realistic")))[0]
        report = check_items(service, items)
    finally:
        service.close()
    by_id = {c.id: c for c in report.items}
    hit = by_id["shipped_cases_tinctures_2025_08_09"]
    assert hit.verdict == "disagree" and not hit.verifiable
    assert hit.mismatches and hit.mismatches[0].metric == "shipped_cases"
    assert by_id["net_revenue_2025_09"].verdict == "agree"


@pytest.mark.fake_db
@pytest.mark.metricflow
def test_duplicate_loads_would_show(tenants):
    """Bristlecone's raw shipments hold re-delivered lines. Counted twice they
    disagree with the semantic layer, so the dedupe in the reference is doing work."""
    cfg = tenants["bristlecone"]
    conn = duckdb.connect(cfg.warehouse.path, read_only=True)
    try:
        once = compute(conn, cpg_wholesale.VERTICAL, "shipped_cases", Query())[()]
        raw = conn.execute("select sum(cases) from erp.shipments").fetchone()[0]
    finally:
        conn.close()
    assert raw > once


# --------------------------------------------------------------------------- #
# Marking, and the report
# --------------------------------------------------------------------------- #

_ITEM = """version: 1

questions:
  - id: a
    question: "A?"
    kind: quiet
    spec:
      metrics: [orders]
    expected:
      status: resolved
      numbers: [1.0]

  - id: b
    question: "B?"
    verified: true
    spec:
      metrics: [orders]
    expected:
      status: resolved
      numbers: [2.0]
"""


def test_set_verified_records_the_oracle_and_clears_it(tmp_path):
    path = tmp_path / "g.yml"
    path.write_text(_ITEM)
    assert set_verified(path, ["a"], by="oracle") == ["a"]
    a, b = load_golden(path)
    assert (a.verified, a.verified_by) == (True, "oracle")
    assert (b.verified, b.verified_by) == (True, None), "a person's check is left alone"
    assert "    kind: quiet\n    verified: true\n    verified_by: oracle\n    spec:" in (
        path.read_text()
    )
    set_verified(path, ["a"], value=False)
    assert path.read_text() == _ITEM


@pytest.mark.fake_db
@pytest.mark.metricflow
def test_the_command_marks_and_strict_catches_a_lost_agreement(tenants, tmp_path):
    tenant = tmp_path / "meridian"
    shutil.copytree(tenants_dir() / "meridian", tenant, ignore=shutil.ignore_patterns(".evals"))
    golden = tenant / "golden" / "realistic.yml"
    before = load_golden(golden)
    args = ["oracle", "--tenant", str(tenant), "--set", "realistic"]

    # Already marked: a second pass changes nothing.
    again = CliRunner().invoke(app, [*args, "--mark", "--strict"])
    assert again.exit_code == 0, again.output
    assert "marked 0 verified, cleared 0" in again.output
    assert "19/19 agree" in again.output
    assert load_golden(golden) == before

    # An item verified by the oracle that the oracle does not agree with: the
    # week the stage events were dropped (see PLANTED_FAULT_SPLITS).
    golden.write_text(
        golden.read_text()
        + """
  - id: closed_deals_sync_gap_week
    question: "How many deals closed in the week of 6 October 2025?"
    spec:
      metrics: [closed_deals]
      time: {start: 2025-10-06, end: 2025-10-12}
    expected:
      status: resolved
      metrics: [closed_deals]
      numbers: [1.0]
"""
    )
    set_verified(golden, ["closed_deals_sync_gap_week"], by="oracle")
    strict = CliRunner().invoke(app, [*args, "--strict"])
    assert strict.exit_code == 1, strict.output
    assert "no longer agreeing: realistic/closed_deals_sync_gap_week" in strict.output
    cleared = CliRunner().invoke(app, [*args, "--mark"])
    assert cleared.exit_code == 0 and "cleared 1" in cleared.output
    after = load_golden(golden)
    assert after[:-1] == before
    assert not after[-1].verified


@pytest.mark.fake_db
@pytest.mark.metricflow
def test_the_eval_report_states_the_two_accuracies_apart(tenants, tmp_path):
    args = ["eval", "--tenant", "meridian", "--set", "realistic", "--deterministic", "--no-write"]
    with_oracle = CliRunner().invoke(app, args)
    assert with_oracle.exit_code == 0, with_oracle.output
    assert "regression (the semantic layer against its own snapshot): answer 100%" in (
        with_oracle.output
    )
    assert (
        "semantic-layer accuracy (governed metric against the raw-table oracle): 19/19 agree"
        in with_oracle.output
    )
    without = CliRunner().invoke(app, [*args, "--no-oracle"])
    assert without.exit_code == 0 and "semantic-layer accuracy" not in without.output
