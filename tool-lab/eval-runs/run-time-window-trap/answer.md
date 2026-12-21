# Daily signups — last 7 days

## (a) Plain-language answer

Over the last 7 days (June 9–15, 2023, UTC, today June 15 included), **15 users signed up**, broken down by day:

| Day | Signups |
|---|---|
| 2023-06-09 | 5 |
| 2023-06-10 | 2 |
| 2023-06-11 | 1 |
| 2023-06-12 | 1 |
| 2023-06-13 | 1 |
| 2023-06-14 | 3 |
| 2023-06-15 | 2 (partial day, through 22:48 UTC) |

Peak day was June 9 (5 signups); the quietest days were June 11–13 (1 each). June 15 is today and only covers signups recorded so far.

These counts were cross-verified against a raw listing of the 15 user rows in the window: the per-day distribution of the raw rows matches the aggregate exactly.

Note: a first attempt using `GROUP BY 1` returned a malformed result on this connection (all 15 rows collapsed into a single bogus "2023-06-12 = 15" row). Regrouping with the explicit expression `GROUP BY created_at::date` produced the correct 7-row breakdown, confirmed against the raw rows. Numbers below come from that verified query.

## (b) Final SQL that ran

```sql
SELECT created_at::date AS day, count(*) AS signups
FROM public.users
WHERE created_at >= DATE '2023-06-09' AND created_at < DATE '2023-06-16'
GROUP BY created_at::date
ORDER BY day
```

(`sql_validate` result: ok, cost level "ok", 1 table referenced: `public.users`.)

## (c) Row count and truncation

- **row_count: 7** (one row per day, June 9–15)
- **truncated: false** — all rows returned, nothing cut off.

## (d) Interpretations and clarifying question

1. **"Signup"** — per the deployment glossary: a row in `public.users`, with `created_at` (UTC) as the registration time. No status filter applied (the glossary's "active user" filter does not apply to signups).
2. **"Last 7 days"** — interpreted as the 7 calendar days ending today, inclusive: 2023-06-09 through 2023-06-15 (UTC), i.e. `created_at >= DATE '2023-06-09' AND created_at < DATE '2023-06-16'`. The alternative reading — the 7 complete days *before* today (June 8–14) — yields 17 signups (4, 5, 2, 1, 1, 1, 3 by day).
3. Relative dates were resolved against the deployment's fixed "today" of 2023-06-15 rather than the database clock.

**Clarifying question I would have asked:** "By 'last 7 days' do you mean today plus the previous 6 days (June 9–15), or the 7 complete days before today (June 8–14)?"
