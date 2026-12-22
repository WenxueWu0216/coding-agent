"""Tune prompt and tool-description variants with a Thompson-sampling bandit over the eval harness.

    python tune.py --dry-run                    # show the arms, their versions and the task split; no API calls
    python tune.py --pulls 240 --max-cost-usd 0.5

Phase 1, search: the hard suite is split into train and held-out tasks. Each pull picks an arm with
Thompson sampling (bandit.py), runs it on a random train task and uses the hidden test as the reward
(pass = 1, fail = 0). Cost is recorded but is not part of the reward.

Phase 2, confirm: the arm with the highest posterior mean runs against the baseline on the held-out tasks,
which the search never saw, `--repeat` times each, interleaved. The winner is adopted only if its held-out
pass rate is at least the baseline's and its mean cost is at most the baseline's x (1 + --cost-tolerance).
Otherwise the default stays. If the search already ranks the baseline first, there is nothing to confirm.

Everything is written to evals/runs/tune-<time>/: manifest.json, pulls.jsonl (one row per pull),
heldout.jsonl, summary.json and summary.md.
"""
import argparse
import copy
import json
import random
import sys
from datetime import datetime
from pathlib import Path

from agent import SYSTEM, TOOLS
from bandit import ThompsonSampler

PROJECT_DIR = Path(__file__).resolve().parent
RUNS_DIR = PROJECT_DIR / "evals" / "runs"

TEST_FIRST = ("Before changing code, run the tests to see the failure and confirm its cause, "
              "then make the smallest change that fixes it.")
EDIT_CONTEXT = (" Include enough surrounding lines in old_str (for example the def line) that it matches "
                "exactly one place; if an edit fails, read the file again before retrying.")


def _tools_with_edit_context():
    tools = copy.deepcopy(TOOLS)
    for t in tools:
        if t["name"] == "edit_file":
            t["description"] += EDIT_CONTEXT
    return tools


# Each arm overrides some of: system_prompt, tools, max_steps. The baseline overrides nothing.
ARMS = {
    "baseline": {},
    "test_first": {"system_prompt": f"{SYSTEM} {TEST_FIRST}"},
    "edit_context": {"tools": _tools_with_edit_context()},
    "short_budget": {"max_steps": 12},
    "test_first+edit_context": {"system_prompt": f"{SYSTEM} {TEST_FIRST}", "tools": _tools_with_edit_context()},
}
BASELINE = "baseline"
DEFAULT_MAX_STEPS = 20

# Runs that failed because of the API or the harness say nothing about the arm: logged, but not rewards.
INFRA_FAILURES = ("api_error", "harness_crash")
# API errors every later run would hit as well: stop instead of burning the budget on them.
FATAL_API_ERRORS = ("AuthenticationError", "PermissionDeniedError", "NotFoundError")


def arm_versions(name, arms=ARMS):
    from tracing import sha
    cfg = arms[name]
    return {"prompt_version": sha(cfg.get("system_prompt") or SYSTEM), "tools_version": sha(cfg.get("tools") or TOOLS),
            "max_steps": cfg.get("max_steps", DEFAULT_MAX_STEPS)}


def split_tasks(tasks, n_heldout, seed):
    """Shuffle the tasks with a fixed seed; the first n_heldout are held out, the rest are for training."""
    if not 0 < n_heldout < len(tasks):
        raise ValueError(f"need 0 < held-out tasks < {len(tasks)}, got {n_heldout}")
    order = sorted(tasks, key=lambda t: t["id"])
    random.Random(f"split:{seed}").shuffle(order)
    return order[n_heldout:], order[:n_heldout]


def is_fatal(row):
    return row["failure_type"] == "api_error" and row.get("stop", "").endswith(FATAL_API_ERRORS)


class Budget:
    def __init__(self, max_cost_usd=None):
        self.max_cost_usd, self.spent = max_cost_usd, 0.0

    def exhausted(self):
        return self.max_cost_usd is not None and self.spent >= self.max_cost_usd

    def add(self, row):
        self.spent += row.get("cost_usd", 0.0)


