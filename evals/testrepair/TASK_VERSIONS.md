# TestRepair task-set versions

- **Version 1 — `tasks.json` (frozen).** Original Round 2–5 benchmark. Do not edit in place.
- **Version 2 — `tasks.v2.json`.** All ten tasks; only `tr-04-tag-normalization-type` differs.
  - The v1 visible suite could not distinguish first-occurrence order from sorted order,
    while the held-out acceptance test requires sorted output. That made the task
    under-specified rather than genuinely unsolvable.
  - v2 points the task at `fixtures/tr-04-tag-normalization-type-v2`, whose visible suite
    includes `test_result_has_deterministic_sorted_order`, and states the ordering
    requirement in the task question.
  - The v1 fixture and `tasks.json` remain unchanged for reproducing earlier results.
  - Both A/B arms must use the same manifest; Round 5.1 hardening validation uses
    `tasks.v2.json` for every arm.

Validation record: `eval-results/testrepair-tasks-v2-validation.json` (10/10 baselines
fail and reference fixes pass, including 4 visible and 4 acceptance tests for tr-04).
