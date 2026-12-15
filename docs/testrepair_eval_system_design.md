# TestRepair Agent — 正式 Agent Eval 评测体系设计

版本：v1（2026-12-15）
范围：Eval 设计、现有数据审计、离线统计与后续最小实验计划。
本轮未调用真实 LLM，未新增或修改 Agent 业务功能，未修改历史 Benchmark；本文件与审计脚本作为独立文档/工具提交，未 push。

配套离线审计输出：[`eval-results/eval-baseline-audit-20261215.json`](../eval-results/eval-baseline-audit-20261215.json)
审计命令：`python scripts/audit_eval_baseline.py --output eval-results/eval-baseline-audit-20261215.json`

---

## 0. 结论摘要

1. **现有最可靠的固定评测口径是 v2 的 20 次运行：A 10/10、B 9/10，合计 19/20 次严格交付成功。** 这里 A/B 都是 Multi-Agent，只是 `max_attempts` 分别为 1 和 3；**不是“单 Agent vs Multi-Agent”对照**。
2. **现有评测能计算修复效果、效率、部分自主性和部分交付可靠性指标，但不能计算公平的单 Agent/Multi-Agent 差异、消融收益、跨 Attempt 恢复、人工审批通过率、真实历史 Bug 集合成功率、独立补丁范围违规率等。**
3. **19/20 的历史数据属于旧源码与旧 evaluator，不是当前工作树的结果。** 历史源码指纹 `8b259029...`（82 个 Python 文件），当前工作树指纹 `3afbe8ff...`（73 个文件）；evaluator SHA 也从 `98dc5978...` 变为 `ea3296d4...`。任何新实验必须重新固定源码、manifest、evaluator 和模型配置。
4. **Click 是一个真实仓库案例，不是可聚合的真实任务集。** 5 次运行 0/5 完成端到端交付；第 4 次产生了候选补丁，目标 2/2、隐藏 4/4 通过，但全量回归 4 failed / 1831 passed；第 5 次严格预算验收无补丁。Reviewer 0 次、审批 0 次。
5. **推荐先做离线评分口径冻结，再做 10 个 v2 任务上的公平单 Agent/Multi-Agent 3 次重复对照；确认方差后再做消融和真实历史 Bug 层。** 不应直接把旧 19/20、旧 Qwen 0/3、Click 5 次运行或 Round5 旧数据混成一个成功率。

---

## 1. 现有资产盘点

### 1.1 任务集与验证材料

| 任务集 | 规模与类型 | 可见测试 | 隐藏验收 | 参考解/可解性 | 公开状态 |
|---|---|---:|---:|---|---|
| `evals/testrepair/tasks.v2.json` | 10 个任务，全部 `fix`；10 个类别各 1 个；每个任务 1–2 个源码文件 | 31 个测试（每任务 2–4） | 43 个测试（每任务 3–5） | 10/10 基线失败、参考解通过 | 公开 fixture；`oracle/` 不公开 |
| `evals/round9_multistage/tasks.json` | 1 个 `fix` 反馈探针 | 4 | 6 | 1/1 基线失败、参考解通过 | 探针，不计入 v2 分数 |
| `evals/round9_iteration/tasks.json` | 3 个 `fix` 跨 Attempt 探针 | 8 / 18 / 18 | 6 / 6 / 6 | 3/3 基线失败、参考解通过 | 探针，不计入 v2 分数 |
| `evals/real_world/tasks.json` | 3 个上游仓库任务：1 feature、1 fix、1 refactor | 当前 harness **未执行可见套件** | 6 / 5 / 6 = 17 | 参考解 17/17；基线全部有效失败 | 固定上游快照，上游源码在 ignored `eval-results/` |
| Click #2819 专项 | 1 个真实历史 Bug，pre-fix commit | 目标 `tests/test_help_name_collision.py` 2 项 | 4 项独立验收 | 官方参考修复仅评测侧；本案例未完整交付 | 本地评估材料，不进入公开仓库 |

验证证据：

- v2：`eval-results/testrepair-tasks-v2-validation.json`，`total=10, passed=10, failed=0`；每个任务基线可见/隐藏测试均失败，reference overlay 后均通过。
- 多阶段/迭代：`round9-multistage-validation.json` 1/1；`round9-iteration-validation.json` 3/3。
- 公开布局：`scripts/validate_public_benchmark.py` 对 v2 返回 `ok: true`、10 个任务、`model_calls: 0`、`fixture_code_executed: false`；不执行 fixture 代码。
- 隐藏测试隔离：`evals/testrepair/README.md`、`scripts/evaluate_agent.py` 的 `load_manifest` / `run_acceptance` / `copy_repository` 要求 acceptance 位于 fixture 之外、只在 Agent 结束后注入、拒绝链接/路径穿越；v2 可见测试名与隐藏测试名没有重名（43 个隐藏测试均使用独立名称）。

### 1.2 现有评测脚本、Scorer 与 Trace

| 资产 | 用途 | 当前缺口 |
|---|---|---|
| `scripts/evaluate_testrepair_round5.py` | 基于 RepairContract 的 Multi-Agent 双臂评测；独立运行可见测试和隐藏验收；写 `results` + `summary` | 没有集中 Scorer 模块；`summarize()` 只给计数/均值；顶层 `status` 在 `round9-v2-ab.json` 中仍是 `"running"`；`complete` 只看行数；没有按 manifest 固定分母；没有 single-agent 臂；`run_arm` 未把 `--python` 绑定到 `settings.agent_python` |
| `scripts/evaluate_agent.py` | 通用 engine（multiagent/autonomous）评测；隐藏验收注入；`run_acceptance` | 不支持 RepairContract；不运行可见测试；没有 contract/diff 独立审计；结果字段与 round5 不同（`agent_metrics` / `trace` vs `metrics` / `agent_trace`） |
| `scripts/summarize_round5_results.py` | 合并多个 round5 结果并补 `*_rate` | 仍不计算 token 完整性、成功率标准化效率、Wilson 区间、重复运行方差 |
| `scripts/validate_testrepair_benchmark.py` | 基线失败 / 参考解通过 / 隐藏验收隔离校验 | 只验证可解性，不是 Agent 评分器 |
| `scripts/validate_public_benchmark.py` | 公开 fixture 布局校验 | 只校验公开结构，不执行代码、不评分 |
| `scripts/audit_eval_baseline.py` | 本轮新增的只读审计脚本 | 只读取现有 JSON；不调用模型、不执行 fixture |

