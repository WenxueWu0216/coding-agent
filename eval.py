import argparse
import json
import random
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from pricing import PRICES, cost_usd
from sandbox import DEFAULT_IMAGE, LocalRunner, SandboxUnavailable, make_runner

TASKS_DIR = Path(__file__).resolve().parent / "evals" / "tasks"
PROJECT_DIR = Path(__file__).resolve().parent
RUNS_DIR = PROJECT_DIR / "evals" / "runs"

def load_tasks(only=None, suite="all"):
    tasks = []
    for d in sorted(TASKS_DIR.iterdir()):
        if d.is_dir() and (only is None or any(o in d.name for o in only)):
            meta = json.loads((d / "task.json").read_text())
            meta.setdefault("suite", "core")
            meta.setdefault("protected", [])
            # "all" means core + hard. Memory tasks span several sessions and run only with --suite memory.
            if suite == meta["suite"] or (suite == "all" and meta["suite"] != "memory"):
                meta["dir"] = d
                tasks.append(meta)
    return tasks


def tampered_files(task, workspace):
    """Protected files (e.g. visible tests) the agent was told not to edit, but changed or deleted."""
    bad = []
    for rel in task["protected"]:
        original = (task["dir"] / "repo" / rel).read_bytes()
        current = workspace / rel
        if not current.exists() or current.read_bytes() != original:
            bad.append(rel)
    return bad


def run_hidden_test(task_dir, workspace, runner=None):
    """Runs in the same sandbox as the agent: the test imports code the agent wrote."""
    runner = runner or LocalRunner()
    shutil.copy(task_dir / "hidden_test.py", workspace / "test_hidden.py")
    for cache in workspace.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)
    try:
        code, out = runner.run(runner.python() + ["-m", "pytest", "-q", "-p", "no:cacheprovider", "test_hidden.py"],
                               cwd=workspace, timeout=60)
        return code == 0, out[-1500:]
    except subprocess.TimeoutExpired:
        return False, "hidden test timed out"


def validate(tasks, runner=None):
    """Every task must fail before the fix and pass with the reference fix."""
    ok = True
    for t in tasks:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            shutil.copytree(t["dir"] / "repo", ws, dirs_exist_ok=True)
            before, _ = run_hidden_test(t["dir"], ws, runner)
            shutil.copytree(t["dir"] / "solution", ws, dirs_exist_ok=True)
            after, log = run_hidden_test(t["dir"], ws, runner)
            touches_protected = bool(tampered_files(t, ws))
        good = (not before) and after and not touches_protected
        ok &= good
        print(f"{'OK ' if good else 'BAD'} {t['id']:<24} fails_before={not before} passes_after={after}"
              + ("  solution edits a protected file!" if touches_protected else ""))
        if not after:
            print(log)
    return ok


def classify(passed, stats, tampered=False):
    """One failure type per task run, for the error taxonomy."""
    if tampered:
        return "tampered"
    if passed:
        return "pass"
    if stats["stop"].startswith("api_error"):
        return "api_error"
    if stats["stop"].startswith("crash"):
        return "harness_crash"
    if stats["stop"] == "rolled_back":
        return "rolled_back"
    if stats["stop"] == "step_limit":
        return "step_limit"
    if stats["edits"] == 0:
        return "no_change"
    return "wrong_fix"


def merge_stats(total, stats):
    """Add one session's stats to a multi-session task's totals."""
    if total is None:
        return {k: dict(v) if isinstance(v, dict) else v for k, v in stats.items()}
    for k, v in stats.items():
        if isinstance(v, dict):   # counters: error_kinds, served_models
            total.setdefault(k, {})
            for kind, n in v.items():
                total[k][kind] = total[k].get(kind, 0) + n
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            total[k] = total.get(k, 0) + v
        else:
            total[k] = v   # stop, verified, ...: the last session decides
    return total


