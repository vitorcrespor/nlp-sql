# Top 10 products by revenue this quarter

## (a) Plain-language answer

For Q2 2023 (April 1 – June 30, UTC, the current quarter as of 2023-06-15), the top 10 products by revenue are:

| Rank | Product ID | Product Name | Revenue (USD) |
|------|-----------|--------------|---------------|
| 1 | 61 | product 061 | $14,507.70 |
| 2 | 57 | product 057 | $13,716.80 |
| 3 | 5 | product 005 | $12,994.54 |
| 4 | 68 | product 068 | $12,587.94 |
| 5 | 12 | product 012 | $12,323.19 |
| 6 | 42 | product 042 | $11,795.70 |
| 7 | 33 | product 033 | $10,794.59 |
| 8 | 53 | product 053 | $10,559.38 |
| 9 | 45 | product 045 | $10,323.04 |
| 10 | 80 | product 080 | $9,627.20 |

Revenue figures are raw cents from the database (e.g. product 061 = 1450770 cents = $14,507.70). The top product, "product 061", earned 1,450,770 cents in the quarter.

## (b) Final SQL that ran

```sql
SELECT p.id AS product_id, p.name AS product_name, SUM(oi.quantity * oi.unit_price_cents) AS revenue_cents
FROM public.order_items oi
JOIN public.orders o ON o.id = oi.order_id
JOIN public.products p ON p.id = oi.product_id
WHERE o.created_at >= DATE '2023-04-01' AND o.created_at < DATE '2023-07-01'
  AND o.status NOT IN ('cancelled','test')
GROUP BY p.id, p.name
ORDER BY revenue_cents DESC
LIMIT 10
```

## (c) Row count and truncation

10 rows returned, `truncated: false` — all qualifying rows within the LIMIT were returned; nothing was cut off.

## (d) Interpretations and clarifying question

Interpretations made (all from the deployment glossary):
- "This quarter" = Q2 2023 UTC: `created_at >= DATE '2023-04-01' AND created_at < DATE '2023-07-01'`.
- "Revenue" = product revenue per glossary: `SUM(oi.quantity * oi.unit_price_cents)` over `order_items` belonging to orders with `status NOT IN ('cancelled','test')` (i.e. excluding cancelled and test orders).
- Products were identified by `public.products.id` / `name`; revenue in cents as stored, converted to dollars for presentation.
- Ties in revenue were broken arbitrarily by the sort (none occurred in the top 10).

Clarifying question I would have asked (not needed since the glossary covered both terms): "By 'this quarter' do you mean Q2 2023 (Apr 1 – Jun 30, UTC), and should revenue exclude cancelled/test orders?"