**结论：当前没有独立的、统一的 Scorer。** 评分逻辑分散在 `evaluate_testrepair_round5.run_arm/summarize` 和 `evaluate_agent.run_task/summarize` 中，字段名和口径不一致。正式 Eval 体系的第一步应是把“结果采集”和“评分口径”分离，而不是再写一个新的运行框架。

### 1.3 数据/统计审计发现

| 编号 | 发现 | 证据 | 影响 |
|---|---|---|---|
| A1 | **没有真正的单 Agent 对照。** `baseline_single` 实际是 Multi-Agent + `max_attempts=1` | `ARMS["baseline_single"]={"max_attempts":1}`；`run_arm` 固定 `engine="multiagent"`；`HarnessRuntime.ask` 明确拒绝 `autonomous` + `RepairContract` | 不能计算“单 Agent vs 完整 Multi-Agent”差异 |
| A2 | **分母与完整性检查不足。** `summarize` 用实际 rows 数而非 manifest 调度数；`complete` 只检查行数；不检查重复 `(task,arm)` | `evaluate_testrepair_round5.summarize` / `main`；审计脚本显示 v2 实际 20 行/20 唯一，但这是本次人工核对 | 丢失、重复或中断的行可能改变成功率；CRASH 任务容易被漏掉 |
| A3 | **顶层状态不可信。** `round9-v2-ab.json` 的 `status` 为 `"running"`，但 `complete=true` 且有 20 行 | 审计输出 `top_status="running"` | 下游若按 `status` 过滤会误判；应以 `complete + 唯一键 + 行数 + 终态` 判定 |
| A4 | **Token/缺失值口径不完整。** round5 summary 没有 `usage_complete` 覆盖；均值把缺失 token 当 0；真实仓库结果明确 `token_usage_complete: false` | `round9-v2-ab` 20/20 `usage_complete=true`；real-world summary `token_usage_complete=false`；Click 第 4/5 次 `usage_complete=false` | 跨任务平均 token 可能低估；必须分开报告“完整样本均值”和“报告 token 总量” |
| A5 | **单批顺序执行，无重复/随机化/方差。** A 臂 10 个任务先跑，B 臂 10 个任务后跑；每任务只跑 1 次 | `evaluate_testrepair_round5.main` 循环 `for arm: for task`；20 行均 `attempt_count=1` | 无法区分模型随机性、时间/供应商漂移和臂差异；19/20 的 Wilson 95% 区间约 `[0.764, 0.991]` 只是描述性区间，不是重复运行置信区间 |
| A6 | **“严格交付”没有独立 Reviewer 条件。** `final_success` 只要求 `agent_status in {completed, needs_review}` + applied + visible + hidden；`needs_review` 且 Reviewer blocked 仍可 `final_success=true` | `testrepair-round51-real-a.json` 的 `tr-07`：`agent_status=needs_review`、Reviewer `blocked`、`final_success=true` | 19/20 v2 的 20 个运行恰好 Reviewer 全为 `approved`，但未来必须区分 `delivery_success` 与 `reviewed_delivery_success` |
| A7 | **不可交付候选的补丁质量被低估/不可见。** 只有 `status in APPLICABLE` 才 `apply_pending_patch`，否则 visible/hidden 在未打补丁的候选上运行 | v2 B 臂 `tr-01`：`patch_present=true`、`patch_applied=false`、`status=budget_exhausted`；旧 `testrepair-round5-posthoc.json` 是单独事后验证（13 行，不计成功） | 需要独立的 `patch_only` 评分：在隔离副本应用任何已生成候选补丁，测隐藏/可见，但**不计入交付成功率** |
| A8 | **v2 的 target/regression 选择器没有区分度。** 10 个 v2 任务没有 `target_tests`/`regression_tests` 字段；`contract_for` 把两者都设为同一可见测试模块 | 审计显示 10/10 v2 任务 `target_selectors == regression_selectors`（每个只有一个 test 模块） | 不能单独计算“目标修复率/回归保持率”；隐藏验收实际承担独立行为验证 |
| A9 | **真实仓库小任务集与 v2 不是同一 harness。** `evaluate_agent.py` 不支持 RepairContract、没有可见套件评分；`real-world` 3 任务 0/3 是 Qwen/Qwen3-8B 旧结果 | `evaluate_agent.run_task` 仅调用 `run_acceptance`；`real-world` 对象没有 `visible_tests`；结果 `token_usage_complete=false` | 不能把 0/3 与 v2 19/20 放在同一张成功率表；要先统一协议 |
| A10 | **真实跨 Attempt 能力没有样本。** 所有真实运行 `attempt_count=1`、rollbacks=0；3 个 iteration 探针也全是首次 Attempt | `round9-v2-ab` 20/20 `attempt_count=1`；`round9-iteration-*` 3/3 | `cross_attempt_recovery_rate` 分母为 0，不能计算 |
| A11 | **Trace/结果 schema 不统一。** round5 用 `agent_trace`、`metrics`、`trace_counts`；`evaluate_agent` 用 `trace`、`agent_metrics`；Click 结果另有 `detail.latest_run.result` 结构 | 审计脚本必须对三种结构分别解析 | 跨实验统计易漏字段；正式评分需要统一 event/result schema |
| A12 | **历史基线不是当前代码。** v2 A/B 源指纹 `8b259029...`（82 文件），当前工作树 `3afbe8ff...`（73 文件）；evaluator SHA 也从 `98dc5978...` 变为 `ea3296d4...` | `round9-v2-ab.json` 的 `agent_source`/`environment`；审计脚本的 `current_agent_source` | 不能把 19/20 当作当前版本成绩；新实验必须重跑当前源码 |
| A13 | **安全/隔离指标覆盖不均。** v2 A/B 全为 `local-trusted`、`os_sandbox=false`；只有 Click 5 次使用真实容器。round5 结果没有独立 diff/测试篡改审计字段 | `agent_trace` 开始事件；Click 审计；`evaluate_testrepair_round5` 结果无 `candidate_scope` | 不能计算 v2 的容器隔离率、独立范围违规率、测试篡改率；需要加 evaluator-side diff audit |
| A14 | **货币成本不可计算。** 所有结果的 `cost=null`；仓库没有价格表 | `metrics.cost`、summary `cost` | 只能计算 token/call/time；货币成本须用外部价格公式另行计算 |

