# 可复现评测

这个目录提供评测运行器和任务格式，**不预先宣称真实仓库成功率**。2026-09-17 首轮固定任务集实际结果为 0 / 3，通过数、失败原因和后续修复记录见 [实际评测报告](real_world/RESULTS.md)。
`tasks.example.json` 只演示读取仓库的人工评审任务；它不是泛化能力证明。
`tests/test_evaluation.py` 验证评测程序本身，里面的伪模型结果不计入 Agent 能力评测。

## 默认只检查配置

在项目根目录运行：

```powershell
python scripts/evaluate_agent.py evals/tasks.example.json
```

默认检查 JSON、仓库路径和独立验收测试路径，不导入模型运行时、不调用模型、不执行目标仓库代码。
`--validate-only` 可以显式表达相同行为。

## 配置真实任务

先在项目之外准备固定版本的仓库和独立验收测试，例如：

```text
benchmark/
  tasks.json
  repos/project-at-fixed-revision/
  heldout/add-pagination/test_pagination.py
```

`tasks.json` 示例（替换为自己实际准备并有权使用的仓库）：

```json
{
  "version": 1,
  "tasks": [
    {
      "id": "pagination-001",
      "task_type": "feature",
      "repo": "repos/project-at-fixed-revision",
      "repo_url": "https://example.com/owner/repository",
      "revision": "replace-with-full-commit-id",
      "license": "replace-with-verified-license",
      "question": "Add optional page and page_size parameters to the existing list endpoint. Preserve the response format and old behavior when they are omitted. Reject nonpositive values.",
      "acceptance": {
        "runner": "unittest",
        "source": "heldout/add-pagination",
        "target": "evaluation_tests"
      }
    }
  ]
}
```

- `repo` 和 `acceptance.source` 相对 manifest 所在目录解析，也支持绝对路径。
- `task_type` 支持 `feature`、`fix`、`refactor`、`maintenance`、`understand`。
- 修改类任务必须有独立验收测试；理解类任务没有验收测试时标记 `manual_review`，不生成成功率。
- 测试目录必须位于目标仓库之外，命名为 `test*.py`；`target` 必须是仓库中不存在的相对目录。
- `runner` 仅允许 `unittest` 或 `pytest`，不接受任意 shell 命令。pytest 的插件自动发现关闭；测试若依赖额外插件，需要调整独立测试以在此配置运行。
- 仓库 URL、版本、许可证属于记录字段，运行器不会联网下载，也不会替你核实这些声明。请固定依赖和完整提交版本，保留构建说明。
- 给模型的 `question` 应包含需求及可观察的验收条件，不要包含答案补丁或独立测试内容。

## 显式执行

先安装本项目和被测仓库的依赖、配置模型，再运行：

```powershell
python scripts/evaluate_agent.py C:\benchmark\tasks.json --execute --engine multiagent --output evals/results-multiagent.json
```

可用 `--python C:\benchmark\.venv\Scripts\python.exe` 指定验收测试解释器，`--timeout 120` 限制每次验收进程运行时间。解释器依赖由调用者提前准备；运行器不自动安装依赖。
同一个 --python 也用于 Agent 内部的候选测试，避免两个验证环境不一致。可重复使用 --task TASK_ID 选择固定任务，默认执行 manifest 中全部任务；不指定 --output 时报告写入 eval-results 中带时间戳的文件，保留以往失败。报告会记录模型名称、调用预算、执行参数及实际返回的 token 用量，缺失用量不会推算成真实成本。
`--execute` 会调用模型、消耗额度，并执行受信任仓库的 Python 代码。临时工作副本是文件隔离，不是操作系统安全沙箱；仅对可信仓库运行，第三方不可信代码应在独立容器或虚拟机中评测。

执行流程：

1. 创建两份临时仓库副本，避开原仓库路径，跳过 Git 元数据、虚拟环境、缓存、`.env*`、历史运行状态和符号链接。
2. 在候选副本上运行 Agent。只有 `completed` 或 `needs_review` 的候选补丁会被应用到评测副本；阻塞、失败或耗尽预算的补丁不会被应用。
3. Agent 结束以后才把独立测试复制到基线和候选副本，不把测试路径、内容或运行结果反馈给模型。
4. 分别执行固定验收命令，要求实际执行至少一个未跳过的测试；退出码为零但零测试或全部跳过均不算通过。
5. 保存 JSON 报告，清理临时副本。原仓库文件保持不变，报告路径不能位于原仓库或独立测试目录内。

## 正确解读结果

报告区分模型声称的状态和独立测试结果，包含执行轨迹、运行指标、耗时、改动文件、有限长度的 diff、基线和候选测试输出、超时及错误信息。
模型调用成本只有运行时实际提供了统计时才存在；不要从工具调用次数推算并宣称真实费用。

所有计分任务的基线都必须成功加载测试、实际执行至少一个未跳过的测试、产出有效报告且未超时。发现阶段的导入错误不算有效失败；已加载的测试方法内部因缺少功能而抛出异常可以算行为失败，仍需人工检查原因。
对于 `feature` 和 `fix`，基线还必须未通过，否则标记 `invalid_baseline`：原本通过的任务不能算成功修复。
重构和维护任务的验收测试可以在基线与候选上都通过，也可以通过结构性断言区分前后状态。所有修改类任务还要求实际存在文件变更，未产生补丁不能计为成功；仍应人工检查改动是否符合要求。测试通过只证明这些测试覆盖的行为，不证明需求被完整实现。

