# Round-9 multi-stage repair probe

This is a separate, trusted fixture set for observing real feedback-driven
iteration. It is not part of `evals/testrepair/tasks.v2.json` and its results
must not be mixed into the main A/B benchmark.

- The visible suite fails on `add` while all `subtract` tests pass.
- The agent can see `mathops.py` and `tests/` only.
- `oracle/reference` and `oracle/acceptance` are outside the copied candidate.
  `oracle/` is evaluator-only material and is excluded from the public
  repository; keep it on the evaluation machine.
- The acceptance suite is copied into `evaluation_tests` only after the agent
  run and is executed on a separate copy; it is never in the agent workspace.
- No repair steps, patch content, or scripted model are supplied.
- A result counts only if the visible suite, hidden acceptance, and regression
  checks pass on a delivered patch. A first-attempt failure is recorded as
  such; it is not converted into a success.

Run deterministically:

```powershell
python scripts/evaluate_testrepair_round5.py evals/round9_multistage/tasks.json --validate-only
```

Run the real feedback arm (requires real model credentials and consumes quota):

```powershell
python scripts/evaluate_testrepair_round5.py evals/round9_multistage/tasks.json --execute --arm feedback_iterative --max-test-runs 10 --contract-seconds 300 --timeout 120
```

The shared helper means a plausible first repair can fix `add` while breaking
the currently passing `subtract` tests. Whether the model notices that through
real test feedback and rolls back is an observation, not a guaranteed scripted
sequence.
