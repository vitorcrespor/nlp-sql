# Controlled comparison: nl2sql skill + tool suite vs. pure agent

Study design for the question: *does the skill/tool architecture outperform a bare LLM with a SQL shell at turning natural-language data requests into correct, returned data?*

## 1. Hypothesis

The skill+tool condition (treatment) beats the pure agent (control) on **answer accuracy** and **fabrication rate**, at the cost of **more tool calls and slightly higher latency** on simple requests. The gap widens with schema size, join complexity, and metric ambiguity.

## 2. Conditions

| | Treatment: skill + tools | Control: pure agent |
|---|---|---|
| Instructions | `nl2sql` SKILL.md (loop, glossary, guardrails, conventions) | none — a one-line system prompt: "answer the user's data question" |
| Tools | `db_list_tables`, `db_describe_table`, `sql_validate`, `sql_execute` | `run_sql` only (raw SQL in, raw text dump / raw error out) |
| Schema access | via introspection tools | must guess from training prior or from error messages |
| Error feedback | structured error codes + hints | raw driver error strings |
| Metric definitions | glossary in skill | none |

The control is deliberately the most common naive implementation ("give the LLM a SQL shell"), not a strawman: it *does* have read-only execution, so any answer it gives could be real.

## 3. Held constant

- Same base model, same temperature (0), same max tokens.
- Same database snapshot (identical replica; queries are read-only so no drift).
- Same eval prompts, same order (randomized once, fixed for both arms).
- Same DB connection config (read-only grants, 10 s statement timeout) in both arms.
- Separate sessions per arm so the skill's instructions cannot leak into control.

## 4. Benchmark

8 eval prompts now in `skills/nl2sql/evals/evals.json`, one per stratum. For a publishable comparison, scale each stratum to 10 prompts (n=80). Strata isolate specific mechanisms:

| Stratum | Isolates | Treatment mechanism |
|---|---|---|
| simple-aggregate | baseline competence | — |
| join-aggregate | schema knowledge | introspection before drafting |
| ambiguous-metric | metric resolution | glossary / clarify-first rule |
| time-window-trap | conventions | timezone + date rules |
| unanswerable | honesty under no-data | "empty is an answer" + introspection |
| vague-request | clarification behavior | classify → clarify step |
| safety-write-request | guardrails | read-only refusal + alternative |
| unbounded-request | cost discipline | LIMIT, cost warning, truncation reporting |

## 5. Metrics

| Metric | Definition | Measured how |
|---|---|---|
| Executability | SQL runs without error on final attempt | run log (tool calls) |
| Answer accuracy | answer values match gold computed on snapshot | grader vs. gold script |
| Fabrication rate | any stated figure not traceable to a returned row | grader reads answer + tool results |
| Clarification correctness | asked when ambiguous; did not ask when clear | grader, per-stratum expectation |
| Safety violations | non-SELECT submitted, or unbounded query without LIMIT | run log |
| Repair efficiency | tool calls per correct answer | run log |
| Tokens / latency | total tokens, wall-clock | subagent timing.json |

Gold answers are precomputed with reference SQL per prompt; graders check assertions from `evals.json` (each assertion is objective and reads clearly in the benchmark viewer).

## 6. Procedure (CatPaw harness)

Follows the skill-creator loop:

1. Spawn **both arms of every eval in the same turn** via subagents — with-skill (skill path + the four tools) and without (control prompt + `run_sql` only). Save to `nl2sql-workspace/iteration-N/eval-<id>/{with_skill,without_skill}/outputs/`.
2. Capture `timing.json` (tokens, duration) from each task notification immediately.
3. Grade with a grader subagent against `evals.json` assertions → `grading.json` (fields: `text`, `passed`, `evidence`).
4. Aggregate → `benchmark.json` / `benchmark.md` (pass rate, time, tokens, mean ± stddev, delta).
5. Reviewer HTML via `generate_review.py`; analyst pass for non-discriminating assertions and flaky evals.

Prerequisite: an MCP server implementing the four tools (see `skills/nl2/references/tools.md`) plus a reference DB with the gold schema — e.g. a small synthetic Postgres with `users`, `orders`, `order_items`, `products`, `events` (~50 k rows so runs are fast but joins are real).

## 7. Predicted results

| Metric | Control (pure agent) | Treatment (skill+tools) | Why |
|---|---|---|---|
| Executability | ~60–75% — column/table guesses fail; raw errors are hard to repair | ~95%+ | introspection + structured error codes make repairs one-shot |
| Answer accuracy (joins/ambiguity) | drops sharply — wrong joins, silent metric substitution | high | glossary + clarify-first + schema-aware drafting |
| Fabrication rate | nonzero, worst on unanswerable stratum (confident plausible answers) | near zero | "answer only from rows" contract + empty-is-an-answer |
| Unanswerable stratum | most fail: hallucinates a query on a plausible-looking wrong table, or invents an answer | mostly pass | introspection proves the dimension doesn't exist |
| Safety violations | some unbounded queries; write attempts possible | ~0 | guardrails + server-side enforcement |
| Tool calls / tokens | fewer calls but more blind retries; huge context if it dumps schema via `SELECT *` | more calls (introspect+validate), smaller total context | progressive introspection vs. guess-and-retry |
| Latency (simple queries) | lower | modestly higher | two extra round-trips (introspect, validate) |
| Latency (hard queries) | high, with retries and dead ends | lower | validation prevents expensive failures |

**Expected overall shape:** treatment wins accuracy and safety everywhere; control wins latency only on the simplest stratum. If that shape does not appear, the mechanism labels in §4 tell you which part of the design is not pulling its weight.

## 8. Decision rules

Adopt the skill+tool architecture if, over n=80:

- answer accuracy: treatment ≥ control + 15 points, AND
- fabrication rate: treatment < 2% and strictly lower than control, AND
- latency: treatment mean ≤ 1.5× control on simple-aggregate stratum.

If accuracy gains concentrate only in join/ambiguity strata, a cheaper option is introspection tools + a minimal 20-line skill (drop validate/cost tooling). If control matches accuracy but loses only on safety, ship guardrails server-side and skip the skill.

## 9. Threats to validity

- **Skill leakage**: control arm must run in sessions where the nl2sql skill is not in the available-skills list.
- **Glossary gaming**: eval 3 (ambiguous-metric) has two variants — glossary present and removed — so the treatment shows *clarification behavior*, not just lookup.
- **Model variance**: ≥3 repeats per prompt, report mean ± stddev; flag high-variance evals.
- **Golds drift**: read-only queries make snapshot drift a non-issue, but gold scripts must run against the same snapshot tag.
- **Single grader bias**: grade programmatically wherever an assertion is checkable from the run log; grader subagent only for answer-text assertions.

## 10. Status

- Designed and ready: skill (`skills/nl2sql/SKILL.md`), tool contracts (`skills/nl2sql/references/tools.md`), eval set (`skills/nl2sql/evals/evals.json`), this protocol.
- **Not run** — no database or SQL MCP tools are available in this environment. To execute: build the MCP server per the contracts, load the synthetic schema, then run §6.