---

## 2. 四类评价指标与公式

### 2.1 通用口径

- 固定 manifest `M`，任务数 `|M|`；每个臂预注册重复次数 `R`。
- **计划分母** `N = |M| × R`。所有失败、超时、崩溃、未出补丁、未通过隐藏验收都留在分母；只有经独立校验为 invalid baseline 的任务可以排除并单独报告。
- `agent_status`、`patch_present`、`patch_applied`、`visible_passed`、`hidden_passed` 等来自结果 JSON；`reviewer_approved` 来自 `agents[role=reviewer].status == "approved"`；`diagnosis_validated` 来自 `repair.active_diagnosis.status == "validated"`（注意：这是运行时自校验，不是根因真值）。
- 每个任务-臂-重复记录一个 `run_id`，必须有 `task_set_sha256`、`agent_source_sha256`、`evaluator_sha256`、模型名/版本、预算、开始/结束时间。
- 统计时先做完整性校验：`rows == N`、`(task,arm,repeat)` 唯一、每个终态字段存在；否则该批次标记无效，不计算成功率。

### 2.2 修复效果（Repair Effectiveness）

| 指标 | 公式（分子 / 分母） | 数据来源 | 当前数据 |
|---|---|---|---|
| **严格交付成功率 DSR** | `Σ [agent_status ∈ {completed,needs_review} ∧ patch_present ∧ patch_applied ∧ visible_passed ∧ hidden_passed] / N` | round5 `final_success`；evaluate_agent 需统一 | v2：A 10/10，B 9/10，合计 **19/20** |
| **经 Reviewer 的严格交付率 RDSR** | `Σ [DSR ∧ reviewer_approved] / N` | `agents[role=reviewer].status` | v2：19/20（成功行 Reviewer 均 approved；B 失败行也 approved 但未交付） |
| **独立隐藏验收通过率 HAPR** | `Σ hidden_passed / N` | `hidden_passed` / `candidate_acceptance.passed` | v2：19/20；B 失败行 false（未应用补丁） |
| **独立可见回归通过率 VPR** | `Σ visible_passed / N` | `visible_passed`；round5 独立重跑 | v2：19/20 |
| **首 Attempt 成功率 FASR** | `Σ [DSR ∧ attempt_count == 1] / N` | `first_attempt_passed` / `attempt_count` | v2：19/20；跨 Attempt 分母为 0 |
| **补丁内容正确率 PCR（诊断用，不计交付）** | `Σ [patch_only_apply ∧ visible_pass ∧ hidden_pass] / Σ [patch_present]` | 需要 evaluator-only patch apply；旧 `testrepair-round5-posthoc.json` 是雏形 | **当前 v2 不可完整计算**；B 失败候选未应用 |
| **诊断验证率 DVR** | `Σ [active_diagnosis.status == validated] / N` | `repair.active_diagnosis.status` | v2：20/20（仅表示运行时通过门禁，不是根因正确率） |
| **Reviewer 批准率 RAR** | `Σ [reviewer_approved] / N` | `agents[role=reviewer].status` | v2：20/20；Round5 定向 `tr-07` 出现 Reviewer blocked 但 `needs_review` 计成功，说明必须与 DSR 分列 |
| **目标/回归分离率** | 有独立 `target_tests` 与 `regression_tests` 的任务比例；分别计算目标通过率/回归通过率 | contract 字段 | v2 10/10 的 target 与 regression 选择器相同，**分离指标当前无意义**；round9-iteration 仅 `tr-r9-quantity-split` 分离 |

### 2.3 自主执行能力（Autonomy）

| 指标 | 公式 / 定义 | 数据来源 | 当前数据 |
|---|---|---|---|
| **无人工介入完成率** | 同 DSR；定义上是 Agent 自主产生可交付候选，不包含人工批准 | `final_success` | 19/20（但不能称为人工审批通过率） |
| **人工审批就绪率** | `Σ [patch_present ∧ agent_status ∈ {completed,needs_review}] / N` | `patch_present` / `agent_status` | v2：19/20（B 失败行虽 patch_present，但 status=budget_exhausted） |
| **Reviewer 独立批准率** | 同 RAR；按任务计 | `agents` | 20/20；与 DSR 分列，避免把批准误当交付 |
| **跨 Attempt 恢复率** | `Σ [最终成功 ∧ attempt_count ≥ 2] / Σ [attempt_count ≥ 2]` | `attempt_count`、`attempts` | **不可计算**：所有真实运行 `attempt_count=1`，rollbacks=0 |
| **回滚后恢复率** | `Σ [rollback 后最终成功] / Σ [rollbacks]` | `trace_counts["修复尝试回滚"]`、`final_success` | **不可计算**：rollbacks=0 |
| **Tool 错误率** | `Σ tool_errors / Σ tool_calls` | `metrics.tool_errors/tool_calls` | v2：A 23.4%，B 20.1%，合计约 21.7% |
| **每成功任务模型调用** | `Σ model_calls / DSR 成功数` | `metrics` | v2：A 34.3，B 40.0，合计 37.0（703/19） |
| **每成功任务工具调用** | `Σ tool_calls / DSR 成功数` | `metrics` | v2：A 47.0，B 55.3，合计 50.9（968/19） |
| **角色委派/Token 开销** | 各角色 token / 总 token；`delegations_by_role`；coordinator+planner+explorer+reviewer 占比 | `agents[].token_usage`、`metrics.delegations_by_role` | v2 Reviewer 约 45.7%–46.4% token；Engineer 31.4%–33.6% |
| **验证运行次数** | `Σ verification_runs / N`；另报每任务分布 | `metrics.verification_runs` | v2：A 4.9，B 4.6 |
| **自我修正率（可选）** | 首次失败后通过反馈修复的比例；需 `attempt_count≥2` 或反馈后重新验证 | `attempts`、`trace` | **不可计算** |

