import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from statistics import median

from pricing import cost_usd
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
        return {**stats, "error_kinds": dict(stats["error_kinds"])}
    for k, v in stats.items():
        if k == "error_kinds":
            for kind, n in v.items():
                total[k][kind] = total[k].get(kind, 0) + n
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            total[k] = total.get(k, 0) + v
        else:
            total[k] = v   # stop, verified, ...: the last session decides
    return total


def _delta(runner, before):
    """How much each sandbox counter grew since `before` (a copy of runner.stats)."""
    now = getattr(runner, "stats", {})
    return {k: now[k] - before.get(k, 0) for k in now}


def run_task(task, model, max_steps, client=None, trace_path=None, verify=True, run_id="", trace_content=False,
             memory=False, memory_config=None, sandbox=None, system_prompt=None, tools=None):
    """Run one task. A task with "sessions" runs each prompt as a fresh conversation in the same workspace;
    with memory=True the sessions share a memory store, so later sessions can use what earlier ones learned.

    With a DockerSandbox of scope "task", the task gets its own container (TaskContainer): started after the
    workspace is copied, used for every command of every session, and removed before grading. The hidden
    test then runs in a fresh container, so nothing the agent left running or wrote to /tmp can touch it.

    system_prompt and tools override agent.SYSTEM and agent.TOOLS (tune.py compares such variants); the row
    records the hashes of the ones used, so results from different variants are never mixed up."""
    import anthropic
    from agent import SYSTEM, TOOLS, Agent, auto_approve
    from memory import MemoryStore
    from memory_policy import MemoryConfig, MemoryManager
    from tracing import Tracer, failure_root_cause, sha, utc_ms

    if client is None:   # reads EVAL_ANTHROPIC_API_KEY when set; see llm_client.py
        from llm_client import make_client
        client = make_client()
    tracer = Tracer(trace_path, run_id=run_id, model=model, trace_content=trace_content) if trace_path else None
    started_at = utc_ms()
    task_t0 = time.perf_counter()
    per_task = getattr(sandbox, "scope", None) == "task"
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
        before = dict(getattr(sandbox, "stats", {}))
        # the task's own container, torn down when the block ends (also on a crash); or the shared runner
        with (sandbox.task_container(ws) if per_task else nullcontext(sandbox)) as box:
            t0 = time.time()
            stats = None
            try:
                for i, prompt in enumerate(prompts):
                    agent = Agent(workspace=ws, model=model, approver=auto_approve, max_steps=max_steps,
                                  client=client, verbose=False, verify=verify, sandbox=box,
                                  system_prompt=system_prompt, tools=tools)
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
            stats["wall_ms"] = round((time.time() - t0) * 1000)
        if store:
            store.close()
        box_stats = box.stats if per_task else _delta(sandbox, before)
        tampered = tampered_files(task, ws)
        before_grade = dict(getattr(sandbox, "stats", {}))
        grade_t0 = time.perf_counter()
        passed, log = run_hidden_test(task["dir"], ws, sandbox)
        grade_ms = round((time.perf_counter() - grade_t0) * 1000, 1)
        if tampered:
            passed, log = False, f"agent modified protected files: {tampered}"
    timing = {"task_wall_ms": round((time.perf_counter() - task_t0) * 1000, 1), "grade_ms": grade_ms}
    if sandbox is not None and hasattr(sandbox, "stats"):
        grading = _delta(sandbox, before_grade)
        timing.update({
            "sandbox_scope": sandbox.scope,
            # containers this task started: its task container (or one per command) plus the grader's
            "containers": box_stats["containers"] + grading["containers"],
            "sandbox_commands": box_stats["commands"],              # commands run for the agent and the gate
            "sandbox_command_ms": round(box_stats["command_ms"], 1),
            # per-task only: per-command containers start inside each command (see bench_sandbox.py)
            "container_start_ms": box_stats["start_ms"] if per_task else None,
            "container_stop_ms": box_stats["stop_ms"] if per_task else None,
        })

    cost = cost_usd(model, stats["input_tokens"], stats["output_tokens"])
    row = {"task": task["id"], "suite": task["suite"], "category": task["category"], "model": model,
           "verify": verify, "memory": memory, "max_steps": max_steps,
           "prompt_version": sha(system_prompt or SYSTEM), "tools_version": sha(tools or TOOLS),
           "passed": passed, "failure_type": classify(passed, stats, bool(tampered)),
           "tampered": tampered, "cost_usd": round(cost, 5), **stats, **timing,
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
               "verify_runs": 0, "verify_failures": 0}


