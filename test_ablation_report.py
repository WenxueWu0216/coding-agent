"""ablation_report.py on small hand-made runs, so every number can be checked by hand."""
import json

import ablation_report as ar
import report

# pass/fail per (task, config) for repeats r0, r1
GRID = {
    "A": {"full": [1, 1], "no_verify": [1, 0], "no_memory": [1, 1], "none": [0, 0]},
    "B": {"full": [0, 0], "no_verify": [0, 0], "no_memory": [1, 0], "none": [0, 0]},
}


def row(task, cfg, rep, passed, **kw):
    gate, mem = ar.FLAGS[cfg]
    return {"task": task, "suite": "core", "category": "bugfix" if task == "A" else "feature", "config": cfg,
            "repeat": rep, "passed": bool(passed), "verify": gate, "memory": mem,
            "failure_type": "pass" if passed else "wrong_fix", "failure_root_cause": "none" if passed else "other",
            "cost_usd": 0.002 if mem else 0.001, "input_tokens": 900, "output_tokens": 100, "tool_calls": 4,
            "wall_ms": 1000 * (rep + 1), "verify_runs": 1 if gate else 0, "verify_failures": 0,
            "served_models": {"claude-haiku-5-5": 3}, **kw}


ROWS = [row(t, c, i, p) for t, by_cfg in GRID.items() for c, ps in by_cfg.items() for i, p in enumerate(ps)]
MANIFEST = {"run_id": "r", "model": "claude-haiku-5-5", "git": {"commit": "abc", "dirty": False},
            "prompt_version": "p", "tools_version": "t", "taskset_version": "s", "n_tasks": 2,
            "config": {"suite": "all", "repeat": 2, "max_steps": 20, "order_seed": 0, "sandbox": {"sandbox": "docker"}}}


def est(name, metric="pass"):
    return ar.effect(ROWS, ar.CONTRASTS[name], metric)["estimate"]


def test_main_effects_match_hand_computation():
    # per-task means. A: full 1, no_verify .5, no_memory 1, none 0.  B: full 0, no_verify 0, no_memory .5, none 0
    # gate:   A .5*((1-.5)+(1-0)) = .75,  B .5*((0-0)+(.5-0)) = .25  -> .5
    # memory: A .5*((1-1)+(.5-0)) = .25,  B .5*((0-.5)+(0-0)) = -.25 -> 0
    # interaction: A (1-.5)-(1-0) = -.5,  B (0-0)-(.5-0) = -.5       -> -.5
    assert est("Completion gate (main effect)") == 0.5
    assert est("Memory (main effect)") == 0.0
    assert est("Interaction (gate x memory)") == -0.5
    assert est("Both together (full - none)") == 0.5
    assert abs(est("Memory (main effect)", "cost") - 0.001) < 1e-12
    assert abs(est("Completion gate (main effect)", "cost")) < 1e-12


def test_every_task_weighs_the_same_whatever_its_repeats():
    extra = [row("A", "full", 2, 1), row("A", "full", 3, 1)]   # A gets more repeats of one config
    assert ar.effect(ROWS + extra, ar.CONTRASTS["Both together (full - none)"], "pass")["estimate"] == 0.5


def test_tasks_missing_a_config_are_left_out():
    rows = ROWS + [row("C", "full", 0, 1)]   # C never ran 'none'
    e = ar.effect(rows, ar.CONTRASTS["Both together (full - none)"], "pass")
    assert e["tasks"] == 2 and e["estimate"] == 0.5


def test_bootstrap_interval():
    assert ar.bootstrap_ci([0.3, 0.3, 0.3]) == (0.3, 0.3)
    assert ar.bootstrap_ci([1.0]) is None
    lo, hi = ar.bootstrap_ci([0, 0, 1, 1, 0, 1], seed=1)
    assert 0 <= lo < 0.5 < hi <= 1
    assert ar.bootstrap_ci([0, 1, 1], seed=3) == ar.bootstrap_ci([0, 1, 1], seed=3)


def test_render_has_every_section_and_correct_cells():
    md = ar.render(MANIFEST, ROWS, n_boot=200)
    for heading in ("## Per configuration", "### Pass rate by suite", "### Pass rate by category",
                    "## Feature effects", "## What the features did", "### By failure type",
                    "### By root cause (from traces)"):
        assert heading in md
    assert "| `full` | on | on | 4 | 50% (2/4) | 1,000 | $0.00200 | 4.0 | 2.0s | 2.0s |" in md
    assert "| `none` | off | off | 4 | 0% (0/4) |" in md
    assert "| Completion gate (main effect) | 2 | +50.0 pts |" in md
    assert "| wrong_fix | 2 | 3 | 1 | 4 |" in md
    assert "**Warnings**" not in md


def test_render_warns_about_mixed_models_and_missing_runs():
    rows = ROWS[:-1] + [row("B", "none", 1, 0, served_models={"other-model": 1})]
    md = ar.render(MANIFEST, rows[1:], n_boot=50)
    assert "more than one model served" in md and "has 3 of 4 task runs" in md


def test_main_writes_ablation_md(tmp_path, monkeypatch, capsys):
    d = tmp_path / "r"
    d.mkdir()
    (d / "manifest.json").write_text(json.dumps(MANIFEST))
    (d / "results.jsonl").write_text("".join(json.dumps(r) + "\n" for r in ROWS))
    monkeypatch.setattr(report, "RUNS_DIR", tmp_path)
    monkeypatch.setattr("sys.argv", ["ablation_report.py", "r", "--boot", "100"])
    ar.main()
    assert (d / "ablation.md").read_text().startswith("# Ablation report: r")
    assert "saved to" in capsys.readouterr().out


def test_report_reads_real_harness_rows(tmp_path):
    import eval as ev
    from sandbox import LocalRunner
    from test_ablation import Recorder
    tasks = ev.load_tasks(["01_last_n"])
    rows = ev.run_jobs(ev.schedule(tasks, list(ev.CONFIGS), 1, 0), tmp_path, "rid", "claude-haiku-5-5", 5,
                       LocalRunner(), client_factory=lambda t, cfg: Recorder([], cfg))
    md = ar.render({**MANIFEST, "n_tasks": 1, "config": {**MANIFEST["config"], "repeat": 1}}, rows, n_boot=50)
    assert "| `full` | on | on | 1 | 0% (0/1) |" in md and "| no_change | 1 | 1 | 1 | 1 |" in md
    assert "| premature_finish | 1 | 1 | 1 | 1 |" in md   # root cause comes from the traces
    assert "`m-served` x" in md and "**Warnings**" not in md