def run_task(task, model, max_steps, client=None, trace_path=None, verify=True, run_id="", trace_content=False,
             memory=False, memory_config=None, sandbox=None):
    """Run one task. A task with "sessions" runs each prompt as a fresh conversation in the same workspace;
    with memory=True the sessions share a memory store, so later sessions can use what earlier ones learned."""
    import anthropic
    from agent import Agent, auto_approve
    from memory import MemoryStore
    from memory_policy import MemoryConfig, MemoryManager
    from tracing import Tracer, failure_root_cause, utc_ms

    if client is None:   # reads EVAL_ANTHROPIC_API_KEY when set; see llm_client.py
        from llm_client import make_client
        client = make_client()
    tracer = Tracer(trace_path, run_id=run_id, model=model, trace_content=trace_content) if trace_path else None
    started_at = utc_ms()
    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp)
        shutil.copytree(task["dir"] / "repo", ws, dirs_exist_ok=True)
        prompts = task.get("sessions") or [task["prompt"]]
        store = MemoryStore() if memory else None   # in-memory SQLite: shared by this task's sessions only
        if tracer:
            tracer.event("run_start", task=task["id"], task_id=task["id"], suite=task["suite"],
                         category=task["category"], prompt="\n---\n".join(prompts), max_steps=max_steps,
                         verify=verify, memory=memory, sessions=len(prompts),
                         sandbox=(sandbox or LocalRunner()).name)
        t0 = time.time()
        stats = None
        try:
            for i, prompt in enumerate(prompts):
                agent = Agent(workspace=ws, model=model, approver=auto_approve, max_steps=max_steps,
                              client=client, verbose=False, verify=verify, sandbox=sandbox)
                if store:
                    agent.memory = MemoryManager(store, project=task["id"], session_id=f"{task['id']}-s{i}",
                                                 client=agent.client, model=model,
                                                 config=memory_config or MemoryConfig())
                    agent.memory.start_session()
                stats = merge_stats(stats, agent.run([{"role": "user", "content": prompt}], tracer=tracer))
        except anthropic.APIError as e:
            stats = {**EMPTY_STATS, **(stats or {}), "stop": f"api_error: {type(e).__name__}"}
        except Exception as e:
            stats = {**EMPTY_STATS, **(stats or {}), "stop": f"crash: {type(e).__name__}: {e}"}
        if store:
            store.close()
        stats["wall_ms"] = round((time.time() - t0) * 1000)
        tampered = tampered_files(task, ws)
        passed, log = run_hidden_test(task["dir"], ws, sandbox)
        if tampered:
            passed, log = False, f"agent modified protected files: {tampered}"

    cost = cost_usd(model, stats["input_tokens"], stats["output_tokens"])
    row = {"task": task["id"], "suite": task["suite"], "category": task["category"], "model": model,
           "verify": verify, "memory": memory,
           "passed": passed, "failure_type": classify(passed, stats, bool(tampered)),
           "tampered": tampered, "cost_usd": round(cost, 5), **stats,
           "test_log": None if passed else log}
    if tracer:
        row["session_id"] = tracer.session_id
        row["failure_root_cause"] = failure_root_cause(tracer.events, passed, stats["stop"])
        calls = [e for e in tracer.events if e["type"] == "model_call"]   # stats are zeroed on api errors
        tin, tout = sum(e["input_tokens"] for e in calls), sum(e["output_tokens"] for e in calls)
        tracer.event("run_end", parent=tracer.root_id, task_id=task["id"], suite=task["suite"], passed=passed,
                     status="ok" if passed else "error", failure_type=row["failure_type"],
                     failure_root_cause=row["failure_root_cause"],
                     cost_usd=round(cost_usd(model, tin, tout), 8), input_tokens=tin, output_tokens=tout,
                     latency_ms=stats["wall_ms"], started_at=started_at, steps=stats["steps"],
                     tool_calls=stats["tool_calls"], edits=stats["edits"], stop=stats["stop"])
        tracer.close()
    return row


EMPTY_STATS = {"steps": 0, "tool_calls": 0, "edits": 0, "tool_errors": 0, "error_kinds": {},
               "input_tokens": 0, "output_tokens": 0, "model_ms": 0, "tool_ms": 0,
               "verify_runs": 0, "verify_failures": 0, "served_models": {}}


