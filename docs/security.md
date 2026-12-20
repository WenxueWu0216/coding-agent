# Security model

The threat model assumes the model can be manipulated by prompt injection inside files it reads, so defenses are enforced in code rather than in the prompt.

- **Path sandbox:** every path is resolved (including symlinks) and must stay inside the workspace. This blocks `../` traversal, absolute paths, and symlink escapes.
- **Command allowlist:** commands are parsed with `shlex` and executed without a shell, so `;`, `&&`, and `|` cannot chain extra commands.
- **Docker sandbox:** every command, the completion gate's lint and test runs, and the eval's hidden tests run in a fresh container (`sandbox.py`). This matters because `python` and `pytest` are on the allowlist and can run arbitrary code, which the allowlist cannot inspect. The kernel enforces the container's limits whatever that code does:

  | Flag | Effect |
  |---|---|
  | `--mount` of the workspace only, at `/work` | The rest of your disk (home folder, `~/.ssh`, other projects) doesn't exist inside |
  | `--network none` | No network and no DNS, so nothing can be sent out |
  | no `--env` from the host | API keys and other environment variables aren't visible; only `PYTHONDONTWRITEBYTECODE`, `HOME=/tmp` and `PYTHONUNBUFFERED` are set |
  | `--read-only` + `--tmpfs /tmp` | Nothing outside the workspace can be written, except a 64 MB scratch `/tmp` |
  | `--cap-drop ALL`, `no-new-privileges` | No Linux capabilities, and setuid binaries can't raise privileges |
  | `--user <your uid>:<your gid>` | Files the agent creates belong to you |
  | `--memory 512m`, `--cpus 1`, `--pids-limit 128` | Runaway memory, CPU and fork bombs are capped |
  | `--rm`, killed on timeout | Each command gets a clean container; a timed-out command's container is removed, not left running |

  Build the image once with `docker build -t coding-agent-sandbox sandbox/`. `--sandbox docker` is the default for `cli.py` and `eval.py`. If Docker or the image is missing they stop and say how to fix it, rather than silently running unsandboxed. `--sandbox none` runs commands directly on the machine, as before. The eval records the sandbox in the run manifest and on `run_start`.

  **One container per eval task.** `cli.py` starts a container per command. `eval.py` (`--sandbox-scope task`, the default) starts one container per task instead (`TaskContainer` in `sandbox.py`), with the same flags as above. Every command of that task, the agent's and the completion gate's, runs in it through `docker exec`, and it is removed with `docker rm --force` when the task ends, also when the agent crashes. Then the hidden test runs in a separate fresh container, so nothing the agent left running or wrote to `/tmp` can affect grading. The only host mount is the task's temporary workspace, which is read-write, and the root filesystem is read-only. There is no network unless `--sandbox-network` names a Docker network (for example `bridge`). Limits are `--sandbox-memory` (512m) and `--sandbox-cpus` (1), plus 128 processes, and they apply to the whole task. Within a task, commands share `/tmp` and any process a command leaves running. A command that times out has everything it left behind killed, and the container stays usable. `--sandbox-scope command` keeps one container per command.
- **Human approval:** every write and command needs confirmation, defaulting to deny.
- **Limits:** step cap and command timeouts prevent runaway loops.
- **Tests:** 19 attack-case tests in `test_safety.py` cover traversal, symlink escape, destructive commands, network access, and privilege escalation. `test_sandbox.py` runs the attacks that get past the allowlist (all through `python -c`) in a real container: reading `ANTHROPIC_API_KEY`, reading a file next to the workspace, listing the home folder, opening a socket, resolving DNS, writing to `/usr`, holding capabilities, and a project test and a hidden test that can only see the key outside the sandbox. Each of these 9 was checked to succeed when run with `--sandbox none` and is stopped by the container. Two more check a fork bomb (capped by `--pids-limit`) and that a timed-out command leaves no container running. Every attack runs twice, once with a container per command and once inside a per-task container. Further tests check that a task container has exactly the per-command flags, that it is removed after the task (also on a crash), that `/tmp` doesn't carry over to the next task, that a timeout kills the leftover process, and that an eval task uses 2 containers (its own and the grader's). The Docker tests are skipped if Docker or the image isn't available.

**What the sandbox does not cover.** The workspace itself is mounted read-write, because the agent has to edit it. Code in the container can change or delete any file in the project; `/undo` checkpoints, the completion gate's rollback and the approval prompt are the protection there. Containers share the host kernel, so a kernel exploit could escape one; gVisor or a microVM (Firecracker) would be the next step. The image only has Python, pytest and Ruff: a project with its own dependencies needs a derived image (`--sandbox-image`). Each container start costs over 0.1 s, so the eval starts one per task (see [Sandbox cost](#sandbox-cost-per-command-vs-per-task-containers)). Validating all 37 eval tasks took 38 s in the sandbox vs 22 s without.

## Sandbox cost: per-command vs per-task containers
Measured with `bench_sandbox.py` on a 4-vCPU Linux VM, Docker 29.9.3 (overlayfs, runc, cgroup v1), image `coding-agent-sandbox`, all isolation flags on.

| Operation (n=30) | Median | p95 |
|---|---|---|
| Container per command: `docker run --rm ... true` (create, start, run, remove) | 170.9 ms | 254.9 ms |
| Task container start: `docker run --detach` until it is running | 139.2 ms | 163.5 ms |
| Command in a task container: `docker exec ... true` | 77.4 ms | 90.5 ms |
| Task container teardown: `docker rm --force` | 60.8 ms | 75.6 ms |
| 5-command task, container per command | 836.9 ms | 977.9 ms |
| 5-command task, container per task (start + 5 execs + teardown) | 577.4 ms | 655.9 ms |

The per-task container starts in about the same time as any other container. What changes is how many containers start: one per task plus the grader, instead of one per command plus the grader. A command then costs about 77 ms of Docker overhead instead of 171 ms. Start and teardown add about 200 ms per task, so the per-task container comes out ahead once a task runs 3 or more commands.

Whole eval suite (core + hard, 32 tasks), `python bench_sandbox.py --eval`. To keep the work identical with no API calls, the model is replaced by the oracle agent, which applies each task's reference fix. The completion gate and the hidden tests run for real. 3 rounds per scope, alternating:

| | Container per command (before) | Container per task (after) |
|---|---|---|
| Eval wall time, median of 3 | 43.45 s (42.51, 43.63, 43.45) | 41.83 s (42.11, 41.83, 41.00) |
| Containers started | 128 | 64 |
| Time in sandboxed agent/gate commands (96 commands) | 30.71 s | 22.44 s |
| Task container start, median / p95 (per round) | n/a | 130.9 / 169.1, 125.0 / 141.9, 128.8 / 148.6 ms |

The oracle runs only 3 commands per task: the gate's baseline tests, lint, and tests. Per-task containers cut command time by 8.3 s, but start and teardown add back about 6 s, so the suite is only 1.6 s (4%) faster. A real agent also runs its own commands, so it would gain more. An eval run records the same numbers (`containers`, `sandbox_commands`, `sandbox_command_ms`, `container_start_ms`, `container_stop_ms`, `grade_ms`, `task_wall_ms` per row, and `timing.json` per run). With `--record`, it also saves the model's responses. `--replay RUN_ID --sandbox-scope command|task` (optionally `--replay-latency`) replays the identical agent work through either scope at no API cost, and it flags any task whose replay diverged (`model_log.py`). **Not yet measured:** a real-model run compared this way. The API key available when this was built was rejected (401), so no model run was made.
