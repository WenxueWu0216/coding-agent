"""Where the agent's commands run.

Everything that executes code the agent wrote goes through a runner: `run_bash`, the completion
gate's lint and test runs (verify.py), and the eval's hidden tests (eval.py).

- `LocalRunner` (`--sandbox none`) runs commands directly on this machine, as before. The command
  allowlist and approval gate still apply, but `python` and `pytest` can run arbitrary code, which can
  read environment variables (API keys), files outside the workspace, and the network.
- `DockerSandbox` (`--sandbox docker`) runs each command in a fresh, throwaway container that sees
  only the workspace (mounted at /work), has no network, a read-only root filesystem, no Linux
  capabilities, no environment variables from the host, and capped memory, CPU and process count.
  The kernel enforces these limits, so they hold whatever code runs inside.
- `TaskContainer` (the eval's default, `--sandbox-scope task`) applies the same isolation to one
  container per eval task: it is started once when the task starts, every command of that task runs in
  it with `docker exec`, and it is removed when the task ends. Commands of one task share its /tmp and
  any process they leave running; nothing carries over to the next task. Starting a container is the
  expensive part of a command (see bench_sandbox.py), so this pays it once per task instead of once per
  command.

The container still has read-write access to the workspace: the agent has to be able to change
project files. /undo checkpoints, the completion gate's rollback and the approval gate cover that.
"""
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

DEFAULT_IMAGE = "coding-agent-sandbox"
WORKDIR = "/work"
# Only these reach the container. Nothing else from the host environment is passed in.
CONTAINER_ENV = {"PYTHONDONTWRITEBYTECODE": "1", "HOME": "/tmp", "PYTHONUNBUFFERED": "1"}
DOCKER_ERROR = 125   # `docker run` exit code when the container could not be started
LABEL = "coding-agent.sandbox"   # on every container we start, so leftovers are easy to find and remove
# PID 1 of a task container: waits forever and, by ignoring SIGCHLD, lets the kernel reap any process
# a command orphaned. Signals sent from inside the container can't kill it (it is the namespace's init).
KEEPALIVE = ["python", "-c", "import signal\nsignal.signal(signal.SIGCHLD, signal.SIG_IGN)\nwhile True: signal.pause()"]
# Kills every process in the container except PID 1 and itself: what a timed-out command left behind.
KILL_ALL = ["python", "-c", "import os, signal\ntry: os.kill(-1, signal.SIGKILL)\nexcept ProcessLookupError: pass"]


class SandboxUnavailable(Exception):
    pass


class LocalRunner:
    """Runs commands on the host (no isolation)."""
    name = "none"

    def python(self):
        return [sys.executable]

    def ruff(self):
        if shutil.which("ruff"):
            return ["ruff"]
        try:
            import ruff  # noqa: F401
            return [sys.executable, "-m", "ruff"]
        except ImportError:
            return None

    def describe(self):
        return {"sandbox": self.name}

    def run(self, args, cwd, timeout):
        """Returns (exit code, stdout + stderr). Raises subprocess.TimeoutExpired."""
        r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        return r.returncode, r.stdout + r.stderr


def _ms(t0):
    return round((time.perf_counter() - t0) * 1000, 1)


