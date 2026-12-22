# Evaluation and observability

## Evaluation harness
- **32 tasks in two suites.** *Core* (20): bug fixes, features, multi-file changes. *Hard* (12): cross-module renames (including aliased imports), specs that must be inferred from existing tests, bug reports that point at the wrong file, unstated edge cases (atomicity, input mutation, empty input), constraint following ("don't use the csv module", "don't edit the tests"), and a feature spanning model, store, and view layers.
- Each task has starting code, a natural-language prompt, **hidden unit tests**, and a reference solution.
- Each run copies the task into a temp directory, runs the agent with auto-approval, then runs the hidden tests. The tests live **outside the agent's workspace**, so it cannot read or overfit to them. They are copied in only after the agent finishes and the task's container is removed. They run in a fresh container with the same isolation, because they import code the agent wrote.
- **Task validation:** `--validate` checks that every hidden test fails on the original code and passes with the reference fix. This caught a stale-bytecode bug (same-size edits within the same second reused cached `.pyc` files) that would have scored correct fixes as failures.
- **Tamper detection:** tasks can mark files as protected, such as visible tests the agent is told not to edit. If the agent changes them, the run is scored `tampered` instead of passing, so it can't succeed by weakening the tests.
- **Repeats** (`--repeat N`) measure variance, since model outputs are non-deterministic.
- An **oracle test** replays every reference solution through the full harness and must score 100%, which verifies the harness itself.

## Observability
- **Run manifest:** each run records content hashes of the system prompt, tool schemas, and task set, plus the git commit, model, config, and SDK version. Any result traces back to the version that produced it.
- **JSONL traces:** one file per task run, with an event for every model call (latency, tokens, stop reason), tool call and tool result (argument and output hashes and sizes, latency, typed error; content only with `--trace-content`). See [Trace Analytics](trace-analytics.md).
- **Error taxonomy:** tools raise typed errors (`edit_mismatch`, `policy_block`, `file_not_found`, `bad_args`, `timeout`, …). Task failures are classified as `api_error`, `harness_crash`, `rolled_back`, `step_limit`, `tampered`, `no_change`, or `wrong_fix`, separating infrastructure problems from agent mistakes.
- **Latency and cost:** model time vs. tool time, p50/p95 per task, and token cost per task.
- **Regression report:** compares two runs task by task, flags changed prompt/tool/task versions, and exits non-zero below a pass-rate threshold so it can gate CI.

## Prompt and tool tuning with a bandit

`tune.py` uses the eval harness as a reward signal to choose between variants ("arms") of the system prompt, the tool descriptions and the step budget. It uses Thompson sampling (`bandit.py`).

**Status: implemented and tested with scripted runs only. It has not been run against the real API yet, so there are no results.** Haiku already scored 92% on the hard suite and the one task behind its misses was fixed, so the variants may not beat the baseline at all. If they don't, the baseline stays and that is the result to report.

**Arms**

| Arm | Change from the default |
|---|---|
| `baseline` | none: `agent.SYSTEM`, `agent.TOOLS`, 20 steps |
| `test_first` | system prompt adds: run the tests to confirm the cause of the failure before changing code |
| `edit_context` | `edit_file` description adds: include enough context in `old_str` to match once; re-read after a failed edit |
| `short_budget` | `max_steps` 12 instead of 20 |
| `test_first+edit_context` | both text changes |

Only the text the model sees changes. Tool names, schemas and dispatch stay the same, so every arm runs the same code. Each result row records the `prompt_version` and `tools_version` hashes of the arm that produced it.

**Procedure**

1. **Split.** The 12 hard-suite tasks are shuffled with a fixed seed: 8 are for training, 4 are held out. The search never sees the held-out tasks.
2. **Search.** On each pull, Thompson sampling picks an arm: it draws one sample from each arm's Beta(1 + passes, 1 + fails) posterior and plays the arm with the highest draw. That arm then runs on a random training task, and the reward is the hidden test result (pass 1, fail 0). Cost is logged but is not part of the reward. Runs that end in an API error or a harness crash are logged but not counted as rewards, because they say nothing about the arm. An authentication, permission or unknown-model error stops the search.
3. **Pick.** The candidate is the arm with the highest posterior mean, not the most recently played arm. If the candidate is the baseline, the run stops here and the default stays.
4. **Confirm.** The candidate and the baseline each run on every held-out task `--repeat` times (3 by default). Within each (repeat, task) pair, a seeded shuffle decides which arm runs first.
5. **Keep rule.** The candidate is adopted only if its held-out pass rate is **≥ the baseline's** and its mean cost is **≤ 1.05 × the baseline's** (`--cost-tolerance`). Otherwise the default stays. The report also gives P(candidate's pass rate > baseline's) under Beta posteriors. With 12 runs per arm, this shows how weak the evidence is.

**Output** (`evals/runs/tune-<time>_<model>/`)

| File | Contents |
|---|---|
| `manifest.json` | the usual run manifest, plus the arms with their hashes, the split, the seed and the keep rule |
| `pulls.jsonl` | one row per pull: arm, task, pass, cost, tokens, tool calls, cumulative reward, posterior mean |
| `heldout.jsonl` | one row per confirmation run |
| `summary.md`, `summary.json` | per arm: pulls, passes, posterior mean, 95% credible interval and P(best); the reward against an estimate for uniform allocation; the held-out table; the decision with its reason |

```bash
python tune.py --dry-run                                    # arms, hashes and split; no API calls
python tune.py --pulls 240 --max-cost-usd 0.5               # Haiku by default
```

**Limits.** With only 8 training tasks, a variant can win by fitting those tasks. The held-out check guards against this, but 4 tasks × 3 repeats can only show large differences. The "uniform allocation" number is an estimate built from the bandit's own posteriors. The bandit chooses among a fixed set of hand-written variants; it does not generate new prompts.