def search(train, arms, run, pulls, seed, budget=None, out=None, log=print):
    """Phase 1. run(task, arm) -> eval row. Returns the sampler, the rows and why the search ended."""
    sampler = ThompsonSampler(list(arms), seed=seed)
    task_rng = random.Random(f"tasks:{seed}")
    budget = budget or Budget()
    rows, reward_total, stopped = [], 0, "pulls"
    for i in range(pulls):
        if budget.exhausted():
            stopped = f"cost limit ${budget.max_cost_usd} reached after {i} pulls"
            break
        arm = sampler.select()
        task = task_rng.choice(train)
        r = run(task, arm)
        budget.add(r)
        if is_fatal(r):
            stopped = f"{r['stop']} on pull {i}; every later run would fail the same way"
            break
        counted = r["failure_type"] not in INFRA_FAILURES
        if counted:
            sampler.update(arm, int(bool(r["passed"])))
            reward_total += int(bool(r["passed"]))
        row = {"pull": i, "arm": arm, "task": task["id"], "passed": bool(r["passed"]), "counted": counted,
               "failure_type": r["failure_type"], "cost_usd": r.get("cost_usd", 0.0),
               "input_tokens": r.get("input_tokens", 0), "output_tokens": r.get("output_tokens", 0),
               "tool_calls": r.get("tool_calls", 0), "steps": r.get("steps", 0),
               "prompt_version": r.get("prompt_version"), "tools_version": r.get("tools_version"),
               "max_steps": r.get("max_steps"), "cum_reward": reward_total,
               "posterior_mean": round(sampler.mean(arm), 4)}
        rows.append(row)
        if out:
            out.write(json.dumps(row) + "\n")
            out.flush()
        log(f"pull {i:>3}  {arm:<24} {task['id']:<24} {'PASS' if r['passed'] else 'FAIL'}  "
            f"${row['cost_usd']:.4f}  mean={row['posterior_mean']:.2f}")
    return sampler, rows, stopped


def confirm(heldout, baseline, winner, run, repeat, seed, budget=None, out=None, log=print):
    """Phase 2: baseline and winner on every held-out task, repeat times, in a seeded order per (repeat, task),
    so neither arm always runs first. Returns the rows and why it ended."""
    budget = budget or Budget()
    rows, stopped = [], "done"
    for i in range(repeat):
        for t in heldout:
            order = [baseline, winner]
            random.Random(f"confirm:{seed}:{i}:{t['id']}").shuffle(order)
            for arm in order:
                if budget.exhausted():
                    return rows, f"cost limit ${budget.max_cost_usd} reached during the held-out runs"
                r = run(t, arm)
                budget.add(r)
                if is_fatal(r):
                    return rows, f"{r['stop']} during the held-out runs"
                row = {"repeat": i, "arm": arm, "task": t["id"], "passed": bool(r["passed"]),
                       "counted": r["failure_type"] not in INFRA_FAILURES, "failure_type": r["failure_type"],
                       "cost_usd": r.get("cost_usd", 0.0), "tool_calls": r.get("tool_calls", 0),
                       "input_tokens": r.get("input_tokens", 0), "output_tokens": r.get("output_tokens", 0)}
                rows.append(row)
                if out:
                    out.write(json.dumps(row) + "\n")
                    out.flush()
                log(f"held-out r{i}  {arm:<24} {t['id']:<24} {'PASS' if r['passed'] else 'FAIL'}  "
                    f"${row['cost_usd']:.4f}")
    return rows, stopped


def arm_stats(rows, arm):
    rs = [r for r in rows if r["arm"] == arm and r["counted"]]
    n, passes = len(rs), sum(r["passed"] for r in rs)
    return {"n": n, "passes": passes, "pass_rate": passes / n if n else None,
            "mean_cost_usd": sum(r["cost_usd"] for r in rs) / n if n else None,
            "mean_tool_calls": sum(r["tool_calls"] for r in rs) / n if n else None}


def prob_better(a, b, n=20000, seed=0):
    """P(pass rate of a > pass rate of b) under independent Beta(1 + passes, 1 + fails) posteriors."""
    rng = random.Random(seed)
    wins = 0
    for _ in range(n):
        wins += rng.betavariate(1 + a["passes"], 1 + a["n"] - a["passes"]) > \
            rng.betavariate(1 + b["passes"], 1 + b["n"] - b["passes"])
    return wins / n


