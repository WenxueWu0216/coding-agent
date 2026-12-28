# Saved runs for the CI regression gate

On every push, CI compares two eval runs committed here and fails if any task's pass rate dropped:

```bash
python report.py evals/ci_runs/baseline evals/ci_runs/candidate --fail-on-regression
```

CI does not call the model. It only compares saved results, so a change to the agent is checked once you run the eval and commit the new run. While neither directory exists, the gate is skipped with a notice; if only one exists, it fails.

**Save a run.** `evals/runs/` is git-ignored, so copy the two files the report needs (use `baseline` instead of `candidate` for the first run):

```bash
python eval.py --repeat 3 --model claude-haiku-5-5
mkdir -p evals/ci_runs/candidate
cp evals/runs/RUN_ID/{manifest.json,results.jsonl} evals/ci_runs/candidate/
```

**Accept a new result**, whether an improvement or a known trade-off, by copying the candidate's two files over the baseline's.

Use the same model, suite and `--repeat` for both runs. Any drop counts, including 3/3 to 2/3, so a flaky task can fail the gate.
