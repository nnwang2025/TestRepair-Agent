# TestRepair Benchmark

This directory contains ten small, reproducible Python defect tasks. Each task has:

- `fixtures/<id>/`: the agent-visible repository and its failing visible tests.
- `oracle/<id>/acceptance/`: held-out acceptance tests, never copied into the
  agent-visible repository before the agent run finishes.
- `oracle/<id>/reference/`: a reference fix used only by the benchmark
  validator to prove that the task is solvable.

The fixture projects are intentionally small and self-contained. They use only
the Python standard library and do not require network access, installed
packages, or external services. `tasks.json` follows the schema consumed by
`scripts/evaluate_agent.py` (version 1, `task_type: "fix"`, held-out acceptance
outside the fixture repository).

`oracle/` is evaluator-only material. It is excluded from the public repository
and must stay on the evaluation machine: publishing the acceptance tests or
reference fixes would reveal the answers.

## Validation

Run the deterministic benchmark validator from the project root:

```powershell
.\.venv\Scripts\python.exe scripts/validate_testrepair_benchmark.py
```

The validator copies each fixture into a temporary directory, runs the visible
tests before and after overlaying the reference files, then injects the held-out
acceptance tests only after the reference overlay. It verifies:

1. the unfixed visible tests fail;
2. the unfixed acceptance tests fail but collect and execute;
3. the reference-fixed visible tests pass;
4. the reference-fixed acceptance tests pass;
5. the reference and acceptance directories are not inside the fixture repo.

A task that does not satisfy the listed behavioral checks is reported as a
failed baseline rather than silently skipped.

For public checkouts without the evaluator-only `oracle/` directories, use the
offline public validator instead:

```powershell
.\.venv\Scripts\python.exe scripts/validate_public_benchmark.py
```

It checks the v2 manifest, the ten visible fixtures, test discovery layout and
the isolation boundary without importing the agent, calling a model or executing
fixture code. This is the benchmark check used by CI.

## Isolation boundary

Copying a fixture into a temporary directory is file isolation, not an OS
security sandbox. These fixtures are trusted benchmark code written for this
repository. Do not run unknown third-party repositories through this validator
without an external container or virtual machine.

The agent-visible workspace must never contain `oracle/`. The manifest's
`reference` and `acceptance.source` paths are evaluator-side data. The existing
acceptance runner copies `acceptance.source` into a reserved target only after
the agent finishes, so the agent cannot read or modify the held-out tests.