class DockerSandbox:
    """Runs each command in a new container: docker run --rm ... <image> <args>.

    With scope="task", the eval instead runs each task in its own TaskContainer (see task_container);
    this object then only runs one-off commands, such as the hidden tests, each in a fresh container."""
    name = "docker"

    def __init__(self, image=DEFAULT_IMAGE, memory="512m", cpus="1", pids_limit=128, tmp_size="64m",
                 docker="docker", network="none", scope="command"):
        if scope not in ("command", "task"):
            raise ValueError(f"unknown sandbox scope {scope!r}")
        self.image = image
        self.memory = memory
        self.cpus = cpus
        self.pids_limit = pids_limit
        self.tmp_size = tmp_size
        self.docker = docker
        self.network = network   # "none" (default): no network at all; anything else is a docker network name
        self.scope = scope
        self.stats = new_stats()

    def python(self):
        return ["python"]

    def ruff(self):
        return ["python", "-m", "ruff"]   # installed in the image (sandbox/Dockerfile)

    def describe(self):
        return {"sandbox": self.name, "scope": self.scope, "image": self.image, "network": self.network,
                "memory": self.memory, "cpus": self.cpus, "pids_limit": self.pids_limit}

    def isolation_flags(self, workspace):
        """Every flag that confines a container. Shared by per-command and per-task containers."""
        workspace = Path(workspace).resolve()
        user = f"{os.getuid()}:{os.getgid()}" if hasattr(os, "getuid") else None
        cmd = [
            "--label", LABEL,
            "--network", self.network,                            # "none": no network at all
            "--read-only",                                        # root filesystem is read-only...
            "--tmpfs", f"/tmp:rw,nosuid,size={self.tmp_size}",    # ...except a small scratch /tmp
            "--mount", f"type=bind,source={workspace},target={WORKDIR}",   # the workspace, and nothing else
            "--workdir", WORKDIR,
            "--cap-drop", "ALL",                                  # no Linux capabilities
            "--security-opt", "no-new-privileges",                # setuid binaries can't raise privileges
            "--memory", self.memory, "--memory-swap", self.memory,
            "--cpus", self.cpus,
            "--pids-limit", str(self.pids_limit),                 # stops fork bombs
        ]
        if user:
            cmd += ["--user", user]   # files the agent creates are owned by you, not root
        for k, v in CONTAINER_ENV.items():
            cmd += ["--env", f"{k}={v}"]
        return cmd

    def command(self, args, cwd, name):
        """The full `docker run` argument list. Kept separate so tests can check every flag."""
        return [self.docker, "run", "--rm", "--name", name, *self.isolation_flags(cwd), self.image, *args]

    def run(self, args, cwd, timeout):
        """Returns (exit code, stdout + stderr). Raises subprocess.TimeoutExpired, after killing the
        container: killing only the docker CLI would leave the container running."""
        name = f"coding-agent-{uuid.uuid4().hex[:12]}"
        t0 = time.perf_counter()
        try:
            r = subprocess.run(self.command(args, cwd, name), capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            subprocess.run([self.docker, "rm", "-f", name], capture_output=True, timeout=30)
            raise
        finally:
            self.stats["containers"] += 1
            self.stats["commands"] += 1
            self.stats["command_ms"] += _ms(t0)
        out = r.stdout + r.stderr
        if r.returncode == DOCKER_ERROR and "docker" in r.stderr.lower():
            out += "\n[sandbox error: the container could not be started; see the message above]"
        return r.returncode, out

    def task_container(self, workspace):
        """A TaskContainer for one eval task, with this sandbox's image and limits. Use it as a context
        manager: the container starts on entry and is removed on exit, also on errors."""
        return TaskContainer(self, workspace)

    def check(self):
        """Raise SandboxUnavailable with a fix if Docker or the image is missing."""
        if not shutil.which(self.docker):
            raise SandboxUnavailable("Docker is not installed. Install it, or run with --sandbox none "
                                     "(commands then run directly on this machine).")
        try:
            info = subprocess.run([self.docker, "info", "--format", "{{.ServerVersion}}"],
                                  capture_output=True, text=True, timeout=20)
        except subprocess.TimeoutExpired:
            raise SandboxUnavailable("Docker did not respond to `docker info`.")
        if info.returncode != 0:
            raise SandboxUnavailable("The Docker daemon is not running. Start Docker, or run with --sandbox none.\n"
                                     + info.stderr.strip()[-300:])
        image = subprocess.run([self.docker, "image", "inspect", self.image], capture_output=True, timeout=20)
        if image.returncode != 0:
            raise SandboxUnavailable(f"Sandbox image '{self.image}' not found. Build it once with:\n"
                                     f"  docker build -t {self.image} sandbox/")


def new_stats():
    """Counters every Docker runner keeps; eval.py reads them to report where sandbox time went."""
    return {"containers": 0, "commands": 0, "command_ms": 0.0, "start_ms": 0.0, "stop_ms": 0.0}


class TaskContainer:
    """One container for one eval task: started on entry, `docker exec` per command, removed on exit.

    Same isolation as a per-command container (DockerSandbox.isolation_flags): only the workspace is
    mounted, no network unless one was asked for, read-only root, no capabilities, no host environment,
    memory/CPU/process limits. The limits apply to the whole task, not to each command."""
    name = "docker"

    def __init__(self, sandbox, workspace):
        self.sandbox = sandbox
        self.docker = sandbox.docker
        self.workspace = Path(workspace).resolve()
        self.container = f"coding-agent-task-{uuid.uuid4().hex[:12]}"
        self.started = False
        self.stats = new_stats()

    # the agent and the verifier ask the runner which interpreter and linter to call
    def python(self):
        return self.sandbox.python()

    def ruff(self):
        return self.sandbox.ruff()

    def describe(self):
        return self.sandbox.describe()

    def start_command(self):
        return [self.docker, "run", "--detach", "--rm", "--name", self.container,
                *self.sandbox.isolation_flags(self.workspace), self.sandbox.image, *KEEPALIVE]

    def start(self):
        t0 = time.perf_counter()
        r = subprocess.run(self.start_command(), capture_output=True, text=True, timeout=120)
        self.stats["start_ms"] = _ms(t0)
        self.stats["containers"] = 1
        if r.returncode != 0:
            self.stop()   # a half-created container would otherwise stay behind
            raise SandboxUnavailable(f"could not start the task container: {r.stderr.strip()[-500:]}")
        self.started = True
        return self

    def stop(self):
        """Remove the container and everything still running in it. Safe to call twice."""
        t0 = time.perf_counter()
        subprocess.run([self.docker, "rm", "--force", self.container], capture_output=True, timeout=60)
        self.stats["stop_ms"] = _ms(t0)
        self.started = False

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
        return False

    def exec_command(self, args, cwd):
        cwd = Path(cwd).resolve()
        if cwd != self.workspace and self.workspace not in cwd.parents:
            raise ValueError(f"{cwd} is outside the task workspace")
        workdir = WORKDIR + ("" if cwd == self.workspace else "/" + cwd.relative_to(self.workspace).as_posix())
        return [self.docker, "exec", "--workdir", workdir, self.container, *args]

    def run(self, args, cwd, timeout):
        """Returns (exit code, stdout + stderr). Raises subprocess.TimeoutExpired, after killing what the
        command left running: killing the docker CLI does not stop the process inside the container."""
        if not self.started:
            raise SandboxUnavailable("the task container is not running")
        t0 = time.perf_counter()
        try:
            r = subprocess.run(self.exec_command(args, cwd), capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            subprocess.run([self.docker, "exec", self.container, *KILL_ALL], capture_output=True, timeout=30)
            raise
        finally:
            self.stats["commands"] += 1
            self.stats["command_ms"] += _ms(t0)
        out = r.stdout + r.stderr
        if r.returncode in (DOCKER_ERROR, 126, 127) and "oci runtime" in out.lower():
            out += "\n[sandbox error: the command could not be started in the task container]"
        return r.returncode, out


def make_runner(kind, image=DEFAULT_IMAGE, **docker_options):
    """`kind` is 'docker' or 'none'. A Docker sandbox is checked before it is returned. docker_options
    (network, memory, cpus, pids_limit, scope) go to DockerSandbox."""
    if kind == "none":
        return LocalRunner()
    if kind == "docker":
        box = DockerSandbox(image=image, **docker_options)
        box.check()
        return box
    raise ValueError(f"unknown sandbox {kind!r}")