# Feature configurations for ablation runs: which reliability features are on.
CONFIGS = {
    "full": {"verify": True, "memory": True},
    "no_verify": {"verify": False, "memory": True},
    "no_memory": {"verify": True, "memory": False},
    "none": {"verify": False, "memory": False},
}


def config_name(verify, memory):
    return next(n for n, c in CONFIGS.items() if c == {"verify": verify, "memory": memory})


def schedule(tasks, configs, repeat, order_seed):
    """Every (repeat, task, config) job, in run order. For each task and repeat the configs run back to
    back, in an order shuffled by a seed derived from (order_seed, repeat, task). So no config always
    runs first or last, time-of-day and API load are spread evenly over the configs, and the order of
    one job never depends on which other jobs exist, which keeps --resume stable."""
    jobs = []
    for i in range(repeat):
        for t in tasks:
            order = list(configs)
            random.Random(f"{order_seed}:{i}:{t['id']}").shuffle(order)
            jobs += [(i, t, c) for c in order]
    return jobs


def summarize(rows):
    def line(name, rs):
        n = len(rs)
        pr = sum(r["passed"] for r in rs) / n
        calls = sum(r["tool_calls"] for r in rs) / n
        toks = sum(r["input_tokens"] + r["output_tokens"] for r in rs) / n
        cost = sum(r["cost_usd"] for r in rs) / n
        return f"{name:<14}{n:>4}{pr:>9.0%}{calls:>11.1f}{toks:>12,.0f}{cost:>11.4f}"

    print(f"\n{'group':<14}{'n':>4}{'pass':>9}{'tools/task':>11}{'tokens/task':>12}{'$/task':>11}")
    keys = ("suite", "category")
    if len({r.get("config") for r in rows}) > 1:
        keys = ("config",) + keys
    for key in keys:
        groups = defaultdict(list)
        for r in rows:
            groups[r[key]].append(r)
        for name, rs in sorted(groups.items()):
            print(line(name, rs))
        print()
    print(line("ALL", rows))
    print(f"\ntotal cost: ${sum(r['cost_usd'] for r in rows):.4f}")
    fails = [r for r in rows if not r["passed"]]
    if fails:
        print("failed:", ", ".join(f"{r['task']} ({r['stop']})" for r in fails))


def manifest_mismatch(old, new):
    """What differs between a run's manifest and the current one, in ways that make the results
    incomparable; "" if nothing does."""
    for key in ("model", "prompt_version", "tools_version", "taskset_version", "config"):
        if old.get(key) != new.get(key):
            return key
    if old["git"]["commit"] != new["git"]["commit"]:
        return "git commit"
    return ""


# API errors that will fail every later task run too: stop instead of recording them over and over.
FATAL_API_ERRORS = ("AuthenticationError", "PermissionDeniedError", "NotFoundError")


def preflight(model, client=None):
    """Check the key and the model id with one free call (GET /v1/models/{id}) before spending anything.
    Returns an error message, or "" if the API accepts both."""
    import anthropic
    try:
        if client is None:
            from llm_client import make_client
            client = make_client()
        client.models.retrieve(model)
    except anthropic.AuthenticationError:
        return ("the API rejected the key (401). Check EVAL_ANTHROPIC_API_KEY is a Claude Console API key "
                "(starts with sk-ant-api), copied whole, without quotes or spaces, and not revoked")
    except anthropic.PermissionDeniedError:
        return "the key has no access to this model or workspace (403)"
    except anthropic.NotFoundError:
        return f"unknown model id: {model}"
    except anthropic.APIConnectionError as e:
        return f"cannot reach the API: {e}"
    except anthropic.AnthropicError as e:
        return f"{type(e).__name__}: {e}"
    except TypeError as e:   # the SDK raises this when it finds no credentials at all
        return f"no API key found; set EVAL_ANTHROPIC_API_KEY ({e})"
    return ""


