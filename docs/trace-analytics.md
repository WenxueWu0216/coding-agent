# Trace Analytics

Every agent session is recorded as a structured trace, loaded into ClickHouse, and exposed through SQL queries and a small HTTP API.

```mermaid
flowchart LR
    A[agent.py / eval.py / cli.py] -- one JSONL file per session --> F[(evals/runs/*/traces<br/>traces/cli)]
    F --> L[loader.py<br/>validate, dedup, batch insert<br/>--watch for continuous ingest]
    L --> E[(ClickHouse<br/>events)]
    E -- materialized view on run_end --> S[(sessions)]
    E --> Q[queries/*.sql]
    S --> Q
    E --> API[api.py<br/>FastAPI]
    S --> API
```

**Terms.** A *session* is one agent conversation: one task attempt in an eval, or one interactive `cli.py` session. A *run* is one `eval.py` invocation (the `run_id` in the existing run manifest), so a run contains many sessions.

## Trace schema

Every event carries the same envelope: `run_id`, `session_id`, `event_id`, `parent_event_id`, `ts` (UTC, ms), `seq` (position in the file, used to order events that share a millisecond), `type`, `model`, `input_tokens`, `output_tokens`, `latency_ms`, `tool_name`, `tool_args_hash`, `args_size_bytes`, `status`, `error`, `cost_usd` (from `pricing.py`).

| Event | Parent | Notes |
|---|---|---|
| `run_start` | — | task id, suite, category |
| `model_call` | `run_start` | tokens, latency, cost, stop reason |
| `tool_call` | the `model_call` that requested it | args hash and size, `target_hash` (hash of the file path) |
| `approval_decision` | `tool_call` | approved / denied / partial, and which approver (prompt, auto, diff review) |
| `tool_result` | `tool_call` | latency, status, typed error kind, output hash and size |
| `verify` / `rollback` | finishing `model_call` / `verify` | completion gate result |
| `api_error` | `run_start` | API exception type |
| `run_end` | `run_start` | session totals, `task_id`, `suite`, `passed`, `failure_type`, `failure_root_cause` |

**Redaction is the default.** Tool arguments and outputs, model text, and prompts are stored only as a SHA-256 prefix and a byte size, never as content. `--trace-content` (on `eval.py` and `cli.py`) keeps today's truncated content for local debugging; obvious secrets (`sk-ant-…`, AWS keys, GitHub tokens, `password=…`) are masked even then. `report.py --trace` works on both: it shows content when present and `[redacted: N bytes, sha …]` otherwise. Traces from before this change (`task_start` / `task_end`, no envelope) still print in `report.py`; the loader rejects them with a reason because they have no `run_id`.

## Failure root cause

`failure_type` (existing) says *what* happened. `failure_root_cause` (new, on `run_end`) is a guess at *why*, derived from the trace by these rules, applied in order to failed sessions. The first rule that matches wins. The code is in `tracing.failure_root_cause`.

| Root cause | Rule |
|---|---|
| `looping_edits` | the same file was edited more than 3 times, or the same tool was called with identical arguments (`tool_name` + `tool_args_hash`) more than 3 times |
| `premature_finish` | the model ended the session itself (not the step limit) with zero successful edits, or with the completion gate failing on its last check (including a rollback) |
| `bad_file_context` | some `tool_result` failed with `file_not_found` or `edit_mismatch` |
| `other` | none of the above, e.g. a wrong fix with clean tool use, step limit without repetition, tampering, API errors |

Passing sessions get `none`. Because the rules run in order, an agent that hits `file_not_found` and then gives up without editing anything is `premature_finish`, not `bad_file_context`.

## Storage

`schema.sql` creates three tables in the `agent_analytics` database:

- **`events`**: one row per event. `ReplacingMergeTree(ingested_at)`, `ORDER BY (session_id, ts, event_id)`, partitioned by month. Fields outside the envelope are kept as JSON in `attrs`. `task_id` and `suite` are copied from `run_start` onto every event of the session so they can be filtered without a join.
- **`sessions`**: one row per finished session, filled by a materialized view from `run_end` (which carries the totals): tokens, cost, duration, tool calls, edits, `passed`, `status`, `failure_type`, `failure_root_cause`. Sessions that never wrote `run_end` (crashed, or still running) are only in `events`.
- **`rejected_rows`**: rows the loader refused, with file, line and reason.

