"""Tests for tune.py with scripted runs (no API key needed)."""
import json
import random
import sys
from types import SimpleNamespace as NS

import pytest

import eval as ev
import tune
from agent import SYSTEM, TOOLS
from tracing import sha

TASKS = [{"id": f"t{i}"} for i in range(8)]


def fake_run(rates, costs=None, seed=0, failure=None):
    """run(task, arm) whose pass rate and cost depend only on the arm; failure(arm, n) can force a failure_type."""
    rng = random.Random(seed)
    calls = []

    def run(task, arm):
        calls.append((task["id"], arm))
        passed = rng.random() < rates[arm]
        row = {"passed": passed, "failure_type": "pass" if passed else "wrong_fix", "stop": "end_turn",
               "cost_usd": (costs or {}).get(arm, 0.001), "tool_calls": 5, "input_tokens": 1000,
               "output_tokens": 100}
        if failure:
            row.update(failure(arm, len(calls)) or {})
        return row
    run.calls = calls
    return run


def test_arms_differ_only_where_intended():
    versions = {a: tune.arm_versions(a) for a in tune.ARMS}
    assert versions["baseline"] == {"prompt_version": sha(SYSTEM), "tools_version": sha(TOOLS), "max_steps": 20}
    assert len({tuple(v.values()) for v in versions.values()}) == len(tune.ARMS)
    edit = next(t for t in tune.ARMS["edit_context"]["tools"] if t["name"] == "edit_file")
    assert edit["description"].endswith(tune.EDIT_CONTEXT)
    assert [t["name"] for t in tune.ARMS["edit_context"]["tools"]] == [t["name"] for t in TOOLS]
    assert TOOLS[1]["description"] != edit["description"]   # the shared default was not modified


def test_split_is_seeded_and_disjoint():
    train, held = tune.split_tasks(TASKS, 3, seed=0)
    again, held_again = tune.split_tasks(list(reversed(TASKS)), 3, seed=0)
    assert [t["id"] for t in train] == [t["id"] for t in again] and held == held_again
    assert len(train) == 5 and len(held) == 3
    assert not {t["id"] for t in train} & {t["id"] for t in held}
    with pytest.raises(ValueError):
        tune.split_tasks(TASKS, 0, 0)


def test_search_finds_the_better_arm_and_logs_every_pull(tmp_path):
    rates = {"baseline": 0.6, "good": 0.9, "bad": 0.3}
    run = fake_run(rates)
    with (tmp_path / "pulls.jsonl").open("w") as f:
        sampler, rows, stopped = tune.search(TASKS, rates, run, 300, seed=0, out=f, log=lambda *_: None)
    assert stopped == "pulls" and len(rows) == 300
    assert sampler.best() == "good" and sampler.pulls["good"] > sampler.pulls["bad"] * 3
    logged = [json.loads(line) for line in (tmp_path / "pulls.jsonl").read_text().splitlines()]
    assert logged == rows
    assert {"arm", "task", "passed", "cost_usd", "input_tokens", "tool_calls"} <= set(logged[0])
    assert logged[-1]["cum_reward"] == sum(r["passed"] for r in rows)
    assert {task for task, _ in run.calls} <= {t["id"] for t in TASKS}


def test_infra_failures_are_logged_but_not_rewards():
    run = fake_run({"baseline": 1.0, "x": 1.0},
                   failure=lambda arm, n: {"passed": False, "failure_type": "harness_crash"} if n % 2 else None)
    sampler, rows, _ = tune.search(TASKS, ["baseline", "x"], run, 20, seed=0, log=lambda *_: None)
    assert len(rows) == 20 and sum(not r["counted"] for r in rows) == 10
    assert sum(sampler.pulls.values()) == 10 and sum(sampler.passes.values()) == 10   # no fails were recorded


def test_fatal_api_error_stops_the_search():
    run = fake_run({"baseline": 1.0}, failure=lambda arm, n: {"passed": False, "failure_type": "api_error",
                                                              "stop": "api_error: AuthenticationError"})
    _, rows, stopped = tune.search(TASKS, ["baseline"], run, 50, seed=0, log=lambda *_: None)
    assert rows == [] and len(run.calls) == 1 and "AuthenticationError" in stopped


def test_cost_limit_stops_the_search():
    budget = tune.Budget(max_cost_usd=0.0105)
    _, rows, stopped = tune.search(TASKS, ["baseline"], fake_run({"baseline": 1.0}), 100, seed=0,
                                   budget=budget, log=lambda *_: None)
    assert len(rows) == 11 and "cost limit" in stopped


def test_confirm_runs_both_arms_on_every_heldout_task_in_varying_order():
    run = fake_run({"baseline": 1.0, "w": 1.0})
    rows, stopped = tune.confirm(TASKS[:4], "baseline", "w", run, repeat=3, seed=0, log=lambda *_: None)
    assert stopped == "done" and len(rows) == 24
    for i in range(3):
        for t in TASKS[:4]:
            assert sorted(r["arm"] for r in rows if r["repeat"] == i and r["task"] == t["id"]) == ["baseline", "w"]
    firsts = {run.calls[k][1] for k in range(0, 24, 2)}
    assert firsts == {"baseline", "w"}   # neither arm always goes first


