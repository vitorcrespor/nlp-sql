# Answer

We got **129 orders** last month (May 2023).

## Final SQL

```sql
SELECT count(*) AS orders_last_month FROM public.orders WHERE status NOT IN ('cancelled','test') AND created_at >= DATE '2023-05-01' AND created_at < DATE '2023-06-01'
```

## Result metadata

- Row count: 1 (single aggregate value)
- Truncated: false

## Interpretation

- "Order" follows the deployment glossary definition: a row in `public.orders` with `status NOT IN ('cancelled','test')` (cancelled and test orders excluded).
- "Last month" follows the glossary definition: previous calendar month in UTC, i.e. `created_at >= DATE '2023-05-01' AND created_at < DATE '2023-06-01'` relative to today (2023-06-15).
- Validation returned a cost warning (full scan estimate on a 48M-row table), but the query filters on the indexed `created_at` column and returns a single aggregate, so it was executed as-is.
- No clarifying question needed: both ambiguous terms in the request were already defined in the glossary.
