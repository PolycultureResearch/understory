"""The `ungoverned_sql` gap key: what the SQL used that the semantic layer lacks."""

from __future__ import annotations

import pytest

from understory.catalog.manifest import catalog_from_manifest
from understory.guard.gap_key import sql_gap
from understory.types import Catalog

ORDERS = "main_marts.fct_orders"
ITEMS = "main_marts.fct_order_items"

CATALOG = Catalog(
    metrics={},
    dimensions={},
    columns={
        '"shop"."main_marts"."fct_orders"': ["order_id", "customer_id", "country", "gross_amount"],
        '"shop"."main_marts"."fct_order_items"': ["order_item_id", "order_id", "category"],
    },
)


def key(sql: str, *relations: str) -> tuple[str, list[str]]:
    return sql_gap(sql, dialect="duckdb", catalog=CATALOG, relations=list(relations or [ORDERS]))


def test_a_table_no_semantic_model_covers_is_the_key():
    got = key(
        "select code, count(*) from main_staging.stg_promotions group by 1",
        "main_staging.stg_promotions",
    )
    assert got == ("main_staging.stg_promotions", ["main_staging.stg_promotions"])


def test_an_ungoverned_column_is_the_key():
    got = key(f"select promo_code, count(*) from {ORDERS} group by 1")
    assert got == (f"{ORDERS}.promo_code", [f"{ORDERS}.promo_code"])


def test_two_questions_on_one_table_get_two_keys():
    promo, _ = key(f"select promo_code, count(*) from {ORDERS} group by 1")
    weekday, _ = key(f"select dayname(placed_at), count(*) from {ORDERS} group by 1")
    median, _ = key(f"select median(gross_amount) from {ORDERS}")
    assert len({promo, weekday, median}) == 3


def test_two_phrasings_of_one_need_share_a_key():
    a, _ = key(f"select promo_code, count(*) from {ORDERS} group by 1")
    b, _ = key(
        f"SELECT o.promo_code AS code, sum(o.gross_amount) AS total FROM {ORDERS} AS o "
        "WHERE o.country = 'US' GROUP BY 1 ORDER BY total DESC"
    )
    assert a == b


def test_governed_columns_only_keys_on_the_aggregate():
    got = key(f"select country, median(o.gross_amount) from {ORDERS} o group by 1")
    assert got == (f"{ORDERS}: median(gross_amount)", [])
    aliased = key(f"select country, median(gross_amount) from {ORDERS} group by 1")
    assert aliased == got


def test_no_aggregate_and_nothing_missing_falls_back_to_the_relations():
    assert key(f"select * from {ORDERS}") == (ORDERS, [])
    assert key(f"select country from {ORDERS}") == (ORDERS, [])


def test_a_cte_over_a_covered_table_names_the_real_column():
    got = key(
        f"with firsts as (select customer_id, min(placed_at) as first_at from {ORDERS} group by 1) "
        "select date_trunc('month', first_at) as m, count(*) as n from firsts group by 1 order by n"
    )
    assert got == (f"{ORDERS}.placed_at", [f"{ORDERS}.placed_at"])


def test_entity_keys_in_a_join_are_not_missing():
    got = key(
        f"select i.category, o.country, count(*) from {ORDERS} o "
        f"join {ITEMS} i on o.order_id = i.order_id group by 1, 2",
        ORDERS,
        ITEMS,
    )
    assert got == (f"{ORDERS},{ITEMS}: count(*)", [])


def test_a_join_names_the_table_the_column_is_on():
    got = key(
        f"select i.gift_wrap, count(*) from {ORDERS} o "
        f"join {ITEMS} i on o.order_id = i.order_id group by 1",
        ORDERS,
        ITEMS,
    )
    assert got[0] == f"{ITEMS}.gift_wrap"


def test_an_unqualified_column_in_a_join_is_listed_bare():
    got = key(
        f"select gift_wrap, country from {ORDERS} o join {ITEMS} i on o.order_id = i.order_id",
        ORDERS,
        ITEMS,
    )
    assert got == ("gift_wrap", ["gift_wrap"])


def test_a_covered_and_an_uncovered_table_together():
    got = key(
        f"select p.code, o.promo_id from {ORDERS} o "
        "join main_staging.stg_promotions p on o.promo_id = p.promo_id",
        ORDERS,
        "main_staging.stg_promotions",
    )
    assert got[1] == [f"{ORDERS}.promo_id", "main_staging.stg_promotions"]
    assert got[0] == f"{ORDERS}.promo_id,main_staging.stg_promotions"


@pytest.mark.parametrize(
    "spelling", ["fct_orders", "main_marts.fct_orders", "shop.main_marts.fct_orders"]
)
def test_the_relation_matches_however_much_of_it_is_written(spelling):
    got, _ = key(f"select promo_code from {spelling}", spelling)
    assert got == f"{spelling}.promo_code"


def test_sql_that_does_not_parse_keeps_the_relations():
    assert key("select from where", ORDERS) == (ORDERS, [])
    assert sql_gap("select 1", dialect="duckdb", catalog=CATALOG, relations=[]) == ("sql", [])


def test_the_catalog_lists_governed_columns_from_expressions():
    manifest = {
        "semantic_models": [
            {
                "name": "orders",
                "node_relation": {"relation_name": '"shop"."main_marts"."fct_orders"'},
                "entities": [
                    {"name": "order", "type": "primary", "expr": "order_id"},
                    {"name": "customer", "type": "foreign", "expr": "customer_id"},
                ],
                "dimensions": [
                    {"name": "country", "type": "categorical"},
                    {
                        "name": "is_big",
                        "type": "categorical",
                        "expr": "case when gross_amount > 100 then 'big' else 'small' end",
                    },
                ],
                "measures": [
                    {"name": "net", "agg": "sum", "expr": "gross_amount - discount_amount"},
                    {"name": "order_count", "agg": "sum", "expr": "1"},
                ],
            }
        ],
        "metrics": [],
    }
    catalog = catalog_from_manifest(manifest)
    assert catalog.columns == {
        '"shop"."main_marts"."fct_orders"': [
            "country",
            "customer_id",
            "discount_amount",
            "gross_amount",
            "order_id",
        ]
    }


def test_every_fixture_tenant_has_governed_columns(tenant):
    from understory.catalog.manifest import load_catalog

    catalog = load_catalog(tenant.manifest_path)
    assert catalog.columns
    for dim in catalog.dimensions.values():
        if dim.relation in catalog.columns and dim.column.isidentifier():
            assert dim.column.lower() in catalog.columns[dim.relation], dim.name
