"""The ground-truth oracle: golden numbers recomputed from raw tables.

Expected numbers in a golden set start as snapshots of Understory's own output.
The oracle answers the same specs from the raw tables fake_companies wrote,
with one small reference query per metric, one file per vertical, and never
through dbt or MetricFlow. Where the two agree the snapshot is more than a
regression guard; where they differ, one of the dbt model, the reference or
the metric's definition is wrong.
"""
