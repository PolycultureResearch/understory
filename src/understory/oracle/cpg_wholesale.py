"""Reference metrics for the CPG wholesale vertical (Bristlecone Botanicals).

Written from the plain-words definitions in the tenant's context document and
the raw tables, without reading the dbt models. Every query reads the raw
schemas only: `erp`, `pos`, `ad_platform`.

Choices that are part of the reference:

- A shipment line is counted once. The raw table holds re-delivered copies of
  some lines (the generator's duplicate fault); the latest load of each
  `shipment_id` is kept.
- A shipment's category is its product's category and its channel type is its
  account's, looked up in `erp.products` and `erp.accounts`. The copies of
  those two columns on the shipment line are not read.
- Net revenue is gross amount less discount amount. The line's own
  `net_amount` is not read, so the identity is tested too.
- A scan row belongs to the week it is keyed to, on its week start day.
"""

from __future__ import annotations

from understory.oracle.base import Fact, Ratio, Simple, Vertical

SHIPMENTS = """
    select s.shipment_id, s.shipped_at, s.cases, s.gross_amount, s.discount_amount,
           p.category as product_category, a.channel_type as account_channel_type
    from (
        select * from erp.shipments
        qualify row_number() over (partition by shipment_id order by _loaded_at desc) = 1
    ) as s
    left join (
        select * from erp.products
        qualify row_number() over (partition by product_id order by _loaded_at desc) = 1
    ) as p using (product_id)
    left join (
        select * from erp.accounts
        qualify row_number() over (partition by account_id order by _loaded_at desc) = 1
    ) as a using (account_id)
"""

SCANS = """
    select s.scan_id, s.week_start, s.retailer_banner, s.channel_type, s.units, s.dollars,
           p.category as product_category
    from (
        select * from pos.scan_sales
        qualify row_number() over (partition by scan_id order by _loaded_at desc) = 1
    ) as s
    left join (
        select * from erp.products
        qualify row_number() over (partition by product_id order by _loaded_at desc) = 1
    ) as p using (product_id)
"""

AD_SPEND = """
    select * from ad_platform.ad_spend
    qualify row_number() over (partition by spend_id order by _loaded_at desc) = 1
"""

VERTICAL = Vertical(
    name="cpg_wholesale",
    signature="pos.scan_sales",
    facts={
        "shipments": Fact(
            sql=SHIPMENTS,
            time="shipped_at",
            dimensions={
                "shipment__category": "product_category",
                "shipment__channel_type": "account_channel_type",
            },
        ),
        "scans": Fact(
            sql=SCANS,
            time="week_start",
            dimensions={
                "scan__retailer_banner": "retailer_banner",
                "scan__category": "product_category",
                "scan__channel_type": "channel_type",
            },
        ),
        "ad_spend": Fact(sql=AD_SPEND, time="date", dimensions={"spend__channel": "channel"}),
    },
    metrics={
        "shipped_cases": Simple("shipments", "sum(cases)"),
        "wholesale_gross_revenue": Simple("shipments", "sum(gross_amount)"),
        "trade_spend": Simple("shipments", "sum(discount_amount)"),
        "wholesale_net_revenue": Simple("shipments", "sum(gross_amount - discount_amount)"),
        "avg_case_price": Ratio("wholesale_net_revenue", "shipped_cases"),
        "pos_units": Simple("scans", "sum(units)"),
        "pos_dollars": Simple("scans", "sum(dollars)"),
        "marketing_spend": Simple("ad_spend", "sum(spend)"),
    },
)