**Idempotency.** Before inserting, the loader looks up which `event_id`s of the batch's sessions are already stored and inserts only the new ones. Re-loading a file inserts nothing, and a file that grew since the last load (a run still in progress) inserts only its new lines. I chose this over delete-then-insert per run because the `sessions` materialized view fires on insert: deleting and re-inserting a run would need the view's rows deleted too, and `ALTER … DELETE` in ClickHouse is an asynchronous mutation. `ReplacingMergeTree` keyed on the event's fixed `(session_id, ts, event_id)` is the backstop if two loaders race: a duplicate collapses on merge.

**Validation.** Every row is checked for required non-empty strings (`run_id`, `session_id`, `event_id`, `type`), a known event type, a UTC ISO-8601 `ts`, integer and non-negative token/latency/size counters, a non-negative `cost_usd`, and the types of the optional fields. A bad row is reported as `file:line: reason`, stored in `rejected_rows`, and skipped; the rest of the batch still loads.

**Freshness.** The loader stamps `ingested_at`, so `ingested_at - ts` is how long an event took to become queryable (`queries/freshness.sql`).

**Async ingestion.** `python loader.py --watch` polls the trace directories and loads a file once it contains `run_end` (or hasn't changed for `--idle` seconds, for crashed runs). The agent never talks to ClickHouse, so ingestion problems can't slow down or break a run.

## Queries

| File | Question |
|---|---|
| `pass_rate_by_suite.sql`, `pass_rate_by_task.sql` | pass rate by suite and model; by task, worst first |
| `cost_per_run.sql` | tokens, cost, cost per session, p50 duration per run |
| `slowest_tools.sql` | tool latency p50 / p95 / max and error count by tool |
| `root_causes.sql` | most common `failure_root_cause`, with the `failure_type`s behind it |
| `looping_runs.sql` | sessions that repeated an identical tool call more than 3 times |
| `compare_runs.sql` | per-task pass rate and cost for two runs (`--param a=… --param b=…`) |
| `freshness.sql` | p50 / p95 / max ingestion lag per run |

Example output, from the 64 **synthetic** seed traces described under Performance (scripted fake model, not a real run):

```
$ python queries.py root_causes slowest_tools
== root_causes (2 rows)
failure_root_cause  sessions  pct   failure_types  example_tasks
------------------  --------  ----  -------------  -------------------------------------------------------------------
premature_finish    21        65.6  no_change      13_email,22_infer_from_tests,07_merge_counts,01_last_n,12_top_words
looping_edits       11        34.4  step_limit     17_slugify,32_due_dates_feature,14_lru,08_parse_date,11_chunk

== slowest_tools (3 rows)
tool_name  calls  errors  p50_ms  p95_ms  max_ms
---------  -----  ------  ------  ------  ------
edit_file  48     10      256.0   311.0   327
run_bash   88     0       2.0     3.0     4
read_file  10     10      0.0     0.0     0
```

(`edit_file` is slow because the completion gate takes a baseline test run before the first write.)

## API

```
GET /sessions?limit=50&cursor=…&status=passed|failed|completed&since=…&until=…&task_id=…&model=…&run_id=…
GET /sessions/{session_id}               summary + events ordered by (ts, seq); 404 if unknown
GET /runs/compare?a=RUN_A&b=RUN_B        both runs' totals, per-task pass rates, regressions, fixes; 404 if a run is unknown
GET /export?session_id=…|run_id=…&format=csv|json   streamed in blocks of 10,000 rows
```

`/sessions` uses keyset pagination on `(started_at, session_id)` with an opaque cursor, so pages stay stable while new sessions arrive and deep pages cost the same as the first.

## Performance

Measured on **synthetic data only**, in a separate database (`agent_analytics_bench`), with every `run_id` prefixed `synthetic-`, so it can't mix with real results. There were no real traces to replay (see Real run below), so the seed was 64 traces produced by the real harness with a scripted fake model (the reference solution, plus one of three failure patterns for each of the 32 tasks), replayed 7,154 times with fresh random ids, spread over 200 runs, 3 models and 60 days: **5,000,646 events, 457,856 sessions**.

`bench.py measure` calls each endpoint 7 times through the API and reads `query_duration_ms`, `read_rows` and `read_bytes` from `system.query_log` (tagged with `log_comment`). ClickHouse 24.8 in Docker, 4 vCPUs, 15 GB RAM.

| Endpoint | Before: server ms | rows read | After: server ms | rows read |
|---|---|---|---|---|
| `GET /export?run_id=…&format=json` (25k events) | **318.4** | 5,248,192 | **53.3** | 114,688 |
| `GET /sessions?since&until` (one day) | 41.3 | 457,856 | 43.3 | 457,856 |
| `GET /sessions?task_id&status&model` | 39.9 | 457,856 | 43.1 | 457,856 |
| `GET /sessions` (first page) | 37.9 | 457,856 | 39.0 | 457,856 |
| `GET /runs/compare` | 34.0 | 915,712 | 35.3 | 915,712 |
| `GET /sessions/{id}` | 21.7 | 24,576 | 19.4 | 32,768 |
| `GET /export?session_id=…&format=csv` | 10.3 | 32,768 | 12.3 | 49,152 |

Server ms is the sum of the request's ClickHouse queries (the export makes two: an existence check and the stream), averaged over 7 requests. The single-session rows use a different random session in each measurement, so their small differences are noise, as are the ±3 ms on the endpoints the optimization doesn't touch.

**The slowest query** was exporting one run: `run_id` isn't in the sorting key, so it read all 5.2M rows (1.34 GB) to return 25k. A bloom-filter skip index on `run_id` was tried first and read 5.02M rows: real session ids are random, so every granule of 8,192 rows holds events from most runs and almost nothing can be skipped. **The optimization that worked** is a projection, a second copy of `events` sorted by `(run_id, session_id, ts, seq)`, now part of `schema.sql`. One more detail mattered: with the projection in place ClickHouse still scanned the base table, because the export's `ORDER BY session_id, ts, seq` let it read the base table in sorting-key order, and that plan won. The run export now sets `optimize_read_in_order = 0`, and `system.query_log.projections` confirms the projection is used. Result: **318 ms → 53 ms** server time, 1,336 MB → 19 MB read. End to end the request went from 786 ms to 526 ms; the rest is Python serializing 25k events (17.7 MB of JSON).

The cost is storage: the projection is 351 MiB compressed (`system.projection_parts`) next to 396 MiB for the table (`system.parts`), and every insert writes both. The `/sessions` queries read the whole `sessions` table (458k rows) each time; at ~40 ms that isn't worth optimizing yet.

To reproduce:

```bash
python bench.py seed --scripted-seed      # or replay real traces: skip this and drop --scripted-seed below
python bench.py load --scripted-seed      # builds agent_analytics_bench without the projection
python bench.py measure --label before
python bench.py optimize
python bench.py measure --label after
```

## Real run

**Not done yet.** Step 5 of this feature is to run the core and hard suites (32 tasks) with `claude-haiku-5-5`, load the traces and run every query. The environment this was built in had no `ANTHROPIC_API_KEY`, so there are no real-run numbers here, and none have been estimated. To produce them:

```bash
export ANTHROPIC_API_KEY=...
python eval.py --model claude-haiku-5-5 --suite all
python loader.py
python queries.py
```

## Running it

```bash
pip install -r requirements.txt
docker compose up -d                       # ClickHouse on localhost:8123
python eval.py --model claude-haiku-5-5    # writes traces to evals/runs/<run_id>/traces/
python loader.py                           # creates the schema and loads every trace; safe to re-run
python loader.py --watch                   # or: keep loading new traces as runs finish
python queries.py                          # every query in queries/
python queries.py compare_runs --param a=RUN_A --param b=RUN_B
uvicorn api:app --port 8000                # then e.g. curl 'localhost:8000/sessions?status=failed'
```

`CLICKHOUSE_URL` (default `http://localhost:8123`) and `CLICKHOUSE_DB` (default `agent_analytics`) configure the loader, queries and API.

## Tests

`test_tracing.py` (trace fields, parent links, cost, redaction, `--trace-content`, secret masking, `report.py` on new and legacy traces, every root-cause rule) and the validation tests in `test_loader.py` need nothing but Python. The idempotency, bad-row, freshness and API tests (`test_loader.py`, `test_api.py`) run against a **real ClickHouse**, not a fake: each test creates and drops its own throwaway database on `CLICKHOUSE_URL`. If no server is reachable they are skipped, so start one with `docker compose up -d` first. With ClickHouse 24.8 running, the full suite (150 tests, including the memory tests) passes.
