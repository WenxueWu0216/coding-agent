"""Markdown report for an ablation run (python eval.py --ablation).

  python ablation_report.py RUN_ID            print the report and save it as evals/runs/RUN_ID/ablation.md
  python ablation_report.py latest --boot 5000

Feature effects come from the 2x2 design (completion gate on/off x memory on/off):

  gate main effect    = 1/2 [(full - no_verify) + (no_memory - none)]
  memory main effect  = 1/2 [(full - no_memory) + (no_verify - none)]
  interaction         = (full - no_verify) - (no_memory - none)

Each effect is computed per task (mean over its repeats, so every task weighs the same), then
averaged over tasks. The 95% interval is a bootstrap over tasks: repeats of one task are not
independent samples, so tasks are what gets resampled.
"""
import argparse
import random
import statistics
from collections import Counter, defaultdict

from report import load, pass_rate, pct, resolve

ORDER = ["full", "no_verify", "no_memory", "none"]
FLAGS = {"full": (True, True), "no_verify": (False, True), "no_memory": (True, False), "none": (False, False)}
INFRA = {"api_error", "harness_crash"}   # failures of the harness or the API, not of the agent

# name -> (weights per config, what it measures). Positive = the feature helps / costs more.
CONTRASTS = {
    "Completion gate (main effect)": {"full": .5, "no_verify": -.5, "no_memory": .5, "none": -.5},
    "Memory (main effect)": {"full": .5, "no_memory": -.5, "no_verify": .5, "none": -.5},
    "Gate, with memory on (full - no_verify)": {"full": 1, "no_verify": -1},
    "Gate, with memory off (no_memory - none)": {"no_memory": 1, "none": -1},
    "Memory, with gate on (full - no_memory)": {"full": 1, "no_memory": -1},
    "Memory, with gate off (no_verify - none)": {"no_verify": 1, "none": -1},
    "Both together (full - none)": {"full": 1, "none": -1},
    "Interaction (gate x memory)": {"full": 1, "no_verify": -1, "no_memory": -1, "none": 1},
}

METRICS = {
    "pass": lambda r: float(r["passed"]),
    "cost": lambda r: r["cost_usd"],
    "tokens": lambda r: r["input_tokens"] + r["output_tokens"],
}


def configs_in(rows):
    present = {r["config"] for r in rows}
    return [c for c in ORDER if c in present] + sorted(present - set(ORDER))


def task_means(rows, metric):
    """{task: {config: mean of metric over that task's repeats}}"""
    vals = defaultdict(lambda: defaultdict(list))
    for r in rows:
        vals[r["task"]][r["config"]].append(METRICS[metric](r))
    return {t: {c: statistics.mean(v) for c, v in by_cfg.items()} for t, by_cfg in vals.items()}


def contrast_values(means, weights):
    """One value per task that ran every config the contrast needs; tasks missing one are left out."""
    return [sum(w * m[c] for c, w in weights.items()) for m in means.values() if all(c in m for c in weights)]


def bootstrap_ci(values, n_boot=2000, seed=0):
    """95% percentile interval of the mean, resampling values (tasks) with replacement."""
    if len(values) < 2:
        return None
    rng = random.Random(seed)
    means = sorted(statistics.mean(rng.choices(values, k=len(values))) for _ in range(n_boot))
    return means[int(0.025 * n_boot)], means[int(0.975 * n_boot) - 1]


def effect(rows, weights, metric, n_boot=2000, seed=0):
    """Estimate, 95% CI and number of tasks for one contrast; None if no task ran every config it needs."""
    vals = contrast_values(task_means(rows, metric), weights)
    if not vals:
        return None
    return {"estimate": statistics.mean(vals), "ci": bootstrap_ci(vals, n_boot, seed), "tasks": len(vals)}


def baseline_mean(rows, weights, metric):
    """Mean of the metric over the configs a contrast subtracts: the 'feature off' side."""
    neg = {c for c, w in weights.items() if w < 0}
    vals = [METRICS[metric](r) for r in rows if r["config"] in neg]
    return statistics.mean(vals) if vals else 0