def rows_for(arm, passes, fails, cost):
    return [{"arm": arm, "passed": p, "counted": True, "cost_usd": cost, "tool_calls": 4}
            for p in [True] * passes + [False] * fails]


def test_keep_rule():
    adopt = tune.decide(rows_for("b", 9, 3, 0.0010) + rows_for("w", 11, 1, 0.00104), "b", "w")
    assert adopt["adopt"] and adopt["p_winner_better"] > 0.5
    tie = tune.decide(rows_for("b", 12, 0, 0.0010) + rows_for("w", 12, 0, 0.0010), "b", "w")
    assert tie["adopt"]
    worse = tune.decide(rows_for("b", 11, 1, 0.0010) + rows_for("w", 10, 2, 0.0005), "b", "w")
    assert not worse["adopt"] and "pass rate" in worse["reason"]
    pricier = tune.decide(rows_for("b", 9, 3, 0.0010) + rows_for("w", 12, 0, 0.00106), "b", "w")
    assert not pricier["adopt"] and "cost" in pricier["reason"]
    empty = tune.decide(rows_for("b", 3, 0, 0.001), "b", "w")
    assert not empty["adopt"]


def test_infra_failures_do_not_count_on_heldout():
    rows = rows_for("b", 3, 0, 0.001) + rows_for("w", 3, 0, 0.001)
    rows.append({"arm": "w", "passed": False, "counted": False, "cost_usd": 0.0, "tool_calls": 0})
    assert tune.decide(rows, "b", "w")["adopt"]


class CapturingClient:
    """Fixes task 01_last_n, recording what the agent sent."""

    def __init__(self):
        self.sent, self.messages = [], self
        self.script = [
            ([NS(type="tool_use", id="t1", name="edit_file",
                 input={"path": "listops.py", "old_str": "return xs[-n - 1:]",
                        "new_str": "return xs[-n:] if n > 0 else []"})], "tool_use"),
            ([NS(type="text", text="Fixed.")], "end_turn")]

    def create(self, **kwargs):
        self.sent.append(kwargs)
        content, stop = self.script.pop(0)
        return NS(content=content, stop_reason=stop, usage=NS(input_tokens=1000, output_tokens=100))


def test_arm_overrides_reach_the_model():
    task = ev.load_tasks(["01_last_n"])[0]
    arm = tune.ARMS["test_first+edit_context"]
    client = CapturingClient()
    r = ev.run_task(task, "m", 12, client=client, system_prompt=arm["system_prompt"], tools=arm["tools"])
    assert r["passed"]
    assert client.sent[0]["system"] == arm["system_prompt"]
    assert client.sent[0]["tools"] == arm["tools"]
    assert (r["prompt_version"], r["tools_version"], r["max_steps"]) == \
        (sha(arm["system_prompt"]), sha(arm["tools"]), 12)

    default = CapturingClient()
    r = ev.run_task(task, "m", 20, client=default)
    assert default.sent[0]["system"] == SYSTEM and default.sent[0]["tools"] == TOOLS
    assert r["prompt_version"] == sha(SYSTEM)


def test_main_end_to_end(tmp_path, monkeypatch, capsys):
    rates = {"baseline": 0.5, "test_first": 0.95, "edit_context": 0.5, "short_budget": 0.3,
             "test_first+edit_context": 0.5}
    rng = random.Random(0)

    def run_task(task, model, max_steps, system_prompt=None, tools=None, **kw):
        arm = next(a for a, c in tune.ARMS.items() if c.get("system_prompt") == system_prompt
                   and c.get("tools") == tools and c.get("max_steps", 20) == max_steps)
        passed = rng.random() < rates[arm]
        return {"passed": passed, "failure_type": "pass" if passed else "wrong_fix", "stop": "end_turn",
                "cost_usd": 0.001, "tool_calls": 5, "input_tokens": 1000, "output_tokens": 100,
                "prompt_version": sha(system_prompt or SYSTEM), "tools_version": sha(tools or TOOLS),
                "max_steps": max_steps}

    monkeypatch.setattr(ev, "run_task", run_task)
    monkeypatch.setattr(tune, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(sys, "argv", ["tune.py", "--pulls", "150", "--sandbox", "none"])
    tune.main()
    run_dir = next(tmp_path.iterdir())
    summary = json.loads((run_dir / "summary.json").read_text())
    manifest = json.loads((run_dir / "manifest.json").read_text())
    assert summary["winner"] == "test_first" and summary["pulls"] == 150
    assert summary["heldout_runs"] == 2 * 4 * 3
    assert len((run_dir / "pulls.jsonl").read_text().splitlines()) == 150
    assert set(manifest["arms"]) == set(tune.ARMS) and len(manifest["split"]["heldout"]) == 4
    assert "Decision" in (run_dir / "summary.md").read_text()