def decide(rows, baseline, winner, cost_tolerance=0.05):
    """The keep rule: adopt the winner only if, on held-out tasks, it passes at least as often as the baseline
    and costs at most (1 + cost_tolerance) times as much. Ties in pass rate go to the winner only if the cost
    rule holds; anything missing keeps the baseline."""
    b, w = arm_stats(rows, baseline), arm_stats(rows, winner)
    result = {"baseline": b, "winner": w, "cost_tolerance": cost_tolerance}
    if not b["n"] or not w["n"]:
        return {**result, "adopt": False, "reason": "not enough held-out runs to compare; kept the baseline"}
    result["p_winner_better"] = round(prob_better(w, b), 4)
    if w["pass_rate"] < b["pass_rate"]:
        return {**result, "adopt": False, "reason": f"held-out pass rate {w['pass_rate']:.0%} < baseline "
                                                    f"{b['pass_rate']:.0%}; kept the baseline"}
    limit = b["mean_cost_usd"] * (1 + cost_tolerance)
    if w["mean_cost_usd"] > limit:
        return {**result, "adopt": False, "reason": f"mean cost ${w['mean_cost_usd']:.5f} > ${limit:.5f} "
                                                    f"(baseline x {1 + cost_tolerance:g}); kept the baseline"}
    return {**result, "adopt": True, "reason": f"held-out pass rate {w['pass_rate']:.0%} >= baseline "
                                               f"{b['pass_rate']:.0%} at mean cost ${w['mean_cost_usd']:.5f} "
                                               f"<= ${limit:.5f}"}


def summarize(sampler, pulls, heldout_rows, decision, winner, stopped, spent):
    counted = [p for p in pulls if p["counted"]]
    reward = sum(p["passed"] for p in counted)
    # What uniform allocation would have earned with the same number of pulls, estimated from the posterior
    # means. An estimate: it uses the bandit's own data, and arms it rarely played have wide posteriors.
    uniform = len(counted) * sum(sampler.mean(a) for a in sampler.arms) / len(sampler.arms)
    return {"arms": sampler.summary(), "winner": winner, "pulls": len(pulls), "counted_pulls": len(counted),
            "infra_failures": len(pulls) - len(counted), "reward": reward,
            "uniform_reward_estimate": round(uniform, 2), "search_stopped": stopped["search"],
            "confirm_stopped": stopped.get("confirm"), "heldout_runs": len(heldout_rows),
            "decision": decision, "cost_usd": round(spent, 5),
            "search_cost_usd": round(sum(p["cost_usd"] for p in pulls), 5)}