# ---------- formatting ----------
def fmt_pts(x):
    return f"{x * 100:+.1f} pts"


def fmt_usd(x):
    return f"{'+' if x >= 0 else '-'}${abs(x):.5f}"


def fmt_ci(ci, f):
    return f"[{f(ci[0])}, {f(ci[1])}]" if ci else "n/a"


def excludes_zero(ci):
    if not ci:
        return "n/a"
    return "yes" if ci[0] > 0 or ci[1] < 0 else "no"


def table(header, rows):
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    out += ["| " + " | ".join(str(x) for x in r) + " |" for r in rows]
    return "\n".join(out)


def rate_cell(rs):
    return f"{pass_rate(rs):.0%} ({sum(r['passed'] for r in rs)}/{len(rs)})" if rs else "-"


def per_run(rs, f):
    return sum(f(r) for r in rs) / len(rs) if rs else 0


# ---------- sections ----------
def header_section(m, rows, configs):
    served = Counter()
    for r in rows:
        served.update({k: v for k, v in (r.get("served_models") or {}).items()})
    cfg = m["config"]
    lines = [
        f"# Ablation report: {m['run_id']}",
        "",
        f"- model requested: `{m['model']}`; served (model calls): "
        + (", ".join(f"`{k}` x{v}" for k, v in served.most_common()) or "not recorded"),
        f"- git `{m['git']['commit']}`{' (dirty)' if m['git']['dirty'] else ''}, prompt `{m['prompt_version']}`, "
        f"tools `{m['tools_version']}`, task set `{m['taskset_version']}`",
        f"- suite `{cfg.get('suite')}`, {m['n_tasks']} tasks x {cfg.get('repeat')} repeats x {len(configs)} configs, "
        f"max_steps {cfg.get('max_steps')}, order seed {cfg.get('order_seed')}, "
        f"sandbox `{(cfg.get('sandbox') or {}).get('sandbox', '?')}`",
        f"- total cost ${sum(r['cost_usd'] for r in rows):.4f}",
    ]
    warnings = []
    if len(served) > 1:
        warnings.append(f"more than one model served this run ({', '.join(served)}): configs may not be comparable")
    expected = m["n_tasks"] * (cfg.get("repeat") or 1)
    for c in configs:
        n = sum(r["config"] == c for r in rows)
        if n != expected:
            warnings.append(f"`{c}` has {n} of {expected} task runs (stopped early? continue with "
                            f"`python eval.py ... --resume {m['run_id']}`)")
    infra = Counter(r["config"] for r in rows if r["failure_type"] in INFRA)
    if infra:
        warnings.append("infrastructure failures (api_error / harness_crash) count as failures: "
                        + ", ".join(f"{c} {n}" for c, n in infra.items()))
    if warnings:
        lines += ["", "**Warnings**", ""] + [f"- {w}" for w in warnings]
    return "\n".join(lines)


def overview_section(rows, configs):
    out = []
    for c in configs:
        rs = [r for r in rows if r["config"] == c]
        gate, mem = FLAGS.get(c, ("?", "?"))
        wall = [r["wall_ms"] for r in rs]
        out.append([f"`{c}`", "on" if gate is True else "off" if gate is False else gate,
                    "on" if mem is True else "off" if mem is False else mem, len(rs), rate_cell(rs),
                    f"{per_run(rs, METRICS['tokens']):,.0f}", f"${per_run(rs, METRICS['cost']):.5f}",
                    f"{per_run(rs, lambda r: r['tool_calls']):.1f}",
                    f"{pct(wall, .5) / 1000:.1f}s", f"{pct(wall, .95) / 1000:.1f}s"])
    return "## Per configuration\n\n" + table(
        ["config", "gate", "memory", "runs", "pass rate", "tokens / run", "cost / run", "tool calls / run",
         "latency p50", "latency p95"], out)


def breakdown_section(rows, configs, key):
    groups = sorted({r[key] for r in rows})
    out = [[g] + [rate_cell([r for r in rows if r[key] == g and r["config"] == c]) for c in configs]
           for g in groups]
    return f"### Pass rate by {key}\n\n" + table([key] + [f"`{c}`" for c in configs], out)


