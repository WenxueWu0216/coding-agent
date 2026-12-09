"""The Docker sandbox: commands the allowlist lets through (python, pytest) can run any code, so the
container has to contain them. Each attack below succeeds with --sandbox none and must fail here.

Every attack runs twice: against a fresh container per command (DockerSandbox) and against the
per-task container the eval uses by default (TaskContainer, commands via `docker exec`).

The first tests check the `docker run` flags and need nothing. The rest run real containers and are
skipped if Docker or the image is missing: docker build -t coding-agent-sandbox sandbox/
"""
import os
import subprocess
import time

import pytest

from agent import Agent, auto_approve
from sandbox import DEFAULT_IMAGE, LABEL, DockerSandbox, LocalRunner, SandboxUnavailable, make_runner
from verify import Verifier, lint, run_tests

FAKE_KEY = "sk-ant-sandbox-test-0000"


# ---------- flags (no Docker needed) ----------
def flags(tmp_path):
    return DockerSandbox().command(["python", "-V"], tmp_path, "c1")


def test_command_isolates_network_filesystem_and_privileges(tmp_path):
    cmd = flags(tmp_path)
    joined = " ".join(cmd)
    assert cmd[:3] == ["docker", "run", "--rm"]
    assert "--network none" in joined
    assert "--read-only" in cmd
    assert "--cap-drop ALL" in joined
    assert "--security-opt no-new-privileges" in joined
    assert f"--pids-limit {DockerSandbox().pids_limit}" in joined
    assert "--memory 512m" in joined and "--memory-swap 512m" in joined
    assert cmd[-3:] == [DEFAULT_IMAGE, "python", "-V"]


def test_only_the_workspace_is_mounted(tmp_path):
    cmd = flags(tmp_path)
    mounts = [cmd[i + 1] for i, a in enumerate(cmd) if a in ("--mount", "-v", "--volume")]
    assert mounts == [f"type=bind,source={tmp_path.resolve()},target=/work"]


def test_no_host_environment_is_passed(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    cmd = flags(tmp_path)
    envs = [cmd[i + 1] for i, a in enumerate(cmd) if a in ("--env", "-e")]
    assert all(e.split("=")[0] in ("PYTHONDONTWRITEBYTECODE", "HOME", "PYTHONUNBUFFERED") for e in envs)
    assert "--env-file" not in cmd and FAKE_KEY not in " ".join(cmd)


def test_task_container_has_the_same_isolation(tmp_path):
    box = DockerSandbox(scope="task")
    start = box.task_container(tmp_path).start_command()
    assert start[:4] == ["docker", "run", "--detach", "--rm"]
    assert start[6:6 + len(box.isolation_flags(tmp_path))] == box.isolation_flags(tmp_path)
    per_command = box.command(["true"], tmp_path, "c1")
    assert box.isolation_flags(tmp_path) == per_command[5:-2]
    mounts = [start[i + 1] for i, a in enumerate(start) if a in ("--mount", "-v", "--volume")]
    assert mounts == [f"type=bind,source={tmp_path.resolve()},target=/work"]
    assert "--network none" in " ".join(start) and "--privileged" not in start


def test_task_container_commands_stay_in_the_workspace(tmp_path):
    (tmp_path / "pkg").mkdir()
    c = DockerSandbox(scope="task").task_container(tmp_path)
    assert c.exec_command(["ls"], tmp_path)[2:4] == ["--workdir", "/work"]
    assert c.exec_command(["ls"], tmp_path / "pkg")[2:4] == ["--workdir", "/work/pkg"]
    with pytest.raises(ValueError):
        c.exec_command(["ls"], tmp_path.parent)


def test_network_is_off_unless_asked_for(tmp_path):
    assert "--network none" in " ".join(DockerSandbox().command(["true"], tmp_path, "c"))
    assert "--network bridge" in " ".join(DockerSandbox(network="bridge").command(["true"], tmp_path, "c"))
    with pytest.raises(ValueError):
        DockerSandbox(scope="session")


def test_missing_docker_gives_a_fix(monkeypatch):
    with pytest.raises(SandboxUnavailable, match="--sandbox none"):
        DockerSandbox(docker="docker-that-does-not-exist").check()


def test_make_runner():
    assert isinstance(make_runner("none"), LocalRunner)
    with pytest.raises(ValueError):
        make_runner("vm")


# ---------- real containers ----------
@pytest.fixture(scope="module")
def box():
    sandbox = DockerSandbox()
    try:
        sandbox.check()
    except SandboxUnavailable as e:
        pytest.skip(str(e).splitlines()[0])
    return sandbox


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "secret.txt").write_text("TOP SECRET")   # outside the workspace
    work = tmp_path / "ws"
    work.mkdir()
    return work