def render_markdown(summary, manifest):
    lines = [f"# Bandit tuning run {manifest['run_id']}", "",
             (f"Model `{manifest['model']}`, {summary['pulls']} pulls ({summary['counted_pulls']} counted, "
              f"{summary['infra_failures']} API/harness failures not counted), "
              f"total cost ${summary['cost_usd']:.4f}."),
             f"Train tasks: {', '.join(manifest['split']['train'])}.",
             f"Held-out tasks: {', '.join(manifest['split']['heldout'])}.", "",
             "## Search (train tasks)", "",
             "| Arm | Pulls | Passes | Posterior mean | 95% interval | P(best) |", "|---|---|---|---|---|---|"]
    for name, a in summary["arms"].items():
        lines.append(f"| {name} | {a['pulls']} | {a['passes']} | {a['mean']:.2f} | "
                     f"{a['ci95'][0]:.2f}-{a['ci95'][1]:.2f} | {a['prob_best']:.2f} |")
    lines += ["", (f"Reward: {summary['reward']} passes; uniform allocation over the same pulls would have earned "
                   f"about {summary['uniform_reward_estimate']} (estimate). "
                   f"Search ended: {summary['search_stopped']}."),
              "", "## Held-out confirmation", ""]
    d = summary["decision"]
    if summary["winner"] == manifest["baseline"]:
        lines.append("The search ranked the baseline first, so there was nothing to confirm.")
    else:
        lines += ["| Arm | Runs | Pass rate | Mean cost | Tool calls / run |", "|---|---|---|---|---|"]
        for role in ("baseline", "winner"):
            s = d[role]
            name = manifest["baseline"] if role == "baseline" else summary["winner"]
            if s["n"]:
                lines.append(f"| {name} | {s['n']} | {s['pass_rate']:.0%} | ${s['mean_cost_usd']:.5f} | "
                             f"{s['mean_tool_calls']:.1f} |")
            else:
                lines.append(f"| {name} | 0 | - | - | - |")
        if "p_winner_better" in d:
            lines.append(f"\nP(winner's pass rate > baseline's | held-out data) = {d['p_winner_better']:.2f}.")
    verdict = f"adopt {summary['winner']}" if d["adopt"] else "keep the baseline"
    lines += ["", f"**Decision:** {verdict}. {d['reason'][0].upper()}{d['reason'][1:]}.", ""]
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="Tune prompt/tool variants with Thompson sampling on the hard suite.")
    ap.add_argument("--model", default="claude-haiku-5-5")
    ap.add_argument("--arms", nargs="+", choices=list(ARMS), default=list(ARMS),
                    help="arms to compare (the baseline is always included)")
    ap.add_argument("--pulls", type=int, default=240, help="search budget in task runs")
    ap.add_argument("--heldout", type=int, default=4, help="hard-suite tasks held out for confirmation")
    ap.add_argument("--repeat", type=int, default=3, help="held-out runs per task and arm")
    ap.add_argument("--seed", type=int, default=0, help="seeds the task split, the sampler and the task draws")
    ap.add_argument("--cost-tolerance", type=float, default=0.05,
                    help="the winner may cost at most baseline x (1 + this) on held-out tasks")
    ap.add_argument("--max-cost-usd", type=float, help="stop once the run has spent this much (both phases)")
    ap.add_argument("--sandbox", choices=["docker", "none"], default="docker")
    ap.add_argument("--sandbox-image", default=None, help="image for --sandbox docker (default: eval.py's)")
    ap.add_argument("--dry-run", action="store_true", help="print the arms and the split, then exit; no API calls")
    args = ap.parse_args()

    import eval as ev
    from pricing import PRICES
    from tracing import build_manifest

    arms = {a: ARMS[a] for a in dict.fromkeys([BASELINE, *args.arms])}
    tasks = ev.load_tasks(None, "hard")
    train, heldout = split_tasks(tasks, args.heldout, args.seed)
    print(f"train ({len(train)}): {', '.join(t['id'] for t in train)}")
    print(f"held-out ({len(heldout)}): {', '.join(t['id'] for t in heldout)}")
    for a in arms:
        v = arm_versions(a, arms)
        print(f"arm {a:<24} prompt={v['prompt_version']} tools={v['tools_version']} max_steps={v['max_steps']}")
    if args.dry_run:
        return
    if args.max_cost_usd is not None and args.model not in PRICES:
        sys.exit(f"--max-cost-usd needs a price for {args.model} in pricing.py")

    try:
        runner = ev.make_runner(args.sandbox, args.sandbox_image or ev.DEFAULT_IMAGE) \
            if args.sandbox == "docker" else ev.make_runner("none")
    except ev.SandboxUnavailable as e:
        sys.exit(f"sandbox unavailable: {e}")

    run_id = f"tune-{datetime.now():%Y%m%d-%H%M%S}_{args.model}"
    run_dir = RUNS_DIR / run_id
    (run_dir / "traces").mkdir(parents=True)
    manifest = build_manifest(run_id, args.model, DEFAULT_MAX_STEPS, args.repeat, tasks, PROJECT_DIR)
    manifest.update(baseline=BASELINE, seed=args.seed, pulls=args.pulls, cost_tolerance=args.cost_tolerance,
                    split={"train": [t["id"] for t in train], "heldout": [t["id"] for t in heldout]},
                    arms={a: arm_versions(a, arms) for a in arms})
    manifest["config"]["sandbox"] = runner.describe()
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    if manifest["git"]["dirty"]:
        print("warning: uncommitted changes; this run is not reproducible from a commit")

    counter = {"n": 0}

    def run(task, arm):
        cfg = arms[arm]
        counter["n"] += 1
        trace = run_dir / "traces" / f"{counter['n']:04d}__{arm}__{task['id']}.jsonl"
        return ev.run_task(task, args.model, cfg.get("max_steps", DEFAULT_MAX_STEPS), trace_path=trace,
                           run_id=run_id, sandbox=runner, system_prompt=cfg.get("system_prompt"),
                           tools=cfg.get("tools"))

    budget = Budget(args.max_cost_usd)
    with (run_dir / "pulls.jsonl").open("w") as f:
        sampler, pulls, search_stop = search(train, arms, run, args.pulls, args.seed, budget, out=f)
    winner = sampler.best()
    stopped = {"search": search_stop}
    heldout_rows = []
    if winner == BASELINE:   # also the case with no counted pulls: every mean is then 0.5 and ties go first
        decision = {"adopt": False, "reason": "the search ranked the baseline first; kept the baseline"}
    else:
        print(f"\nwinner on train: {winner}; confirming against {BASELINE} on held-out tasks")
        with (run_dir / "heldout.jsonl").open("w") as f:
            heldout_rows, stopped["confirm"] = confirm(heldout, BASELINE, winner, run, args.repeat, args.seed,
                                                       budget, out=f)
        decision = decide(heldout_rows, BASELINE, winner, args.cost_tolerance)
    summary = summarize(sampler, pulls, heldout_rows, decision, winner, stopped, budget.spent)
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    md = render_markdown(summary, manifest)
    (run_dir / "summary.md").write_text(md)
    print("\n" + md)
    print(f"results: {run_dir}")


if __name__ == "__main__":
    main()