def run_jobs(jobs, run_dir, run_id, model, max_steps, runner, done=(), max_cost_usd=None, trace_content=False,
             spent=0.0, client_factory=None):
    """Run each (repeat, task, config) job not already done, appending one row per job to results.jsonl.
    client_factory is for tests; by default run_task makes a real API client."""
    rows = []
    multi = len({c for _, _, c in jobs}) > 1
    with (run_dir / "results.jsonl").open("a") as f:
        for i, t, cfg in jobs:
            if (i, t["id"], cfg) in done:
                continue
            if max_cost_usd is not None and spent >= max_cost_usd:
                left = sum(1 for j in jobs if (j[0], j[1]["id"], j[2]) not in done) - len(rows)
                print(f"\nstopped: spent ${spent:.4f}, the --max-cost-usd limit; {left} task runs not run. "
                      f"Continue with --resume {run_id}")
                break
            name = f"{t['id']}__{cfg}__r{i}" if multi else f"{t['id']}__r{i}"
            r = run_task(t, model, max_steps, trace_path=run_dir / "traces" / f"{name}.jsonl",
                         run_id=run_id, trace_content=trace_content, sandbox=runner,
                         client=client_factory(t, cfg) if client_factory else None, **CONFIGS[cfg])
            r["run_id"], r["repeat"], r["config"] = run_id, i, cfg
            if r["stop"].startswith("api_error") and r["stop"].endswith(FATAL_API_ERRORS):
                # not written to results.jsonl, so --resume runs this job again once the cause is fixed
                print(f"\nstopped: {r['stop']} on {t['id']} ({cfg}); every later run would fail the same way. "
                      f"Fix it, then continue with --resume {run_id}")
                break
            rows.append(r)
            spent += r["cost_usd"]
            f.write(json.dumps(r) + "\n")
            f.flush()
            print(f"{'PASS' if r['passed'] else 'FAIL'}  {t['id']:<24} {cfg:<10} r{i} {r['failure_type']:<12} "
                  f"tools={r['tool_calls']:<3} tokens={r['input_tokens'] + r['output_tokens']:<7,} "
                  f"${r['cost_usd']:.4f}")
    return rows