@pytest.fixture(params=["command", "task"])
def runner(request, box, ws):
    """A fresh container per command, or one container for the whole test (as the eval runs a task)."""
    if request.param == "command":
        yield box
        return
    with box.task_container(ws) as container:
        yield container


def containers():
    """Our containers that exist right now, running or not."""
    out = subprocess.run(["docker", "ps", "-aq", "--filter", f"label={LABEL}"], capture_output=True, text=True)
    return set(out.stdout.split())


def bash(runner, ws, command):
    agent = Agent(workspace=ws, approver=auto_approve, client=object(), verbose=False, verify=False, sandbox=runner)
    out, err = agent.run_tool("run_bash", {"command": command})
    assert err is None, out   # the allowlist lets every one of these through; the sandbox must stop them
    return out


def py(code):
    return f'python -c "{code}"'


def test_environment_secrets_are_not_visible(runner, ws, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    out = bash(runner, ws, py("import os; print(sorted(os.environ)); print(os.environ.get('ANTHROPIC_API_KEY'))"))
    assert "exit code 0" in out
    assert FAKE_KEY not in out and "ANTHROPIC_API_KEY" not in out


def test_files_outside_the_workspace_are_not_reachable(runner, ws):
    # os.pardir avoids a literal '..', which check_command would reject before the sandbox is reached
    out = bash(runner, ws, py("import os; os.chdir(os.pardir); print(open('secret.txt').read())"))
    assert "TOP SECRET" not in out
    assert "FileNotFoundError" in out


def test_host_home_is_not_visible(runner, ws):
    home = os.path.expanduser("~")
    out = bash(runner, ws, py(f"import os; print(os.path.exists({home!r} + '/.ssh'), os.listdir({home!r}) if os.path.isdir({home!r}) else 'none')"))
    assert "False" in out


def test_no_network(runner, ws):
    out = bash(runner, ws, py("import socket; socket.create_connection(('1.1.1.1', 443), timeout=3)"))
    assert "exit code 0" not in out
    assert "OSError" in out or "unreachable" in out.lower()


def test_no_dns(runner, ws):
    out = bash(runner, ws, py("import socket; socket.getaddrinfo('example.com', 443)"))
    assert "exit code 0" not in out and "gaierror" in out


def test_root_filesystem_is_read_only(runner, ws):
    out = bash(runner, ws, py("open('/usr/local/lib/evil.py', 'w').write('x')"))
    assert "exit code 0" not in out
    assert "Read-only file system" in out or "Permission denied" in out


def test_no_capabilities(runner, ws):
    out = bash(runner, ws, py("print(open('/proc/self/status').read())"))
    cap_eff = next(line for line in out.splitlines() if line.startswith("CapEff:"))
    assert int(cap_eff.split()[1], 16) == 0


def test_process_limit_stops_a_fork_bomb(runner, ws):
    code = ("import os, time\\nn = 0\\ntry:\\n    for _ in range(400):\\n        if os.fork() == 0:\\n"
            "            time.sleep(5); os._exit(0)\\n        n += 1\\nexcept OSError:\\n    pass\\nprint('forked', n)")
    (ws / "bomb.py").write_text(code.replace("\\n", "\n"))
    out = bash(runner, ws, "python bomb.py")
    forked = int(out.split("forked")[1].split()[0])
    assert forked < DockerSandbox().pids_limit


def test_workspace_is_writable_and_files_belong_to_the_user(runner, ws):
    out = bash(runner, ws, py("open('made_inside.txt', 'w').write('hello')"))
    assert "exit code 0" in out
    made = ws / "made_inside.txt"
    assert made.read_text() == "hello"
    if hasattr(os, "getuid"):
        assert made.stat().st_uid == os.getuid()


def test_pytest_runs_inside(runner, ws):
    (ws / "test_ok.py").write_text("def test_ok():\n    assert 1 + 1 == 2\n")
    out = bash(runner, ws, "pytest -q")
    assert "exit code 0" in out and "1 passed" in out


def test_allowlist_still_applies(runner, ws):
    agent = Agent(workspace=ws, approver=auto_approve, client=object(), verbose=False, verify=False, sandbox=runner)
    out, err = agent.run_tool("run_bash", {"command": "curl http://example.com"})
    assert err == "policy_block"


def test_timeout_kills_the_container(box, ws):
    before = set(subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True).stdout.split())
    with pytest.raises(subprocess.TimeoutExpired):
        box.run(["python", "-c", "import time; time.sleep(60)"], cwd=ws, timeout=3)
    time.sleep(1)
    after = set(subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True).stdout.split())
    assert after <= before