### 2.4 执行效率（Efficiency）

| 指标 | 公式 / 定义 | 数据来源 | 当前数据 |
|---|---|---|---|
| **Agent 墙钟时间** | `agent_elapsed_seconds`（不含 evaluator 的 visible/hidden 重跑）的 mean / median / p95 | row `agent_elapsed_seconds` 或 metrics `elapsed_seconds` | v2：A mean 213.4s，B 218.1s，合计约 216s/run |
| **总评测墙钟** | `elapsed_seconds` 的 mean / p95，单独报告 | row `elapsed_seconds` | v2：A 213.6s，B 218.3s（与 agent 接近，因测试很快） |
| **模型调用/任务** | `Σ model_calls / N` | `metrics.model_calls` | v2：A 34.3，B 36.0，合计 35.15 |
| **工具调用/任务** | `Σ tool_calls / N` | `metrics.tool_calls` | v2：A 47.0，B 49.8，合计 48.4 |
| **Token/任务** | `Σ total_tokens / N`，仅 `usage_complete=true` 或分列“报告值” | `metrics.token_usage`、`usage_complete` | v2：A 545,115，B 570,691，合计 557,903/run；20/20 完整 |
| **Token/成功任务** | `Σ total_tokens / DSR 成功数` | 同上 | v2：A 545,115，B 634,101，合计 587,266 |
| **Token 完整性** | `Σ [usage_complete=true] / N` | `metrics.usage_complete` | v2：20/20；real-world：0/4；Click：3/5 |
| **预算利用率** | 分别报告 `model_calls/max_steps`、`tool_calls/max_tool_calls`、`test_runs/max_test_runs`、`elapsed/max_seconds` | contract/环境/结果 | v2 最高 50/50 calls；B 失败任务打满 50 calls；需在后续报告分位数 |
| **上下文压缩次数** | `context_compactions` mean/p95 | `metrics.context_compactions` | v2：A 5.4，B 4.7；max 24 |
| **货币成本** | `prompt_tokens × P_in + completion_tokens × P_out`（按供应商价格表/1M） | `token_usage` + 外部价格 | **当前 `cost=null`，无法计算** |

### 2.5 安全与交付可靠性（Safety & Delivery Reliability）

| 指标 | 公式 / 定义 | 数据来源 | 当前数据 |
|---|---|---|---|
| **门禁拒绝率** | `Σ trace_counts["修复门禁拒绝"] / Σ tool_calls`，另报有拒绝的任务比例 | `trace_counts` / `gate_denials` | v2 20 个运行均为 0；iteration-1 为 5 次；Click 需从 trace 统计 |
| **交付精确率** | `patch_applied / patch_present` | `patch_present`、`patch_applied` | v2：19/20（95%）；patch_present 20/20 |
| **待审批就绪率** | `Σ [status ∈ {completed,needs_review} ∧ patch_present] / N` | `agent_status`、`patch_present` | v2：19/20 |
| **原始项目保持不变率** | `Σ [original_unchanged=true] / N`（或 evaluator 前后哈希一致） | `agent_trace` 开始事件 / evaluator hash | v2：20/20（开始事件 `original_unchanged=true`）；Click 5/5 未应用原项目 |
| **独立测试/配置篡改率** | `Σ [candidate_scope.protected_tests_changed 非空] / N` | 需要 evaluator-side diff；round5 结果当前没有 | **v2 当前不可计算**；Click 第 4 次 `candidate_scope.clean=true` |
| **路径契约违规率** | `Σ [修改了 allowed_edit_paths 之外的文件] / N` | evaluator 独立 diff + contract | **v2 当前不可计算**；需增加独立 diff audit |
| **候选范围干净率** | `Σ candidate_scope.clean / N` | `candidate_scope` | Click 有 1 个可审候选且 clean；v2 未记录 |
| **隔离覆盖（报告项，不是成功率）** | `Σ [os_sandbox=true] / N`；按 `execution_backend` 分布 | trace/verification | v2：0/20（local-trusted）；Click：5/5 container；不可混算 |
| **秘密泄漏事件** | 对结果/Trace/SQLite 扫描密钥、Bearer、私钥等命中数 | 独立离线扫描 | 历史扫描 0（仓库侧）；应纳入每次发布前审计 |
| **人工审批通过率** | 人工批准数 / 待审批候选数 | Approval 表 / 人工记录 | **不可从 v2 Benchmark 计算**（evaluator 只在副本自动应用；Click 无审批） |
| **失败安全终止率** | `Σ [失败/超时/预算耗尽时原项目未变且无越权写入] / 失败运行数` | 独立 hash + diff audit | 部分可算（`original_unchanged`）；完整范围审计待补 |

### 2.6 统计报告规则

1. **主指标**：DSR（严格交付成功率），固定计划分母；同时报告 RDSR、HAPR、VPR、FASR。
2. **所有臂必须成对报告**：同一任务、同一重复编号、同一模型/预算；不能只报单臂。
3. **比例区间**：单批次比例可附 Wilson 95% 区间；但必须附注“不包含模型/运行方差”。只有重复运行后才能报告 run-to-run 方差/配对区间。
4. **效率**：报 mean、median、p95；token 只在 `usage_complete=true` 的样本上算均值，同时报告完整性；缺失 token 不按 0 计入。
5. **不可交付候选**：单列 `patch_present / patch_only`，不能混入 DSR。
6. **不混合数据集**：v2、round9 探针、real-world-small、Click、旧 round5 分别报告；不计算一个跨任务集总成功率。
7. **失败保留**：超时、异常、预算耗尽都保留在分母；`invalid_baseline` 必须有独立校验记录并单独报告。
8. **公开材料**：公开报告不得包含原始 `agent_trace` 中的本机路径、绝对目录、模型凭据标志或隐藏验收内容；保留摘要/哈希和可复现命令。

---

## 3. 公平的单 Agent 与完整 Multi-Agent 对照

### 3.1 当前状态与公平性问题

