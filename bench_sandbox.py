"""Measure what the Docker sandbox costs per command and per task, with the real sandbox classes.

    python bench_sandbox.py [--n 30] [--commands 5]
    python bench_sandbox.py --eval [--rounds 3]

Prints and returns (with --json) four timings, each over --n runs with no model involved:

- per-command container: `docker run --rm ... true` with every isolation flag, i.e. create, start, run,
  stop and remove one container. With --sandbox-scope command, every agent command pays this.
- task container start: `docker run --detach ...` until the container is running.
- exec: `docker exec <task container> true`, what each command pays with --sandbox-scope task.
- teardown: `docker rm --force` of a task container.

It then simulates one task of --commands commands both ways (start to teardown) so the two scopes can be
compared on equal work. Runs alternate between the two scopes so drift in the machine affects both equally.

--eval instead runs the whole eval suite (core + hard, 32 tasks) through eval.run_task in each scope, with
the oracle agent from test_eval.py in place of the model: it applies each task's reference fix, so there are
no API calls and every pass does the same work. The completion gate (baseline tests, lint, tests) and the
hidden tests run for real. A real agent also runs commands of its own (pytest, ls, ...), so it starts more
containers per task than the oracle and gains more from the task scope.
"""
import argparse
import json
import tempfile
import time
from statistics import median

from sandbox import DEFAULT_IMAGE, DockerSandbox


def stats(ms):
    s = sorted(ms)
    return {"median": round(median(s), 1), "p95": round(s[min(len(s) - 1, round(0.95 * (len(s) - 1)))], 1),
            "min": round(s[0], 1), "max": round(s[-1], 1), "n": len(s)}


def timed(fn):
    t0 = time.perf_counter()
    fn()
    return (time.perf_counter() - t0) * 1000


def bench_eval(rounds):
    """Total wall time of the core + hard suite per scope, oracle agent, scopes alternating each round."""
    import eval as ev
    from test_eval import OracleClient

    tasks = ev.load_tasks()
    scopes = {"command": DockerSandbox(scope="command"), "task": DockerSandbox(scope="task")}
    scopes["command"].check()
    results = {name: [] for name in scopes}
    for r in range(rounds):
        for name in (("command", "task") if r % 2 == 0 else ("task", "command")):
            t0 = time.perf_counter()
            rows = [ev.run_task(t, "oracle", 20, client=OracleClient(t), sandbox=scopes[name]) for t in tasks]
            wall = time.perf_counter() - t0
            assert all(row["passed"] for row in rows), [row["task"] for row in rows if not row["passed"]]
            starts = [row["container_start_ms"] for row in rows if row["container_start_ms"] is not None]
            results[name].append({
                "wall_s": round(wall, 2), "tasks": len(rows),
                "containers": sum(row["containers"] for row in rows),
                "commands": sum(row["sandbox_commands"] for row in rows),
                "command_s": round(sum(row["sandbox_command_ms"] for row in rows) / 1000, 2),
                "grade_s": round(sum(row["grade_ms"] for row in rows) / 1000, 2),
                "container_start_ms": stats(starts) if starts else None,
            })
            print(f"round {r + 1} scope={name:<8} {results[name][-1]}", flush=True)
    summary = {name: {"wall_s_median": round(median(x["wall_s"] for x in runs), 2), "runs": runs}
               for name, runs in results.items()}
    print(f"\n{len(tasks)}-task suite, oracle agent, {rounds} rounds: median wall time "
          f"{summary['command']['wall_s_median']} s with a container per command, "
          f"{summary['task']['wall_s_median']} s with a container per task")
    return summary


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--n", type=int, default=30, help="repetitions of each measurement")
    ap.add_argument("--commands", type=int, default=5, help="commands in the simulated task")
    ap.add_argument("--image", default=DEFAULT_IMAGE)
    ap.add_argument("--json", action="store_true", help="print the results as JSON")
    ap.add_argument("--eval", action="store_true", help="time the whole eval suite per scope (oracle agent, no API)")
    ap.add_argument("--rounds", type=int, default=3, help="--eval: passes over the suite per scope")
    args = ap.parse_args()
    if args.eval:
        out = bench_eval(args.rounds)
        if args.json:
            print(json.dumps(out, indent=2))
        return out

    box = DockerSandbox(image=args.image)
    box.check()
    cmd = ["true"]
    per_command, start, execs, stop, task_cmd_scope, task_task_scope = [], [], [], [], [], []
    with tempfile.TemporaryDirectory() as ws:
        box.run(cmd, ws, 60)   # warm-up: first container start pays one-time costs
        for _ in range(args.n):
            per_command.append(timed(lambda: box.run(cmd, ws, 60)))
            c = box.task_container(ws)
            start.append(timed(c.start))
            execs.append(timed(lambda: c.run(cmd, ws, 60)))
            stop.append(timed(c.stop))

            task_cmd_scope.append(timed(lambda: [box.run(cmd, ws, 60) for _ in range(args.commands)]))

            def task_scope():
                with box.task_container(ws) as t:
                    for _ in range(args.commands):
                        t.run(cmd, ws, 60)
            task_task_scope.append(timed(task_scope))

    out = {
        "per_command_container_ms": stats(per_command),
        "task_container_start_ms": stats(start),
        "exec_ms": stats(execs),
        "task_container_teardown_ms": stats(stop),
        f"task_of_{args.commands}_commands_ms": {"scope_command": stats(task_cmd_scope),
                                                 "scope_task": stats(task_task_scope)},
    }
    if args.json:
        print(json.dumps(out, indent=2))
        return out
    print(f"{'measurement':<42}{'median':>9}{'p95':>9}   (ms, n={args.n})")
    rows = [("per-command container (docker run --rm)", out["per_command_container_ms"]),
            ("task container start (docker run -d)", out["task_container_start_ms"]),
            ("command in task container (docker exec)", out["exec_ms"]),
            ("task container teardown (docker rm -f)", out["task_container_teardown_ms"]),
            (f"{args.commands}-command task, container per command", out[f"task_of_{args.commands}_commands_ms"]["scope_command"]),
            (f"{args.commands}-command task, container per task", out[f"task_of_{args.commands}_commands_ms"]["scope_task"])]
    for name, s in rows:
        print(f"{name:<42}{s['median']:>9.1f}{s['p95']:>9.1f}")
    return out


if __name__ == "__main__":
    main()