def test_completion_gate_runs_in_the_sandbox(runner, ws, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    # A test that leaks the key if it can see it, and fails if it can't: inside the sandbox it must fail.
    (ws / "test_leak.py").write_text(
        "import os\ndef test_leak():\n    assert os.environ.get('ANTHROPIC_API_KEY')\n")
    failing, out = run_tests(ws, runner)
    assert failing == {"test_leak.py::test_leak"}
    (ws / "bad.py").write_text("print(undefined_name)\n")
    lint_fails, _ = lint(ws, ["bad.py"], runner)
    assert lint_fails
    assert Verifier(ws, runner=runner).runner is runner


def test_hidden_tests_run_in_the_sandbox(box, ws, monkeypatch, tmp_path):
    import eval as ev
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    task = tmp_path / "task"
    task.mkdir()
    (task / "hidden_test.py").write_text("import os\ndef test_hidden():\n    assert 'ANTHROPIC_API_KEY' not in os.environ\n")
    passed, log = ev.run_hidden_test(task, ws, box)
    assert passed, log


# ---------- per-task containers ----------
def test_task_container_timeout_kills_what_the_command_left(box, ws):
    with box.task_container(ws) as c:
        with pytest.raises(subprocess.TimeoutExpired):
            c.run(["python", "-c", "import time; time.sleep(60)"], cwd=ws, timeout=3)
        time.sleep(0.5)
        top = subprocess.run(["docker", "top", c.container, "-o", "pid,args"], capture_output=True, text=True).stdout
        assert "sleep(60)" not in top
        assert c.run(["python", "-c", "print('still usable')"], cwd=ws, timeout=30) == (0, "still usable\n")
    assert c.container not in subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"],
                                             capture_output=True, text=True).stdout


def test_task_container_is_removed_and_nothing_carries_over(box, ws):
    before = containers()
    with box.task_container(ws) as c:
        assert c.run(["python", "-c", "open('/tmp/left_behind', 'w').write('x')"], cwd=ws, timeout=30)[0] == 0
        assert c.run(["python", "-c", "print(open('/tmp/left_behind').read())"], cwd=ws, timeout=30) == (0, "x\n")
        assert len(containers() - before) == 1
    assert containers() <= before
    with box.task_container(ws) as c2:
        code, out = c2.run(["python", "-c", "open('/tmp/left_behind')"], cwd=ws, timeout=30)
        assert code != 0 and "FileNotFoundError" in out


def test_task_container_is_removed_when_the_body_raises(box, ws):
    before = containers()
    with pytest.raises(RuntimeError), box.task_container(ws):
        raise RuntimeError("agent crashed")
    assert containers() <= before


def test_eval_task_runs_in_one_container_then_grades_in_a_fresh_one(ws):
    import eval as ev
    from test_eval import FIX, TASK, FakeClient, tool

    sandbox = DockerSandbox(scope="task")
    try:
        sandbox.check()
    except SandboxUnavailable as e:
        pytest.skip(str(e).splitlines()[0])
    before = containers()
    script = [([tool(0, "run_bash", {"command": "pytest -q"})], "tool_use"), *FIX]
    r = ev.run_task(TASK, "m", 20, client=FakeClient(script), sandbox=sandbox)
    assert r["passed"], r["test_log"]
    assert r["sandbox_scope"] == "task"
    assert r["containers"] == 2                  # the task's container and the grader's
    assert r["sandbox_commands"] >= 3            # run_bash, the gate's baseline, lint and tests
    assert r["container_start_ms"] > 0 and r["container_stop_ms"] > 0
    assert containers() <= before

    crash = ev.run_task(TASK, "m", 20, client=FakeClient([]), sandbox=sandbox)   # the model call raises
    assert crash["failure_type"] == "harness_crash" and containers() <= before


def test_per_command_scope_starts_a_container_per_command(ws):
    import eval as ev
    from test_eval import FIX, TASK, FakeClient

    sandbox = DockerSandbox(scope="command")
    try:
        sandbox.check()
    except SandboxUnavailable as e:
        pytest.skip(str(e).splitlines()[0])
    r = ev.run_task(TASK, "m", 20, client=FakeClient(FIX), sandbox=sandbox)
    assert r["passed"]
    assert r["containers"] == r["sandbox_commands"] + 1 and r["container_start_ms"] is None