def effects_section(rows, configs, n_boot, seed):
    out = []
    for name, w in CONTRASTS.items():
        if not set(w) <= set(configs):
            continue
        p = effect(rows, w, "pass", n_boot, seed)
        c = effect(rows, w, "cost", n_boot, seed)
        if not p:
            continue
        base = baseline_mean(rows, w, "cost")
        rel = f" ({c['estimate'] / base * 100:+.0f}%)" if base and "Interaction" not in name else ""
        out.append([name, p["tasks"], fmt_pts(p["estimate"]), fmt_ci(p["ci"], fmt_pts), excludes_zero(p["ci"]),
                    fmt_usd(c["estimate"]) + rel, fmt_ci(c["ci"], fmt_usd)])
    if not out:
        return "## Feature effects\n\nNot enough configurations in this run to compare."
    return ("## Feature effects\n\n"
            "Positive pass-rate delta = the feature helps; positive cost delta = the feature costs more per run. "
            "Interval: 95% bootstrap over tasks. \"CI excludes 0\" = no means the difference cannot be told "
            "apart from run-to-run noise at this sample size.\n\n"
            + table(["effect", "tasks", "Δ pass rate", "95% CI", "CI excludes 0", "Δ cost / run", "95% CI"], out))


def mechanism_section(rows, configs):
    out = []
    for c in configs:
        rs = [r for r in rows if r["config"] == c]
        rescued = sum(1 for r in rs if r.get("verify_failures") and r["passed"])
        out.append([f"`{c}`", sum(r.get("verify_runs", 0) for r in rs), sum(r.get("verify_failures", 0) for r in rs),
                    rescued, sum(r["failure_type"] == "rolled_back" for r in rs),
                    f"{per_run(rs, lambda r: r.get('memory_tokens', 0)):,.0f}"])
    return ("## What the features did\n\n"
            "Gate checks run / failed: completion-gate runs over all task runs. Rescued: task runs that failed a "
            "gate check, got the feedback, and then passed the hidden tests. Memory tokens: tokens spent on "
            "memory summary and proposal calls (included in the totals above).\n\n"
            + table(["config", "gate checks run", "gate checks failed", "rescued by gate", "rolled back",
                     "memory tokens / run"], out))


def failures_section(rows, configs, key, title):
    kinds = Counter(r.get(key) or "n/a" for r in rows if not r["passed"])
    if not kinds:
        return f"### {title}\n\nNo failures."
    out = [[k] + [sum(1 for r in rows if not r["passed"] and (r.get(key) or "n/a") == k and r["config"] == c)
                  for c in configs] for k, _ in kinds.most_common()]
    return f"### {title}\n\n" + table([key] + [f"`{c}`" for c in configs], out)


def render(manifest, rows, n_boot=2000, seed=0):
    configs = configs_in(rows)
    return "\n\n".join([
        header_section(manifest, rows, configs),
        overview_section(rows, configs),
        breakdown_section(rows, configs, "suite"),
        breakdown_section(rows, configs, "category"),
        effects_section(rows, configs, n_boot, seed),
        mechanism_section(rows, configs),
        "## Failures (task runs that did not pass)",
        failures_section(rows, configs, "failure_type", "By failure type"),
        failures_section(rows, configs, "failure_root_cause", "By root cause (from traces)"),
    ]) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run", help="run id of an ablation run, or 'latest'")
    ap.add_argument("--boot", type=int, default=2000, help="bootstrap resamples for the intervals")
    ap.add_argument("--seed", type=int, default=0, help="bootstrap seed, so the report is reproducible")
    args = ap.parse_args()
    run_dir = resolve(args.run)
    manifest, rows = load(run_dir)
    for r in rows:   # runs from before ablation mode: derive the config from the flags
        r.setdefault("config", next(c for c, f in FLAGS.items() if f == (r["verify"], r["memory"])))
    md = render(manifest, rows, args.boot, args.seed)
    (run_dir / "ablation.md").write_text(md)
    print(md)
    print(f"saved to {run_dir / 'ablation.md'}")


if __name__ == "__main__":
    main()
