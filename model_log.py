"""Record a run's model responses, then replay them without calling the API.

eval.py --record saves every response the model gave, with its latency, to
evals/runs/<run_id>/model_log/<task>__r<i>.jsonl. eval.py --replay <run_id> feeds those responses back in
order instead of calling the model, so the agent makes the same tool calls and edits, and only the harness
(sandbox, completion gate, hidden tests) does real work. That makes harness changes comparable on identical
work at no API cost; with --replay-latency it also waits the recorded model latency, so total wall time
matches a real run.

Replay assumes the harness answers the same way it did when recording. If it doesn't (say the completion
gate now finds a failure and asks the model again), the run diverges: it either runs out of responses
(ReplayExhausted, recorded as a harness crash) or finishes with responses left over (replay_unused > 0).
Both are reported, so a diverged task is never mistaken for a like-for-like comparison.
"""
import json
import time
from pathlib import Path


class ReplayExhausted(Exception):
    pass


class RecordingClient:
    """Wraps a real client; `messages.create` passes through and is recorded."""

    def __init__(self, client):
        self._client = client
        self.messages = self
        self.calls = []

    def create(self, **kwargs):
        t0 = time.perf_counter()
        response = self._client.messages.create(**kwargs)
        self.calls.append({"latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                           "response": response.model_dump(mode="json")})
        return response

    def save(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(c) + "\n" for c in self.calls))


class ReplayClient:
    """Returns recorded responses in order. With latency=True, waits as long as the real call took."""

    def __init__(self, path, latency=False):
        self.path = Path(path)
        self.calls = [json.loads(line) for line in self.path.read_text().splitlines() if line.strip()]
        self.latency = latency
        self.messages = self
        self.used = 0

    def create(self, **kwargs):
        import anthropic

        if self.used >= len(self.calls):
            raise ReplayExhausted(f"replay diverged: the agent asked for response {self.used + 1}, "
                                  f"but {self.path.name} has {len(self.calls)}")
        call = self.calls[self.used]
        self.used += 1
        if self.latency:
            time.sleep(call["latency_ms"] / 1000)
        return anthropic.types.Message.model_validate(call["response"])

    @property
    def unused(self):
        return len(self.calls) - self.used
