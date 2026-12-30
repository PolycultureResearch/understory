"""Reference metrics for the retail DTC vertical (Alpenglow Supply Co.).

Written from the plain-words definitions in the tenant's context document and
the raw tables, without reading the dbt models. Every query reads the raw
schemas only: `shop_db`, `web`, `fulfillment`, `payments`, `ad_platform`.

Choices that are part of the reference:

- Every raw row is counted once: the latest load of each id is kept.
- An order's revenue is its merchandise subtotal and its promo discount, from
  the order row. Shipping is in no revenue metric.
- A line item's category and unit cost come from its product, looked up in
  `shop_db.products`. The copy of the category on the line is not read.
- A return is dated by the day it was requested. Its category is its
  product's, and its country, device and channel are its order's.
- An order is a customer's first when no earlier order of that customer
  exists. The `is_first_order` flag on the order row is not read. A new
  customer is counted on the day of that first order.
- A session converts when an order names it.
- Fulfillment time is delivery time minus order time, in days with fractions,
  for delivered shipments, dated by the order.
- A payment failure is a failed charge, dated by the attempt.
"""

from __future__ import annotations

from understory.oracle.base import Derived, Fact, Ratio, Simple, Vertical


def _latest(table: str, key: str) -> str:
    return (
        f"select * from {table} "
        f"qualify row_number() over (partition by {key} order by _loaded_at desc) = 1"
    )


_ORDERS = f"""
    select o.order_id, o.customer_id, o.session_id, o.channel, o.country, o.device,
           o.gross_amount, o.discount_amount, o.placed_at,
           row_number() over (partition by o.customer_id order by o.placed_at, o.order_id)
               as order_number,
           c.first_channel, c.first_device, c.country as customer_country
    from ({_latest("shop_db.orders", "order_id")}) as o
    left join ({_latest("shop_db.customers", "customer_id")}) as c using (customer_id)
"""

_PRODUCTS = _latest("shop_db.products", "sku_id")

ORDER_ITEMS = f"""
    select i.order_item_id, i.quantity, i.line_amount, i.placed_at,
           p.category as product_category,
           i.line_amount - i.quantity * p.unit_cost as margin,
           o.country, o.device, o.channel
    from ({_latest("shop_db.order_items", "order_item_id")}) as i
    left join ({_PRODUCTS}) as p using (sku_id)
    left join ({_ORDERS}) as o using (order_id)
"""

RETURNS = f"""
    select r.return_id, r.quantity, r.refund_amount, r.requested_at,
           p.category as product_category,
           o.country, o.device, o.channel
    from ({_latest("shop_db.returns", "return_id")}) as r
    left join ({_PRODUCTS}) as p using (sku_id)
    left join ({_ORDERS}) as o using (order_id)
"""

SESSIONS = f"""
    select s.session_id, s.channel, s.country, s.device, s.started_at,
           s.session_id in (
               select session_id from ({_latest("shop_db.orders", "order_id")}) as o
               where session_id is not null
           ) as converted
    from ({_latest("web.sessions", "session_id")}) as s
"""

SHIPMENTS = f"""
    select s.shipment_id, o.placed_at, o.country, o.device, o.channel,
           epoch(s.delivered_at - o.placed_at) / 86400.0 as fulfillment_days
    from ({_latest("fulfillment.shipments", "shipment_id")}) as s
    join ({_ORDERS}) as o using (order_id)
    where s.delivered_at is not null
"""

_ORDER_DIMS = {"country": "country", "device": "device", "channel": "channel"}


def _order_dims(*entities: str) -> dict[str, str]:
    return {f"{e}__{name}": expr for e in entities for name, expr in _ORDER_DIMS.items()}


_CATEGORY = {"order_item__category": "product_category", "return__category": "product_category"}


def _minus(*values: float | None) -> float | None:
    """The first value less the rest. Null when the first is; a missing rest counts as zero."""
    first, *rest = values
    if first is None:
        return None
    return first - sum(v or 0.0 for v in rest)


VERTICAL = Vertical(
    name="retail_dtc",
    signature="shop_db.order_items",
    facts={
        "orders": Fact(
            sql=_ORDERS,
            time="placed_at",
            dimensions={
                **_order_dims("order"),
                "customer__first_channel": "first_channel",
                "customer__first_device": "first_device",
                "customer__country": "customer_country",
            },
        ),
        "order_items": Fact(
            sql=ORDER_ITEMS, time="placed_at", dimensions={**_order_dims("order"), **_CATEGORY}
        ),
        "returns": Fact(
            sql=RETURNS, time="requested_at", dimensions={**_order_dims("order"), **_CATEGORY}
        ),
        "sessions": Fact(sql=SESSIONS, time="started_at", dimensions=_order_dims("session")),
        "shipments": Fact(sql=SHIPMENTS, time="placed_at", dimensions=_order_dims("order")),
        "payments": Fact(sql=_latest("payments.transactions", "payment_id"), time="created_at"),
        "ad_spend": Fact(
            sql=_latest("ad_platform.ad_spend", "spend_id"),
            time="date",
            dimensions={"spend__channel": "channel"},
        ),
    },
    metrics={
        "orders": Simple("orders", "count(*)"),
        "gross_revenue": Simple("orders", "sum(gross_amount)"),
        "discounts": Simple("orders", "sum(discount_amount)"),
        "refunds": Simple("returns", "sum(refund_amount)"),
        "net_revenue": Derived(("gross_revenue", "discounts", "refunds"), _minus),
        "aov": Ratio("gross_revenue", "orders"),
        "new_customers": Simple("orders", "count(*)", where="order_number = 1"),
        "returning_customer_orders": Simple("orders", "count(*)", where="order_number > 1"),
        "repeat_order_share": Ratio("returning_customer_orders", "orders"),
        "units": Simple("order_items", "sum(quantity)"),
        "line_revenue": Simple("order_items", "sum(line_amount)"),
        "gross_margin": Simple("order_items", "sum(margin)"),
        "margin_rate": Ratio("gross_margin", "line_revenue"),
        "returned_units": Simple("returns", "sum(quantity)"),
        "return_rate": Ratio("returned_units", "units"),
        "sessions": Simple("sessions", "count(*)"),
        "converting_sessions": Simple("sessions", "count(*)", where="converted"),
        "conversion_rate": Ratio("converting_sessions", "sessions"),
        "session_orders": Simple("orders", "count(*)", where="session_id is not null"),
        "avg_fulfillment_days": Simple("shipments", "avg(fulfillment_days)"),
        "payments_captured": Simple(
            "payments", "sum(amount)", where="kind = 'charge' and status = 'succeeded'"
        ),
        "payment_failures": Simple(
            "payments", "count(*)", where="kind = 'charge' and status = 'failed'"
        ),
        "marketing_spend": Simple("ad_spend", "sum(spend)"),
    },
)