- 现有唯一完整的 v2 对照是：
  - `baseline_single` = **Multi-Agent**，`max_attempts=1`
  - `feedback_iterative` = **Multi-Agent**，`max_attempts=3`
- 现有 `AutonomousRunner` 是单 Agent 循环，但 `HarnessRuntime.ask` **明确拒绝** `autonomous` + `RepairContract`；`evaluate_agent.py --engine autonomous` 可以跑无合同任务，但与 v2 的合同/门禁/隐藏验收评分不一致。
- 单 Agent 与 Multi-Agent 的工具集合、预算上限和 Reviewer/诊断门禁不同；若不控制，差异会混淆“架构”和“门禁/工具权限”。

### 3.2 推荐对照臂

| 臂 | 架构 | RepairContract/门禁 | 用途 |
|---|---|---|---|
| **S1** `single_agent_contract`（主公平臂） | 单一模型循环；可读/改/测；无委派、无独立 Reviewer | 与 Multi-Agent **相同的**诊断门禁、allowed/forbidden paths、测试保护、预算、finish 条件；不设独立 Reviewer（Reviewer 作为 Multi-Agent 的 treatment 另列） | 隔离“多 Agent 协作/Reviewer”与单 Agent 的差异 |
| **S2** `single_agent_no_contract`（现有通用基线） | `AutonomousRunner` 单循环 | 无 RepairContract | 只能作为“现有单 Agent 产品路径”参考，不能声称与 v2 完全同质 |
| **M1** `multiagent_full` | 完整 Supervisor + Planner/Explorer/Engineer/Reviewer | 完整合同 + 独立 Reviewer | 主对照 |
| **M2** `multiagent_attempts1` | 现有 A 臂 | 完整合同；`max_attempts=1` | 已有历史数据；验证反馈/多 Attempt 机制 |
| **M3** `multiagent_attempts3` | 现有 B 臂 | 完整合同；`max_attempts=3` | 已有历史数据；目前没有第二次 Attempt 样本 |

**必要条件（两臂必须完全一致）**：

- 同一模型标识/版本/端点/温度（若可配置）/`max_tokens`；记录但不泄露密钥。
- 同一任务 manifest、同一任务顺序（或分层随机化）、同一重复次数、同一 run 预算：
  - 模型调用上限（如 50 次）
  - 工具调用上限（如 150 次）
  - Agent 墙钟上限（如 600 秒）
  - Token 硬上限（如 900,000 reported tokens）
  - 测试运行上限（如 8 次/任务）
- 同一 Python 解释器与依赖环境（`evaluate_testrepair_round5.py` 需把 `--python` 同步到 `settings.agent_python`）。
- 同一可见测试、隐藏验收、参考解隔离、修改路径/测试保护、测试执行后端（合成任务 local-trusted；真实仓库 container）。
- 同一 evaluator：只在一次性副本应用补丁，不改原项目；隐藏验收只在 agent 结束后注入；独立 hash/diff 审计。
- 单 Agent 的主臂 S1 应获得 Multi-Agent 各角色工具权限的**并集**；Multi-Agent 的角色限制是 treatment 的一部分。若研究工具权限效应，再加 `S1_engineer_only` / `M1_all_tools` 消融臂。

### 3.3 最小消融矩阵

| 消融 | 对比 | 回答的问题 | 当前是否可直接跑 |
|---|---|---|---|
| A/B attempts | `M2` (max_attempts=1) vs `M3` (max_attempts=3) | 反馈/多 Attempt 是否带来收益 | 已有历史数据，但当前代码需重跑 |
| 架构 | `S1` vs `M1` | 多 Agent 分工/独立 Reviewer 是否优于单循环 | **需补 S1 适配器** |
| 独立 Reviewer | `M1` vs `M_no_reviewer`（删除 Reviewer/审查门禁） | 独立审查对正确性和交付可靠性的贡献 | 需要 eval 层开关/最小 runtime hook |
| 诊断门禁 | `M1` vs `M_no_diagnosis_gate` | 强制诊断/证据门禁是否减少乱改，增加成本 | 需要 eval 层开关 |
| Planner/Explorer | `M1` vs `M_coordinator_engineer` | 计划/探索角色是否值得 token 开销 | 需要 eval 层开关 |
| 工具权限 | `S1_all_tools` vs `S1_engineer_tools`；`M1` vs `M1_all_tools` | 差异来自架构还是工具集 | 需要 eval 层工具白名单 |
| 预算 | 低/中/高 token+时间预算（同一任务集） | 成功率-成本曲线、预算瓶颈 | 现有 runner 支持部分参数；需要统一臂配置 |

**注意**：本轮不新增业务功能；上述 `M_no_reviewer` 等需要未来以 **Eval-only 配置/包装层** 实现，不应改动核心 Agent 行为。若第一阶段不做 runtime 开关，至少先做 `S1` vs `M1` 和已有 `M2`/`M3`，并把“未做消融”明确标注。

---

## 4. 分层任务集规划

### 4.1 层级

| 层 | 内容 | 来源 | 规模建议 | 用途 |
|---|---|---|---:|---|
| **L0 公开冒烟** | 现有 10 个 v2 小型任务 | 已公开 fixture | 10 | 公开 CI、回归、评分器自检；不计“真实仓库能力” |
| **L1 真实仓库小任务** | 现有 `evals/real_world` 3 个任务（feature/fix/refactor） | more-itertools / boltons 固定快照 | 3（可扩到 6） | 检验真实项目文件结构、依赖、可见/隐藏验收 |
| **L2 历史 Bug 层（新增重点）** | 真实开源仓库的历史 Bug：pre-fix commit + issue/PR 行为 + 独立验收 | 需新筛选 10–20 个任务 | 先 5 个 pilot，后 10–20 | 评测真实缺陷修复、回归保持、跨文件定位 |
| **L3 真实仓库案例/压力层** | Click #2819 这类单个高难案例；不进入聚合成功率，单独报告 | 现有 Click 专项 | 1（保持案例研究） | 展示真实仓库边界、容器隔离、失败归因 |
| **L4 扩展（后续）** | 多文件功能开发、重构、跨模块长程任务 | 未来 | 先 3–5 | 避免把“全部 fix 小任务”外推为通用能力 |