报告同时保存 Agent 的 `src/**/*.py` 文件数和聚合 SHA256，用于辨别执行时的实现版本。它与目标仓库的版本和源码指纹分别记录；分享结果时应连同使用的配置和全部任务结果一起保留。

解释类任务应由评审检查文件、符号及回答证据。修改类任务也应检查是否通过改写测试、移除检查或绕过功能“通过”验收。独立测试延迟注入可以防止正常探索直接读取答案，但不抵御有恶意的模型或仓库代码：本机运行器并非防篡改评测平台。

报告成功数时一起报告分母、错误数、无效任务数、任务来源和环境；不要只挑选成功演示。默认评测引擎是 multiagent。可以使用同一任务集、模型与全局预算分别运行 `--engine multiagent`、`--engine autonomous` 和 `--engine legacy` 比较；前两者分别是多 Agent + Skill 和单 Agent 基础工具循环，包含不止编排方式的差异，因此不能把差值完全归因于 Agent 数量。旧流程未提供可应用的有效补丁时应如实记为失败。独立反思开关等尚未支持的对照实验不要声称已经完成。

建议为功能开发、缺陷修复、重构维护分别准备多个真实项目任务，保留失败案例。先固定任务和统计口径，再运行评测、发布实际测得的数据。

## Round-9 评测入口

`evals/testrepair/tasks.v2.json` 是当前冻结的统一任务集（`task_set_version: 2`，10 个可信 Python 修复夹具），不要再与 v1 结果混算。A/B 两臂使用同一 manifest、模型、解释器和总预算：

```powershell
python scripts/evaluate_testrepair_round5.py evals/testrepair/tasks.v2.json --validate-only
python scripts/evaluate_testrepair_round5.py evals/testrepair/tasks.v2.json --execute `
  --arm baseline_single --arm feedback_iterative `
  --max-test-runs 8 --contract-seconds 300 --timeout 120 `
  --output eval-results/round9-v2-ab.json
```

`baseline_single` 只允许 1 个 Attempt，`feedback_iterative` 允许 3 个；基线可见测试、隐藏验收、回归通过、Attempt、模型/工具调用、token、耗时和终止原因都写入结果 JSON。隐藏验收在 Agent 结束后才注入，结果不得只挑成功任务。

2026-11-02 已用 DeepSeek `deepseek-flash` 完成一次完整 A/B（20 行，配置 50 模型步 / 12 Worker 步 / 600 秒）：A 为 10/10，B 为 9/10，两臂合计 **19/20 次严格交付成功**；B 的唯一失败是 `budget_exhausted` 的交付编排失败，按失败计入，不按候选补丁内容补分。原因与逐任务数据见 `eval-results/round9-v2-ab.json` 和最终报告 6.2/7.3 节。两个臂的实际 Attempt 数都是 1，因此这次运行没有验证跨 Attempt 回滚能力。

`evals/round9_multistage/` 是独立的真实反馈探针，不属于 v2 计分：它用来观察模型是否会在首次候选破坏回归测试后，依据结构化反馈回滚或重新修复。它不提供脚本化模型、修复步骤或强制成功。2026-11-02 的真实执行中，`deepseek-flash` 在首次 Attempt 就参数化了共享原语并通过 4/4 可见测试和 6/6 隐藏验收；`修复尝试回滚` 为 0，没有第二 Attempt。因此该次执行**没有**验证真实模型跨 Attempt 能力，结果保存在 `eval-results/round9-multistage-real.json`。

`evals/round9_iteration/` 是 2026-11-03 的跨 Attempt 专项探针（3 个夹具：`quantity-consumers`、`quantity-contract`、`quantity-split`，后者把目标测试与回归测试拆到不同模块）。三次真实 `deepseek-flash` 实验都在首次 Attempt 通过可见测试，回滚数为 0，没有第二 Attempt；跨 Attempt 能力**未验证**。模型调用、token、耗时、Attempt/Reviewer 证据与缺陷修复见 [跨 Attempt 验证记录](../docs/testrepair_iteration_validation.md)。

已提供 [真实仓库小任务集](real_world/README.md)：两个固定上游仓库、三项本地编写的工程任务，包含独立验收和参考解可解性验证。它不是上游 issue 集或 SWE-bench，也不代表整个软件工程任务分布。

## 公开仓库与 evaluator-only 材料

隐藏验收、reference patch、`evals/testrepair/validation-results.json` 等评测者材料已被 `.gitignore` 排除，只保留在本地评测环境。公开克隆可以检查 fixture 结构和可见测试，但不能重放隐藏验收：

```powershell
python scripts/validate_public_benchmark.py
```

该命令不导入 Agent、不调用模型、不执行 fixture 代码，是 GitHub Actions 使用的公开 Benchmark 校验。需要隐藏材料的 `validate_testrepair_benchmark.py` 和 Round-9 真实评测只在本地执行。
