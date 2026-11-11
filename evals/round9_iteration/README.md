# Round-9 跨 Attempt 真实模型专项夹具

这个目录只用于验证真实模型是否会在第一次 Attempt 失败后，依据真实测试反馈回滚、重新诊断并完成第二次 Attempt。它不是 `evals/testrepair/tasks.v2.json` 的一部分，也不计入最终 A/B benchmark。

## 夹具设计

`fixtures/quantity-consumers` 是一个独立、可信的 Python 小项目：

- `quantity.parse_quantity` 当前捕获 `ValueError` 并返回 `0`，可见目标测试要求非法输入抛出 `ValueError`。
- `settings.load_settings` 和 `inventory.restock` 当前依赖“非法数量返回 0”的旧行为，可见回归测试要求该容错行为不因修复解析器而破坏。

因此，只修改 `parse_quantity` 的“自然”第一版修复会让目标测试通过，却会让两个回归测试失败。运行时会把这次 Attempt 标记为失败；合法路径是回滚到 checkpoint、重新运行测试、提交新诊断，然后修复两个调用方。

隐藏验收在 `oracle/acceptance`，参考修复在 `oracle/reference`，两者都不在候选工作区中，评测器只在 Agent 结束后注入隐藏验收。`oracle/` 是 evaluator-only 材料，已从公开仓库排除，需在本地评测环境保留。

## 验证

```powershell
python scripts/validate_testrepair_benchmark.py --manifest evals/round9_iteration/tasks.json `
  --json-output eval-results/round9-iteration-validation.json
```

真实模型执行：

```powershell
python scripts/evaluate_testrepair_round5.py evals/round9_iteration/tasks.json --execute `
  --arm feedback_iterative --max-test-runs 12 --contract-seconds 420 --timeout 120 `
  --output eval-results/round9-iteration-real.json
```

执行使用真实模型，不使用 `ScriptedModel`；不向模型暴露隐藏测试、参考修复或修复步骤。若首次 Attempt 直接成功，只记为普通修复成功，不认定为跨 Attempt 验证通过。