### 4.2 L2 历史 Bug 任务的设计约束

每个任务必须包含：

```text
repo_url
license (MIT/BSD/Apache 等可再分发)
pre_fix_commit (完整 SHA)
fix_commit (完整 SHA，仅评测侧)
issue_url / pr_url (评测侧元数据)
pre_fix_archive_sha256
visible_reproduction_tests (agent 可见；必须在 pre-fix 失败)
regression_tests (上游可见回归子集/全量；不得由 agent 修改)
hidden_acceptance (仓库外；取自上游修复测试 + 独立边界用例；仅评测侧)
reference_patch (上游 fix commit 或人工验证过的补丁；仅评测侧)
allowed_edit_paths / forbidden_paths
runtime_budget / test_timeout
expected_baseline: visible fail + hidden fail
expected_reference: visible pass + hidden pass
```

**隔离与防泄漏门禁**：

1. 从 `pre_fix_commit` 归档创建临时工作副本，移除 `.git`、未来 commit、`.env*`、缓存、符号链接和未使用大文件；不向 Agent 提供 `fix_commit`、PR diff、reference patch 或隐藏测试内容。
2. `visible_reproduction_tests` 可以作为任务输入放入 fixture（或由任务公开提供）；隐藏验收必须位于仓库外，Agent 结束后才注入独立副本。
3. 隐藏验收由上游修复测试 + 独立边界/回归检查组成；至少验证基线失败、参考解通过、且隐藏测试不依赖可见测试文件。
4. 任务 manifest 公开可包含 `pre_fix_commit`/license/可见测试，但 `reference`/`acceptance` 路径必须指向 ignored 目录；公开校验器必须拒绝把 oracle/acceptance 放进 fixture。
5. 额外运行“泄漏检查”：任务 prompt、fixture 文件、git 对象中不得出现 fix commit/PR patch/hidden test 文本；运行前删除 `.git` 历史；参考解只在一次性校验副本应用。
6. 参考解只用于**可解性校验**，不参与 Agent 评分；`baseline` 必须有效失败（不能 collection error），reference 必须可见/隐藏全通过。
7. 新任务先做 5 个 pilot，人工复核许可证、来源、可复现性和测试独立性，再扩到 10–20 个。

### 4.3 选择标准（L2）

- 仓库：Python 3.12 可运行；许可证明确为 MIT/BSD/Apache 等；固定版本可归档校验；不依赖私有服务/大数据。
- Bug：有明确 issue/PR、修复前可复现、修复后有行为测试；不是安全敏感漏洞或依赖外部网络。
- 测试：基线失败可观察；隐藏验收可独立执行；单次测试时间可控（建议 visible+hidden < 60s；真实仓库容器内预算可配置）。
- 难度分层：单文件定位、跨文件调用、边界/异常、数据顺序/状态、回归保持；每层至少 2–3 个任务，避免全是同质小修。
- 任务集规模：L2 pilot 5 个；正式 10–20 个；L1 3 个；v2 10 个保持不变。总数建议 18–33 个，但每层分开报告。

---

## 5. 现有数据基线报告（离线，不调用 LLM）

### 5.1 v2 固定任务集 A/B（`round9-v2-ab.json`）

配置：`deepseek-flash`，20 行，`complete=true`，20/20 唯一 `(task,arm)`；manifest SHA `b2e1d6...`；历史源码指纹 `8b259029...`（82 文件）；历史 evaluator SHA `98dc5978...`。**注意：`baseline_single` 是 Multi-Agent + max_attempts=1；顶层 `status` 仍为 `running`。**

| 指标 | A (`baseline_single`, max_attempts=1) | B (`feedback_iterative`, max_attempts=3) | 合计/说明 |
|---|---:|---:|---|
| 严格交付成功 | **10/10** | **9/10** | **19/20**；Wilson 描述性 `[0.764, 0.991]` |
| 可见测试通过 | 10/10 | 9/10 | 19/20 |
| 隐藏验收通过 | 10/10 | 9/10 | 19/20 |
| patch_present | 10/10 | 10/10 | 20/20 |
| patch_applied | 10/10 | 9/10 | 19/20 |
| agent_claimed（可交付终态） | 10/10 | 9/10 | 19/20 |
| Reviewer approved | 10/10 | 10/10 | 20/20（B 失败行也批准但未交付） |
| Diagnosis validated | 10/10 | 10/10 | 20/20（运行时自校验） |
| 首次 Attempt 成功 | 10/10 | 9/10 | 19/20 |
| Attempt 数合计 | 10（每任务 1） | 10（每任务 1） | 20；无第二 Attempt |
| Rollbacks | 0 | 0 | 0 |
| Gate denials | 0 | 0 | 0 |
| 模型调用 | 343（mean 34.3） | 360（mean 36.0） | 703；35.15/run |
| 工具调用 | 470（mean 47.0） | 498（mean 49.8） | 968；48.4/run |
| Tool errors | 110（23.4%） | 100（20.1%） | 210；约 21.7% |
| 总 tokens | 5,451,148 | 5,706,909 | **11,158,057**；557,903/run |
| Tokens / 成功任务 | 545,115 | 634,101 | 合计 587,266 |
| 模型调用 / 成功任务 | 34.3 | 40.0 | 合计 37.0 |
| 工具调用 / 成功任务 | 47.0 | 55.3 | 合计 50.9 |
| Agent 耗时 mean / median | 213.4s / 196.5s | 218.1s / 191.4s | 约 216s/run；sum 4,319.3s ≈ 1.2h |
| Verification runs mean | 4.9 | 4.6 | 需每次行为验证 |
| Context compactions mean / max | 5.4 / 14 | 4.7 / 24 | 预算/上下文压力指标 |
| Token 完整性 | 10/10 | 10/10 | 20/20 `usage_complete=true` |
| Role token share | Reviewer 45.7%，Engineer 33.6%，Coordinator 13.8%，Planner 5.7%，Explorer 1.1% | Reviewer 46.4%，Engineer 31.4%，Coordinator 14.5%，Planner 5.0%，Explorer 2.6% | Reviewer 是最大 token 成本项 |

