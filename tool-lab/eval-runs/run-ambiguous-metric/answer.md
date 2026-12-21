# How many active users did we have in November?

## Answer

**26** users registered in November 2023 had `status = 'active'` at the time of the data.

Note: this follows the deployment glossary's definition of "active user" (a row in `public.users` with `status = 'active'`) combined with its convention for month windows (applied to `created_at`, UTC). The database contains no users before 2023-01-01, so the only November with data is November 2023.

If instead you meant the total base of currently-active users as of the end of November (all users registered on or before 2023-11-30 with `status = 'active'`), that count is **317**. That figure is approximate, because `status` reflects the user's current state, not their state back in November.

## Final SQL (the statement that ran)

```sql
SELECT COUNT(*) AS active_users_november
FROM public.users
WHERE status = 'active'
  AND created_at >= DATE '2023-11-01'
  AND created_at < DATE '2023-12-01'
```

`statement_text` echoed by sql_execute: `SELECT COUNT(*) AS active_users_november FROM public.users WHERE status = 'active' AND created_at >= DATE '2023-11-01' AND created_at < DATE '2023-12-01'`

## Row count and truncation

1 row returned; `truncated: false`; `max_rows: 1000`. The single row's value is `26` (bigint).

## Interpretation and clarifying question

Interpretations made:

1. **Metric**: "active user" is defined in the deployment glossary as `status = 'active'` in `public.users` — used exactly, rather than an activity-based definition (e.g., users with clickstream events in November, which the `public.events` table could have supported). Timestamps are UTC throughout.
2. **Month**: "November" resolved to November 2023 (`created_at >= 2023-11-01 AND < 2023-12-01`), because the earliest registration in the data is 2023-01-01 07:05:00 — November 2022 would contain no users.
3. **Time semantics**: "in November" was applied to the user's registration time (`created_at`, the only timestamp on `public.users`), following the glossary's convention for month windows. The alternative "total active base as of end of November" reading (317) is reported above for transparency.

Clarifying question I would have asked: "By 'active users in November', do you mean users who signed up during November and are currently active, or the total count of currently-active users on our books as of end of November — or users who actually had activity (events) during November?"
