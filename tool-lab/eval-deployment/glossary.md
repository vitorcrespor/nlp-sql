# Deployment glossary — analytics-replica

Metric definitions for this database. The glossary is the source of truth; when a
term is missing, ask rather than guess.

| Term | Definition | SQL fragment |
|------|------------|--------------|
| today | 2023-06-15 (fixed for this deployment) — all relative dates resolve against it; all timestamps UTC | — |
| order | a row in `public.orders` with `status NOT IN ('cancelled','test')` | `status NOT IN ('cancelled','test')` |
| active user | a row in `public.users` with `status = 'active'` | `status = 'active'` |
| product revenue | sum of `quantity * unit_price_cents` over `order_items` belonging to orders (per the order definition above) | `SUM(oi.quantity * oi.unit_price_cents)` |
| last month | previous calendar month, UTC | `created_at >= DATE '2023-05-01' AND created_at < DATE '2023-06-01'` |
| this quarter | Q2 2023, UTC | `created_at >= DATE '2023-04-01' AND created_at < DATE '2023-07-01'` |
| signup | a row in `public.users`; `created_at` is the registration time (UTC) | — |
