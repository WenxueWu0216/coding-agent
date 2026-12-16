"""Ablation runs: interleaved schedule, per-config feature flags, resume and the cost cap. No API key needed."""
import json
from types import SimpleNamespace as NS

import eval as ev
from sandbox import LocalRunner


def text(t):
    return NS(type="text", text=t)


class Recorder:
    """A fake model that finishes at once, and records which tools and system prompt each config sent."""

    def __init__(self, log, cfg):
        self.log, self.cfg, self.messages = log, cfg, self

    def create(self, **kw):
        self.log.append((self.cfg, [t["name"] for t in kw.get("tools", [])], kw["system"]))
        return NS(content=[text("done")], stop_reason="end_turn", model="m-served",
                  usage=NS(input_tokens=1000, output_tokens=100))


TASKS = ev.load_tasks(["01_last_n", "05_fizzbuzz"])


def test_schedule_runs_every_config_once_per_task_and_repeat():
    jobs = ev.schedule(TASKS, list(ev.CONFIGS), repeat=3, order_seed=0)
    keys = [(i, t["id"], c) for i, t, c in jobs]
    assert len(keys) == len(set(keys)) == 3 * len(TASKS) * 4
    for k in range(0, len(jobs), 4):   # the 4 configs of one (repeat, task) run back to back
        block = jobs[k:k + 4]
        assert len({(i, t["id"]) for i, t, _ in block}) == 1 and {c for *_, c in block} == set(ev.CONFIGS)


def test_schedule_order_is_seeded_and_varies():
    a = [c for *_, c in ev.schedule(TASKS, list(ev.CONFIGS), 3, order_seed=0)]
    assert a == [c for *_, c in ev.schedule(TASKS, list(ev.CONFIGS), 3, order_seed=0)]
    assert a != [c for *_, c in ev.schedule(TASKS, list(ev.CONFIGS), 3, order_seed=1)]
    firsts = {a[k] for k in range(0, len(a), 4)}
    assert len(firsts) > 1   # no config always goes first


def test_schedule_of_one_task_does_not_depend_on_the_others():
    alone = [c for *_, c in ev.schedule(TASKS[:1], list(ev.CONFIGS), 1, 0)]
    together = [c for _, t, c in ev.schedule(TASKS, list(ev.CONFIGS), 1, 0) if t["id"] == TASKS[0]["id"]]
    assert alone == together


def run(tmp_path, jobs, log, **kw):
    return ev.run_jobs(jobs, tmp_path, "rid", "claude-haiku-5-5", 5, LocalRunner(),
                       client_factory=lambda t, cfg: Recorder(log, cfg), **kw)


def test_each_config_switches_exactly_its_features(tmp_path):
    log = []
    rows = run(tmp_path, ev.schedule(TASKS[:1], list(ev.CONFIGS), 1, 0), log)
    by_cfg = {r["config"]: r for r in rows}
    for name, flags in ev.CONFIGS.items():
        assert by_cfg[name]["verify"] == flags["verify"] and by_cfg[name]["memory"] == flags["memory"]
        tools = next(t for c, t, _ in log if c == name and t)
        assert ("memory_search" in tools) == flags["memory"]
        assert by_cfg[name]["served_models"] == {"m-served": 1}
    # memory on adds one proposal call per run; it is counted in the run's tokens and cost
    assert by_cfg["full"]["input_tokens"] > by_cfg["no_memory"]["input_tokens"]
    assert (tmp_path / "traces" / f"{TASKS[0]['id']}__full__r0.jsonl").exists()
    saved = [json.loads(l) for l in (tmp_path / "results.jsonl").read_text().splitlines()]
    assert [r["config"] for r in saved] == [r["config"] for r in rows]


def test_resume_skips_done_runs(tmp_path):
    jobs = ev.schedule(TASKS, ["full", "none"], 1, 0)
    first = run(tmp_path, jobs[:2], [])
    done = {(r["repeat"], r["task"], r["config"]) for r in first}
    log = []
    rest = run(tmp_path, jobs, log, done=done)
    assert len(first) + len(rest) == len(jobs)
    assert not done & {(r["repeat"], r["task"], r["config"]) for r in rest}
    assert len((tmp_path / "results.jsonl").read_text().splitlines()) == len(jobs)


def test_cost_cap_stops_the_run(tmp_path, capsys):
    jobs = ev.schedule(TASKS, ["none"], 1, 0)
    rows = run(tmp_path, jobs, [], max_cost_usd=1e-9)
    assert len(rows) == 1   # checked after each run: the first one runs, then the cap stops it
    assert "--resume rid" in capsys.readouterr().out


def test_manifest_mismatch():
    m = {"model": "m", "prompt_version": "p", "tools_version": "t", "taskset_version": "s",
         "config": {"configs": {"full": {}}}, "git": {"commit": "abc"}}
    assert ev.manifest_mismatch(m, json.loads(json.dumps(m))) == ""
    assert ev.manifest_mismatch(m, {**m, "model": "other"}) == "model"
    assert ev.manifest_mismatch(m, {**m, "git": {"commit": "def"}}) == "git commit"


class Models:
    """client.models.retrieve that raises the given SDK error class, or returns when exc is None."""

    def __init__(self, exc=None):
        self.exc, self.models = exc, self

    def retrieve(self, model):
        if self.exc:
            raise self.exc.__new__(self.exc)   # skip the SDK constructor, which differs across versions
        return NS(id=model)


def test_preflight_explains_key_and_model_problems():
    import anthropic
    assert ev.preflight("claude-haiku-5-5", Models()) == ""
    assert "401" in ev.preflight("m", Models(anthropic.AuthenticationError))
    assert "403" in ev.preflight("m", Models(anthropic.PermissionDeniedError))
    assert "unknown model id: m" == ev.preflight("m", Models(anthropic.NotFoundError))


class Rejecting:
    """Every call fails the way an invalid key does."""

    def __init__(self):
        self.messages = self

    def create(self, **kw):
        import anthropic
        raise anthropic.AuthenticationError.__new__(anthropic.AuthenticationError)


def test_auth_error_stops_the_run_and_is_not_recorded(tmp_path, capsys):
    jobs = ev.schedule(TASKS, list(ev.CONFIGS), 1, 0)
    rows = ev.run_jobs(jobs, tmp_path, "rid", "claude-haiku-5-5", 5, LocalRunner(),
                       client_factory=lambda t, cfg: Rejecting())
    assert rows == [] and (tmp_path / "results.jsonl").read_text() == ""   # --resume will run it again
    out = capsys.readouterr().out
    assert "api_error: AuthenticationError" in out and "--resume rid" in out
