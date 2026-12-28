# Coding Agent CLI

A command-line coding agent written from scratch in Python on the Anthropic API. It reads code, edits files and runs tests inside a sandboxed project folder.

No agent framework is used. The tool-use loop, safety checks, evaluation harness and tracing are all hand-written, so every design decision is visible and testable.

## Features

| Area | What you get | Details |
|---|---|---|
| **Agent** | Three tools (`read_file`, `edit_file`, `run_bash`), per-hunk diff review, `/undo` via git checkpoints, a completion gate that lints and runs tests before the agent may finish | [docs/agent.md](docs/agent.md) |
| **Security** | Path sandbox, command allowlist, every command in a locked-down Docker container, human approval by default | [docs/security.md](docs/security.md) |
| **Evaluation** | 32 coding tasks scored by hidden unit tests, task validation, tamper detection, regression reports | [docs/evaluation.md](docs/evaluation.md) |
| **Trace analytics** | Structured JSONL traces, loaded into ClickHouse, with SQL queries and an HTTP API | [docs/trace-analytics.md](docs/trace-analytics.md) |
| **Memory** | Remembers facts and preferences across sessions (SQLite), summarizes long chats, forgets stale notes; also an MCP server | [docs/memory.md](docs/memory.md) |
| **Browser** | Browser tools for the agent, record and replay of workflows, model-based repair when a page changes | [docs/browser.md](docs/browser.md) |

## How it works

```mermaid
flowchart LR
    U[User task] --> L[Agent loop]
    L -- messages + tool schemas --> M[Claude API]
    M -- tool_use --> L
    L --> G{Approval gate}
    G --> T[Tools<br/>read_file / edit_file / run_bash]
    T --> S[Safety layer<br/>path sandbox + command allowlist]
    S --> D[Docker sandbox<br/>no network, read-only, no host env]
    T -- tool_result --> L
    L -. every step .-> TR[(JSONL trace)]
```

1. The agent sends the conversation and the tool definitions to the model.
2. When the model asks for a tool, the agent runs it locally and returns the result (marked as an error on failure, so the model can recover).
3. The loop ends when the model stops calling tools, or at a hard step limit.

## Results

**Coding tasks**, 3 repeats per task:

| Suite | Model | Pass rate | Tool calls / task | Cost / task |
|---|---|---|---|---|
| Core (20 tasks) | Claude Haiku 5.5 | **100%** (60/60) | 4.2 | $0.0008 |
| Hard (12 tasks) | Claude Haiku 5.5 | 92% (33/36) | 6.9 | $0.0014 |
| Hard (12 tasks) | Claude Sonnet 5.5 | 100% (36/36) | 6.3 | $0.0219 |

Haiku matched Sonnet on 11 of 12 hard tasks at about 1/16 of the cost, so it is the default model. Its misses all came from one task whose hidden test required behavior the task never stated; the task was fixed, not the agent. These runs predate the completion gate.

**Browser replay** of recorded workflows (6 tasks, 2 of which change the page before replay; 3 repeats):

| Mode | Pass rate |
|---|---|
| Recorded selector only | 67% (fails both changed pages) |
| + role / label / text fallback | 83% (recovers one) |
| + model repair (Haiku or Sonnet) | **100%** (recovers both) |

Not yet measured with a real model: trace analytics on real runs, and memory on vs. off. See the linked docs for why and how to produce them.

## Quick start

Requirements: Python 3, Docker, and an Anthropic API key.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export ANTHROPIC_API_KEY="sk-ant-..."
docker build -t coding-agent-sandbox sandbox/   # once: the image commands run in
```

**Use the agent**

```bash
python cli.py                  # interactive session
python cli.py --no-verify      # skip the lint/test gate
python cli.py --sandbox none   # run commands without Docker
```

In a session: `/undo`, `/redo`, `/diff` (last turn's changes), `/cost`, `/memory`, `/forget ID`.

**Run the evaluation**

```bash
python eval.py --validate                             # check the tasks, no API calls
python eval.py --repeat 3 --model claude-haiku-5-5    # run all tasks
python eval.py --suite hard --model claude-sonnet-5-5 # one suite
python report.py latest                               # summary of the newest run
python report.py OLD_RUN NEW_RUN --threshold 0.9      # regression report
python report.py OLD_RUN NEW_RUN --fail-on-regression # exit 1 if any task got worse
```

**Run the tests** (no API key needed; a scripted fake replaces the model):

```bash
pytest -q
```

Docker tests are skipped without Docker, and ClickHouse tests are skipped unless `docker compose up -d` is running.

GitHub Actions runs the full suite on every push, with both available, and compares the two eval runs saved in [`evals/ci_runs/`](evals/ci_runs/README.md) when they are present.

## Safety at a glance

The model is assumed to be manipulable by prompt injection, so every defense is enforced in code, not in the prompt.

- **Files:** every path must resolve inside the project; `../`, absolute paths and symlink escapes are blocked.
- **Commands:** only allowlisted programs, run without a shell, so `;`, `&&` and `|` can't chain commands.
- **Sandbox:** commands run in Docker with no network, no host environment variables (so no API key), a read-only root, no capabilities, and memory, CPU and process limits.
- **Approval:** every edit and command needs your confirmation, and the default is no.
- **Browser:** URL allowlist, internal addresses blocked, password entry and destructive clicks need approval.

Full threat model, container flags and known gaps: [docs/security.md](docs/security.md).

## Project structure

| Area | Files |
|---|---|
| Agent | `cli.py`, `agent.py`, `safety.py`, `sandbox.py`, `verify.py`, `review.py`, `checkpoints.py`, `pricing.py` |
| Evaluation | `eval.py`, `evals/`, `report.py`, `model_log.py`, `bench_sandbox.py`, `llm_client.py` |
| Trace analytics | `tracing.py`, `loader.py`, `schema.sql`, `queries/`, `queries.py`, `api.py`, `bench.py`, `docker-compose.yml` |
| Memory | `memory.py`, `memory_policy.py`, `memory_tools.py`, `mcp_server.py`, `examples/` |
| Browser | `browser.py`, `browser_dom.js`, `browser_safety.py`, `browser_tools.py`, `browser_mcp_server.py`, `workflow.py`, `browser_cli.py`, `browser_eval.py`, `webapps/`, `config/` |
| Tests and CI | `test_*.py`, one file per module; `.github/workflows/ci.yml` |

## Roadmap

Done: agent loop, safety layer, Docker sandbox, evaluation harness, completion gate, diff review, `/undo`, trace analytics, memory, browser automation, CI on every push (tests and eval regression gate).

Next:

- [ ] Real-run numbers for trace analytics and memory (need a run with an API key)
- [ ] Reliability: retries with backoff, circuit breaker
- [ ] Save real baseline and candidate runs for the CI regression gate (need a run with an API key)
- [ ] pipx packaging and a demo GIF
- [ ] Session explorer UI and MCP client support
- [ ] Browser: DNS pinning, multiple tabs, recording across page navigations