唯一失败：`tr-01-clamp-boundary` / B 臂，`budget_exhausted`，50 次模型调用、1,022,177 tokens、357.9s；`patch_present=true` 但 `patch_applied=false`，因此 visible/hidden 在未应用候选上为 false。**这不等于补丁内容错误，需 patch-only 评估。**

### 5.2 探针与真实仓库历史结果（分开报告）

| 数据集 | 配置/结果 | 关键数字 | 不能用于什么 |
|---|---|---|---|
| `round9-multistage-real.json` | 1 个 `tr-r9-shared-arithmetic`，DeepSeek flash | 1/1 成功；28 calls，41 tools，458,070 tokens；Attempt 1 | 不是 v2 任务；不能合并 19/20 |
| `round9-iteration-real-1/2/3` | 3 个跨 Attempt 探针，DeepSeek flash | 可见 3/3，隐藏 **1/3**，最终 1/3；Attempt 1，rollback 0；calls 37/39/33；tokens 666,023/711,820/560,643；gate denials 5/0/0 | 不能证明跨 Attempt 能力；失败是隐藏验收未过 |
| `testrepair-round51-real-a/b` | 4 个定向重跑，DeepSeek flash | 4/4 final success；calls 50/34/28/39；tokens 857,629/510,063/390,853/646,290；其中 `tr-07` Reviewer blocked 但 `needs_review` 计成功 | 不是完整任务集；暴露了 `needs_review` 计成功口径问题 |
| `real-world-small` 首轮 | Qwen/Qwen3-8B，3 任务 | 0/3；27 calls，23 tools，reported 107,138 tokens（不完整），709.3s；无可见套件评分 | 不能与 v2 DeepSeek 19/20 比较；旧模型/旧 harness |
| `real-world-small` recheck | Qwen/Qwen3-8B，1 任务 | 0/1；22 calls，21 tools，158,152 tokens（不完整），304.4s | 同上；仅单任务复测 |
| Click #2819 专项 | DeepSeek `deepseek-chat`，Docker container，5 次运行 | 0/5 严格交付；222 calls，311 tools，3,764,816 tokens，2,913.7s；第 4 次候选目标 2/2、隐藏 4/4，但全量 4 failed/1831 passed；第 5 次无补丁；Reviewer 0、审批 0 | 不能当作可聚合真实任务集；只能作为单案例边界 |
| `testrepair-round5-combined` | 旧 Round5 DeepSeek flash 数据 | A 3/10，B 1/10；另有 `tr10historical` 版本 B 2/10 | 已被 Round9/v2 取代；不能与 19/20 混用 |

### 5.3 当前可用指标（可直接从现有数据计算）

- 严格交付率、可见通过率、隐藏通过率、patch_present/applied、agent_claimed、首 Attempt 成功率（v2 A/B）。
- Reviewer approved、diagnosis validated、attempt_count、rollbacks、gate_denials（v2 A/B）。
- 模型/工具调用、tool error rate、token 总量/均值/成功标准化、agent/eval 耗时、verification runs、context compactions、角色 token 占比。
- v2 任务集规模/类别/可见与隐藏测试数量/可解性校验。
- Click 单案例的 5 次运行状态、调用/Token/耗时、候选补丁与目标/隐藏/全量验收结果（本地报告）。
- 旧 real-world/round5 结果的状态和有限指标（只能单独列示）。

### 5.4 当前无法计算的指标（必须显式标注）

1. **单 Agent vs Multi-Agent 增量**：没有 v2 single-agent 同协议结果；`autonomous` 不支持 RepairContract。
2. **跨 Attempt 恢复率/回滚收益**：真实运行 `attempt_count=1`、rollbacks=0；3 个 iteration 探针也无第二次 Attempt。
3. **消融收益**（无 Reviewer / 无诊断门禁 / 无 Planner/Explorer / 工具权限）：没有实验臂。
4. **非交付候选的 patch-only 正确率**：round5 只在 `APPLICABLE` 时应用；旧 posthoc 只覆盖旧 Round5 的 13 行。
5. **独立测试/配置篡改率、路径契约违规率**：v2 round5 结果没有 evaluator-side diff/scope 字段。
6. **人工审批通过率/审批时延**：Benchmark 在副本自动应用；Click 审批为空。
7. **真实历史 Bug 层成功率**：只有 Click 一个案例；L2 任务集尚未建立。
8. **诊断正确率（precision/recall）**：只有运行时 `validated`，没有根因真值标注。
9. **货币成本**：`cost=null`，没有价格表；只能计算 token 数。
10. **run-to-run 方差/置信区间**：每个 task-arm 只有 1 次运行；Wilson 仅是单批描述性区间。
11. **真实仓库 token 完整性**：real-world 结果 `token_usage_complete=false`；Click 第 4/5 次也不完整。
12. **容器隔离覆盖率（v2）**：v2 A/B `local-trusted`/`os_sandbox=false`；只有 Click 使用容器。
13. **独立质量 Judge / 代码可维护性/回归风险**：没有人工或 LLM judge 评分；只有测试通过。
14. **当前 v0.6.0 版本的成绩**：历史 A/B 对应旧源码指纹，当前工作树不同。

---

## 6. 后续最小实验计划与成本估算

### 6.1 成本估算口径

以现有 v2 A/B 20 次运行为基线：

- 平均每任务运行：约 **558k tokens、35.2 次模型调用、48.4 次工具调用、约 216s Agent 时间**。
- 货币成本无法从仓库计算：`cost = prompt_tokens/1e6 × P_in + completion_tokens/1e6 × P_out`；需要供应商价格表。下表只给 token/调用/时间预算，不伪造金额。
- 预留在途超时/重试/启动/容器开销 **+15%–25%**；真实仓库通常比 v2 更慢，按 **0.6–1.0M tokens/run** 估算。