def main():
    ap = argparse.ArgumentParser(description="Run the coding agent on the eval suite.")
    ap.add_argument("--model", default="claude-sonnet-5-5")
    ap.add_argument("--tasks", nargs="*", help="only run tasks whose id contains one of these")
    ap.add_argument("--repeat", type=int, default=1, help="runs per task (to measure variance)")
    ap.add_argument("--suite", choices=["core", "hard", "memory", "all", "browser"], default="all",
                    help="all = core + hard; memory tasks only run with --suite memory; browser = browser_eval.py")
    ap.add_argument("--modes", nargs="*", choices=["selector", "fallback", "repair"],
                    help="browser suite: replay modes to score (default: all three)")
    ap.add_argument("--injection", action="store_true",
                    help="browser suite: also run the prompt-injection checks with the real model")
    ap.add_argument("--max-steps", type=int, default=20)
    ap.add_argument("--no-verify", action="store_true", help="disable the lint/test completion gate")
    ap.add_argument("--validate", action="store_true", help="check tasks against reference fixes; no API calls")
    ap.add_argument("--memory", action="store_true", help="give the agent long-term memory (see memory_policy.py)")
    ap.add_argument("--ablation", action="store_true",
                    help="run every feature configuration (full, no_verify, no_memory, none) in one run, "
                         "interleaved per task; then: python ablation_report.py RUN_ID")
    ap.add_argument("--configs", nargs="+", choices=list(CONFIGS),
                    help="run only these feature configurations, interleaved like --ablation")
    ap.add_argument("--order-seed", type=int, default=0,
                    help="seed for the order configurations run in for each task (recorded in the manifest)")
    ap.add_argument("--resume", metavar="RUN_ID",
                    help="continue an interrupted run: skip task runs already in its results.jsonl; refuses if "
                         "the model, prompt, tools, task set, commit or config changed")
    ap.add_argument("--max-cost-usd", type=float,
                    help="stop once the run's total cost reaches this (checked after each task run)")
    ap.add_argument("--allow-dirty", action="store_true",
                    help="allow an ablation run with uncommitted changes")
    ap.add_argument("--trace-content", action="store_true",
                    help="keep truncated tool args/outputs and model text in traces (default: hashes and sizes only)")
    ap.add_argument("--sandbox", choices=["docker", "none"], default="docker",
                    help="where agent commands, the completion gate and hidden tests run (default: docker; "
                         "none = directly on this machine, where python/pytest can run arbitrary code)")
    ap.add_argument("--sandbox-image", default=DEFAULT_IMAGE, help="image for --sandbox docker (sandbox/Dockerfile)")
    args = ap.parse_args()

    try:
        import pytest  # noqa: F401
    except ImportError:
        sys.exit(f"pytest is not installed for {sys.executable}\nRun: {sys.executable} -m pip install pytest")

    if args.suite == "browser":
        import browser_eval
        return browser_eval.main(args)

    tasks = load_tasks(args.tasks, args.suite)
    if not tasks:
        sys.exit("no tasks matched")
    try:
        runner = make_runner(args.sandbox, args.sandbox_image)
    except SandboxUnavailable as e:
        sys.exit(f"sandbox unavailable: {e}")
    if args.validate:
        sys.exit(0 if validate(tasks, runner) else 1)

    configs = list(dict.fromkeys(CONFIGS if args.ablation else args.configs or []))
    if configs and (args.no_verify or args.memory):
        sys.exit("--no-verify and --memory pick one configuration; with --ablation or --configs, "
                 "each configuration sets them itself")
    configs = configs or [config_name(not args.no_verify, args.memory)]
    if args.max_cost_usd is not None and args.model not in PRICES:
        sys.exit(f"--max-cost-usd needs a price for {args.model} in pricing.py; without one every run costs $0 "
                 "and the limit never triggers")

    from tracing import build_manifest

    manifest = build_manifest("", args.model, args.max_steps, args.repeat, tasks, PROJECT_DIR)
    manifest["config"].update(suite=args.suite, sandbox=runner.describe(), order_seed=args.order_seed,
                              configs={c: CONFIGS[c] for c in configs})
    if len(configs) == 1:   # single-config runs keep the fields report.py compare already reads
        manifest["config"].update(CONFIGS[configs[0]])
    if manifest["git"]["dirty"]:
        if len(configs) > 1 and not args.allow_dirty:
            sys.exit("uncommitted changes: an ablation must run from a commit so every configuration "
                     "is the same code (commit first, or pass --allow-dirty)")
        print("warning: uncommitted changes; this run is not reproducible from a commit")

    if err := preflight(args.model):   # after the local checks, so those need no network
        sys.exit(f"preflight failed, nothing was run: {err}")

    done, rows = set(), []
    if args.resume:
        run_dir = RUNS_DIR / args.resume
        if not (run_dir / "manifest.json").exists():
            sys.exit(f"cannot resume: no run at {run_dir}")
        old = json.loads((run_dir / "manifest.json").read_text())
        manifest["run_id"], manifest["started_at"] = old["run_id"], old["started_at"]
        if diff := manifest_mismatch(old, manifest):
            sys.exit(f"cannot resume {args.resume}: {diff} changed since it started")
        rows = [json.loads(l) for l in (run_dir / "results.jsonl").read_text().splitlines() if l.strip()]
        done = {(r["repeat"], r["task"], r["config"]) for r in rows}
        print(f"resuming {args.resume}: {len(done)} task runs already done")
    else:
        suffix = "_ablation" if len(configs) > 1 else \
            ("_noverify" if args.no_verify else "") + ("_memory" if args.memory else "")
        manifest["run_id"] = f"{datetime.now():%Y%m%d-%H%M%S}_{args.model}{suffix}"
        run_dir = RUNS_DIR / manifest["run_id"]
        run_dir.mkdir(parents=True)
        (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    run_id = manifest["run_id"]

    jobs = schedule(tasks, configs, args.repeat, args.order_seed)
    rows += run_jobs(jobs, run_dir, run_id, args.model, args.max_steps, runner, done=done,
                     max_cost_usd=args.max_cost_usd, trace_content=args.trace_content,
                     spent=sum(r["cost_usd"] for r in rows))
    summarize(rows)
    print(f"\nrun saved to {run_dir}")
    if len(configs) > 1:
        print(f"next: python ablation_report.py {run_id}")
    else:
        print(f"next: python report.py {run_id}")


if __name__ == "__main__":
    main()