def summarize(rows):
    def line(name, rs):
        n = len(rs)
        pr = sum(r["passed"] for r in rs) / n
        calls = sum(r["tool_calls"] for r in rs) / n
        toks = sum(r["input_tokens"] + r["output_tokens"] for r in rs) / n
        cost = sum(r["cost_usd"] for r in rs) / n
        return f"{name:<14}{n:>4}{pr:>9.0%}{calls:>11.1f}{toks:>12,.0f}{cost:>11.4f}"

    print(f"\n{'group':<14}{'n':>4}{'pass':>9}{'tools/task':>11}{'tokens/task':>12}{'$/task':>11}")
    for key in ("suite", "category"):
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


def timing_summary(rows, wall_s, sandbox):
    """Where the eval's time went. Written to timing.json and printed after the pass rates."""
    def pct(xs, q):
        xs = sorted(xs)
        return xs[min(len(xs) - 1, round(q * (len(xs) - 1)))] if xs else None

    starts = [r["container_start_ms"] for r in rows if r.get("container_start_ms") is not None]
    commands = sum(r.get("sandbox_commands", 0) for r in rows)
    command_ms = sum(r.get("sandbox_command_ms", 0) for r in rows)
    out = {
        "eval_wall_s": round(wall_s, 2),
        "tasks": len(rows),
        "sandbox": sandbox.describe(),
        "task_wall_ms_median": round(median(r["task_wall_ms"] for r in rows), 1) if rows else None,
        "model_s": round(sum(r["model_ms"] for r in rows) / 1000, 2),
        "containers_started": sum(r.get("containers", 0) for r in rows),
        "sandbox_commands": commands,
        "sandbox_command_s": round(command_ms / 1000, 2),
        "sandbox_ms_per_command": round(command_ms / commands, 1) if commands else None,
        "grade_s": round(sum(r["grade_ms"] for r in rows) / 1000, 2),
        "container_start_ms": {"median": round(median(starts), 1), "p95": pct(starts, 0.95),
                               "max": max(starts), "n": len(starts)} if starts else None,
        "container_stop_s": round(sum(r.get("container_stop_ms") or 0 for r in rows) / 1000, 2),
    }
    print(f"\neval wall time: {out['eval_wall_s']:.1f}s for {len(rows)} task runs "
          f"(model {out['model_s']:.1f}s, sandboxed commands {out['sandbox_command_s']:.1f}s, "
          f"grading {out['grade_s']:.1f}s)")
    if "scope" in out["sandbox"]:
        line = (f"sandbox: {out['sandbox']['scope']} scope, {out['containers_started']} containers, "
                f"{commands} commands, {out['sandbox_ms_per_command']} ms/command")
        if starts:
            line += (f"; container start median {out['container_start_ms']['median']} ms, "
                     f"p95 {out['container_start_ms']['p95']} ms")
        print(line)
    return out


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
    ap.add_argument("--trace-content", action="store_true",
                    help="keep truncated tool args/outputs and model text in traces (default: hashes and sizes only)")
    ap.add_argument("--sandbox", choices=["docker", "none"], default="docker",
                    help="where agent commands, the completion gate and hidden tests run (default: docker; "
                         "none = directly on this machine, where python/pytest can run arbitrary code)")
    ap.add_argument("--sandbox-image", default=DEFAULT_IMAGE, help="image for --sandbox docker (sandbox/Dockerfile)")
    ap.add_argument("--sandbox-scope", choices=["task", "command"], default="task",
                    help="task (default): one fresh container per task, removed when the task ends; "
                         "command: a fresh container for every command")
    ap.add_argument("--sandbox-network", default="none",
                    help="docker network for sandbox containers (default: none = no network; e.g. bridge to allow it)")
    ap.add_argument("--sandbox-memory", default="512m", help="memory limit per container (default 512m)")
    ap.add_argument("--sandbox-cpus", default="1", help="CPU limit per container (default 1)")
    ap.add_argument("--record", action="store_true",
                    help="save the model's responses so the run can be replayed (model_log.py)")
    ap.add_argument("--replay", metavar="RUN_ID",
                    help="replay a --record run's model responses instead of calling the API")
    ap.add_argument("--replay-latency", action="store_true",
                    help="with --replay, wait each call's recorded latency, so wall time is comparable to a real run")
    args = ap.parse_args()
    if args.record and args.replay:
        ap.error("--record and --replay can't be combined")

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
        runner = make_runner(args.sandbox, args.sandbox_image, scope=args.sandbox_scope, network=args.sandbox_network,
                             memory=args.sandbox_memory, cpus=args.sandbox_cpus) \
            if args.sandbox == "docker" else make_runner("none")
    except SandboxUnavailable as e:
        sys.exit(f"sandbox unavailable: {e}")
    if args.validate:
        sys.exit(0 if validate(tasks, runner) else 1)

    from model_log import RecordingClient, ReplayClient
    from tracing import build_manifest

    replay_dir = None
    if args.replay:
        replay_dir = RUNS_DIR / args.replay / "model_log"
        missing = [f"{t['id']}__r{i}" for i in range(args.repeat) for t in tasks
                   if not (replay_dir / f"{t['id']}__r{i}.jsonl").exists()]
        if missing:
            sys.exit(f"{args.replay} has no recorded responses for: {', '.join(missing)} (record with --record)")
        args.model = json.loads((RUNS_DIR / args.replay / "manifest.json").read_text())["model"]
    run_id = f"{datetime.now():%Y%m%d-%H%M%S}_{args.model}" + ("_noverify" if args.no_verify else "") \
        + ("_memory" if args.memory else "") + (f"_replay-{args.sandbox_scope}" if args.replay else "")
    run_dir = RUNS_DIR / run_id
    run_dir.mkdir(parents=True)
    manifest = build_manifest(run_id, args.model, args.max_steps, args.repeat, tasks, PROJECT_DIR)
    manifest["config"]["suite"] = args.suite
    manifest["config"]["verify"] = not args.no_verify
    manifest["config"]["memory"] = args.memory
    manifest["config"]["sandbox"] = runner.describe()
    manifest["config"]["replay_of"] = args.replay
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    if manifest["git"]["dirty"]:
        print("warning: uncommitted changes; this run is not reproducible from a commit")

    rows = []
    real_client = None
    if args.record:
        from llm_client import make_client
        real_client = make_client()
    eval_t0 = time.perf_counter()
    with (run_dir / "results.jsonl").open("w") as f:
        for i in range(args.repeat):
            for t in tasks:
                name = f"{t['id']}__r{i}"
                client = (ReplayClient(replay_dir / f"{name}.jsonl", latency=args.replay_latency) if replay_dir
                          else RecordingClient(real_client) if real_client else None)
                trace_path = run_dir / "traces" / f"{name}.jsonl"
                r = run_task(t, args.model, args.max_steps, client=client, trace_path=trace_path,
                             verify=not args.no_verify, run_id=run_id, trace_content=args.trace_content,
                             memory=args.memory, sandbox=runner)
                r["run_id"], r["repeat"] = run_id, i
                if real_client:
                    client.save(run_dir / "model_log" / f"{name}.jsonl")
                if replay_dir:
                    r["replay_unused"] = client.unused
                rows.append(r)
                f.write(json.dumps(r) + "\n")
                f.flush()
                print(f"{'PASS' if r['passed'] else 'FAIL'}  {t['id']:<24} {r['failure_type']:<12} "
                      f"tools={r['tool_calls']:<3} tokens={r['input_tokens'] + r['output_tokens']:<7,} "
                      f"${r['cost_usd']:.4f}")
    wall_s = time.perf_counter() - eval_t0
    summarize(rows)
    timing = timing_summary(rows, wall_s, runner)
    if replay_dir:
        diverged = [r["task"] for r in rows if r["replay_unused"] or "ReplayExhausted" in r["stop"]]
        timing["replay_diverged"] = diverged
        if diverged:
            print(f"replay diverged from the recording on: {', '.join(diverged)}")
    (run_dir / "timing.json").write_text(json.dumps(timing, indent=2) + "\n")
    print(f"\nrun saved to {run_dir}")
    print(f"next: python report.py {run_id}")


if __name__ == "__main__":
    main()