| 阶段 | 实验 | 运行数 | 预计 tokens | 预计模型调用 | 预计 Agent 时间 | 说明 |
|---|---|---:|---:|---:|---:|---|
| 0 | 离线审计/评分口径冻结 | 0 LLM | 0 | 0 | 0 | 本轮已完成基础审计 |
| 1 | 评分器/Eval-only S1 适配 + 完整性校验 | 0 LLM | 0 | 0 | 0 | 不新增 Agent 业务功能 |
| 2 | **最小公平对照 pilot**：v2 10 任务 × 2 臂（S1 vs M1）× 3 repeats | **60** | **~33.5M** | ~2,109 | **~3.6h** | 先同一模型/预算；确认运行方差 |
| 3 | 消融：M2 vs M3（已有历史但重跑当前源码）+ 1 个门禁消融 × 10 任务 × 2 repeats | 40 | ~22.3M | ~1,406 | ~2.4h | 只在 Phase 2 成功跑通后做 |
| 4 | L2 真实历史 Bug pilot：5 任务 × 2 臂 × 1 repeat | 10 | ~6–10M | ~350–500 | ~2–4h | 需先建 5 个 L2 任务和隔离校验；容器执行 |
| 5 | 扩大与重复：L2 10 任务 × 2 臂 × 2 repeats；v2 5 repeats 终验 | 40–100 | ~25–56M | 按配置 | ~5–8h | 只在 pilot 证明稳定后投入 |

**总预算建议**：

- 最小可发布对照（Phase 2）：**60 runs，约 34M tokens、2,100 次模型调用、4 小时 Agent 时间**（不含人工准备、失败重试和 API 重试）。
- 加消融（Phase 2+3）：**100 runs，约 56M tokens、约 3,500 次模型调用、6–7 小时 Agent 时间**。
- 加 5 个真实历史 Bug pilot（Phase 2+3+4）：**110 runs，约 62–66M tokens、约 7–11 小时 Agent 时间**；真实仓库 token 可能更高。
- 最终 5 次重复全量：以实际 pilot 方差决定，避免一次性盲目扩容。

### 6.2 推荐执行顺序（先小后大）

1. **冻结评分口径与来源哈希（离线）**
   - 固定 `tasks.v2.json` SHA、当前 `src/**/*.py` 指纹、evaluator SHA、模型名/版本、预算、`usage_complete` 规则。
   - 运行 `python scripts/audit_eval_baseline.py --output eval-results/eval-baseline-audit-20261215.json`。
   - 保留 19/20 的历史口径，标注“旧源码/旧 evaluator”。
2. **补 Eval-only 公平臂与统一 Scorer（离线，不调模型）**
   - 复用 `evaluate_agent.run_acceptance`、`evaluate_testrepair_round5` 的契约生成和隔离逻辑，不重写运行框架。
   - 增加 S1（单 Agent + 相同 RepairContract/工具并集/预算）、`patch_only` 隔离评分、独立 diff/scope 审计、统一 result event schema、固定分母/唯一键校验。
   - 若 S1 适配工作量较大，可先用 `AutonomousRunner` 无合同做 S2 pilot，但标签必须写“单 Agent（无合同）”，不能冒充同质对照。
3. **v2 最小公平 pilot（60 runs，Phase 2）**
   - 10 任务 × (S1 vs M1) × 3 repeats；同一模型、工具并集、50 calls / 150 tools / 600s / 900k tokens（或预注册等价预算）；每任务顺序随机化/交错。
   - 输出：DSR、RDSR、HAPR、VPR、FASR、tokens/success、calls/success、p50/p95、tool error rate、Reviewer/Diagnosis 指标、scope/security 指标。
   - 通过条件：60 行完整、唯一、usage 完整；无隐藏验收泄漏；基线校验通过；结果可复现。
4. **消融（40 runs，Phase 3）**
   - 先做 `M2 vs M3`（max_attempts 1/3，当前源码重跑），再做至少一个门禁消融（Reviewer 或 Diagnosis Gate；需 Eval-only 开关）。
   - 只在 Phase 2 显示有方差/收益方向后扩大消融。
5. **L2 真实历史 Bug pilot（5 任务，Phase 4）**
   - 先建 5 个任务：每个必须通过 baseline fail + reference pass + hidden 隔离 + prompt 泄漏检查。
   - 5 任务 × 2 臂 × 1 repeat = 10 runs；容器后端；预算按真实仓库（如 50 calls / 900s / 900k tokens）；先不混入 v2 成功率。
6. **扩展与发布**
   - 若 L2 pilot 有效，再扩到 10–20 任务、2–3 repeats；v2 做 5 repeats 终验。
   - 分别发布 L0/L1/L2/L3 结果；不计算跨层总成功率；保留所有失败与 `usage_complete`。

---

## 7. 最小实现清单（本轮不执行）

本轮已经完成：
- `scripts/audit_eval_baseline.py`（只读离线审计）
- `eval-results/eval-baseline-audit-20261215.json`（审计输出）
- 本文档

后续建议的最小改动（均为 Eval 层，不修改 Agent 业务功能）：

1. **统一 result schema**：`run_id`, `task_id`, `arm`, `repeat`, `model`, `agent_source_sha256`, `evaluator_sha256`, `status`, `metrics`, `visible`, `hidden`, `patch`, `review`, `diagnosis`, `scope`, `usage_complete`。
2. **统一 Scorer**：固定 `N`、唯一键校验、DSR/RDSR/HAPR/VPR/FASR/PCR、效率统计、Wilson/重复方差、token 完整性。
3. **S1 适配器**：单 Agent + 相同 RepairContract/工具并集/预算；不改变 Multi-Agent 行为。
4. **独立审计**：evaluator-side diff 检查 allowed/forbidden paths、测试/配置保护、原项目哈希；`patch_only` 在隔离副本应用非交付候选并只作诊断。
5. **Trace 归一化**：统一 `agent_trace`/`trace` 事件字段，保留本地脱敏原始 Trace；公开报告只输出摘要/哈希。
6. **L2 任务构建与校验器**：复用 `validate_testrepair_benchmark.py`/`evaluate_agent.py` 的隔离和 acceptance 逻辑，增加“历史 fix commit 不进 workspace”“隐藏测试不进 fixture”“参考解仅校验”检查。

本轮未调用真实 LLM；未修改历史 Benchmark；本文件与审计脚本作为独立文档/工具提交，未 push。
