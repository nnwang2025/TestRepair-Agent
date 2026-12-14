# TestRepair Agent — 真实 GitHub 仓库端到端验证记录

日期：2026-11-30（初版）；2026-12-14（最终验收更新）
案例：`pallets/click` issue #2819 / PR #3678
结论：**Docker 容器后端与安全隔离已验证；真实 Click 案例未由 Agent 完成端到端修复交付（最终验收复验未生成补丁、无 Reviewer、无审批；此前一次复验虽有候选补丁，但全量回归失败）。本记录不宣称成功。**

---

## 0. 结论摘要

| 问题 | 结论 |
|---|---|
| Docker 容器后端是否通过真实运行验证 | **是**。`docker info`、`docker run --rm python:3.12-slim`、非 root/禁网/资源限制/只读/超时/fail-closed 均实测。 |
| TestRepair Agent 是否完成真实开源仓库修复 | **否（未完成交付）**。前三次未生成补丁；**第四次复验生成了候选补丁，目标测试与隐藏验收通过，但全量回归 4 个 `test_info_dict` 测试失败，未进入 Reviewer/审批**；**第五次最终验收复验（严格预算）在编辑前因 worker 额度/Token 预算 `blocked`，未生成补丁**。 |
| 真实模型是否自主诊断与修改代码 | **诊断：是**（第二、复验、最终均 validated）；**代码修改：最终复验是**（`src/click/core.py` 候选补丁），但未完成验收/交付。 |
| 补丁是否通过独立验收 | **部分**。候选补丁在一次性隔离副本上：目标 **2/2 通过**，隐藏验收 **4/4 通过**；全量回归 **4 failed / 1831 passed**。任务未 approve/apply，审批状态 `not_applicable`。 |
| 是否存在影响核心业务逻辑的问题 | **是，且已做运行时修复**：`validate_test_imports` 误判、RepairContract/`update_plan` 冲突、Supervisor 状态路由/预算/无进展终止均已修复；确定性 E2E 通过。最终真实复验的 **120s 全量超时已定位为执行器 `-o addopts=` 清空仓库 addopts**，已在 7.3 修复；修复后同一候选约 7.4–8.9s 返回 4 个完整失败。剩余：`test_info_dict` 兼容性/补丁选择与 900k token 预算。 |
| 项目能否最终封版并发布 GitHub | **不能以“真实仓库修复已验证”发布**。离线回归、Docker 后端和确定性状态流转通过；第四次候选补丁目标/隐藏通过但全量回归失败，第五次最终验收未生成补丁、无 Reviewer/审批，必须如实标注。 |

---

## 1. Windows / WSL2 / Docker 安装与验证

### 1.1 主机与虚拟化

| 项 | 结果 |
|---|---|
| Windows | Windows 11 专业版 64-bit，build 26200 |
| CPU | Intel Core i5-14600KF |
| 固件虚拟化 | `VirtualizationFirmwareEnabled=True`、`VMMonitorModeExtensions=True`、SLAT=True |
| 初始管理员状态 | 当前会话非提权；通过 UAC 提权执行安装 |

### 1.2 安装过程

- 初次 `wsl --install` 从微软服务返回 403；改用官方包路径：
  - DISM 启用 `Microsoft-Windows-Subsystem-Linux` 与 `VirtualMachinePlatform`（返回 **3010：需要重启**）。
  - `winget install Microsoft.WSL`：**3.0.5** 成功。
  - `winget install Docker.DockerDesktop`：**4.100.1** 成功。
- 重启后验证通过。

### 1.3 重启后验证

| 命令 | 结果 |
|---|---|
| `wsl --version` | WSL 3.0.5.0；内核 6.18.58.1-1 |
| `wsl --status` | 默认版本 2；存在 `docker-desktop` 发行版 |
| `docker version` | Client/Server 29.9.3；`linux/amd64`；containerd 2.4.2；runc 1.5.3 |
| `docker info` | Docker Desktop / linux / x86_64；20 CPU；约 15.5 GiB |
| `docker run --rm python:3.12-slim python --version` | **Python 3.12.16** |

---

## 2. Docker 安全隔离与第三方代码执行边界

### 2.1 实际容器参数

`ContainerTestBackend` 真实执行时使用：

```text
--network none
--security-opt no-new-privileges
--cap-drop ALL
--pids-limit 128
--cpus 1.0
--memory 512m --memory-swap 512m
--read-only
--tmpfs /tmp:rw,noexec,nosuid,size=64m
--ulimit nofile=256:256
--user 65534:65534
-v <candidate>:/workspace:ro
-w /workspace
```

### 2.2 隔离验证（4 个容器内测试全部通过）

在 `testrepair-pytest:3.12` 镜像中运行受控测试，结果：

| 验证 | 结果 |
|---|---|
| 非 root | `os.getuid() == 65534` 通过 |
| 禁网 | 连接 `1.1.1.1:53` 抛 `OSError` |
| cgroup 资源上限 | `memory.max <= 512MiB`、`pids.max <= 128`、`cpu.max` 约 1 CPU |
| 只读 | 写 `/sandbox-proof`、`/workspace/sandbox-proof` 均失败 |
| 超时 | `timed_out=True`、`success=False`，容器清理 |
| fail-closed | 指定不存在的 Docker：`SandboxUnavailableError`，`checks_recorded=0`，**没有回退 local-trusted** |

### 2.3 镜像依赖的真实限制

`python:3.12-slim` 自带 `unittest`，但**不含 `pytest`**。项目现有容器集成测试硬编码该镜像并运行 pytest，在 Docker 可用时失败：

```text
/usr/local/bin/python: No module named pytest
```

处理：

- 真实 Click 案例使用自建镜像 `testrepair-pytest:3.12`（`python:3.12-slim` + `pytest 8.4.2`），并额外构建了含 `less` 的尝试（apt 源临时 502 未完成；该问题不影响本案例）。
- 项目容器集成测试改为在 `python:3.12-slim` 中使用 `unittest` 验证真实容器路径；pytest 容器路径由真实 Click 案例验证。
- `.env.example` 已注明：容器镜像必须包含目标项目的测试依赖。

---

## 3. 真实仓库与 Bug

| 项 | 内容 |
|---|---|
| 仓库 | https://github.com/pallets/click |
| Bug 来源 | issue #2819 “help not resolving automatically”：https://github.com/pallets/click/issues/2819 |
| 修复 PR | #3678 “Fix parsing when a parameter is named `help`”：https://github.com/pallets/click/pull/3678 |
| 官方修复 commit（仅评测侧，未提供给 Agent） | `b67832c2167e5b0ff6764a8c04a0a9087e697b5a` |
| Agent 使用的修复前 commit | `8c1a0a7abbc1c36f70d1f65f3604acc46c5ce6ab`（`b67832c^1`） |
| 缺陷摘要 | 用户参数/选项的 storage name 为 `help` 时，与自动 `--help` 选项共享 dest；正常值被当作布尔值，解析失败 |
| 可见目标测试 | `tests/test_help_name_collision.py`（从公开 issue 行为编写，不包含官方修复代码） |
| 回归范围 | `tests/`（移除与容器环境无关的 `test_echo_via_pager.py`，因为它依赖镜像中的 `less`；该文件与 Bug 无关，未计入验收） |
| 可写路径 | `src/click` |
| 隐藏验收 | 4 个行为测试：argument/option storage name 为 `help`、自定义 help flag、用户选项复用 `--help`；不放入 Agent 可见仓库 |

### 3.1 修复前失败复现

在隔离容器中（pre-fix 副本）：

```text
2 failed, 1833 passed, 24 skipped, 1 xfailed
FAILED test_argument_named_help
FAILED test_option_storage_named_help

AssertionError: Usage: cli [OPTIONS] HELP
Error: Invalid value for '--help': 'value' is not a valid boolean.
```

隐藏验收 pre-fix：**3 failed, 1 passed**。

### 3.2 官方参考修复的可解性验证（评测侧）

使用官方修复 commit 在隔离容器中验证：

```text
1843 passed, 24 skipped, 1 xfailed
隐藏验收：4 passed
```

该步骤只证明案例可解、测试有效；官方修复未提供给 Agent。

---

## 4. Agent 正式运行记录

### 4.1 运行环境

| 项 | 值 |
|---|---|
| 入口 | 现有 FastAPI `/tasks` API + 单 Worker（`create_app(start_worker=True)` + TestClient） |
| 引擎 | `multiagent` + `RepairContract` |
| 模型 | 真实 `deepseek-chat`（DeepSeek OpenAI 兼容端点） |
| 容器后端 | `container` / `testrepair-pytest:3.12` |
| 原始仓库 | `agent_root/click`，修复前 revision `2b48d132...` |
| 原始副本修改 | 前三次运行结束时 `candidate_scope.files=[]`、`protected_tests_changed=[]`；最终复验任务项目未 approve/apply；**审批前未修改** |
| 上游克隆 | `upstream/click` 全程 clean；未修改 |

### 4.2 第一次运行（完整角色 + 600s）

- 任务：`click-help-collision-ae50f172`
- 预算：`AGENT_MAX_STEPS=50`、`AGENT_WORKER_MAX_STEPS=12`、`AGENT_MAX_SECONDS=600`
- 结果：**timed_out**
- 模型/工具：47 次模型调用、76 次工具调用、10 次工具错误
- Token：**654,646**（prompt 647,033 / completion 7,613）
- 角色：
  - coordinator 5 calls / 5 tools
  - planner 12 calls / 24 tools，因 worker 调用预算耗尽未 report
  - explorer 19 calls / 35 tools（第一次 h2 失败；第二次 h3 成功给出正确根因）
  - engineer 11 calls / 12 tools，最终被取消
  - reviewer 0
- 诊断/Attempt/补丁/审批：**全部为空**
- 关键失败：工具层 `validate_test_imports` 将 Click 的 `tests/typing/` 测试夹具目录误判为 runner shadowing。engineer 尝试了 7 种目标路径，全部返回：

```text
ValueError: Test runner import shadowing is not supported: tests\typing
```

因此无法运行目标测试、无法提交 diagnosis、无法编辑；600s 预算耗尽。

### 4.3 确定性工具缺陷与修复

修复：`validate_test_imports` 仍检查 `root` 与 `root/src` 的模块/包，测试目录只检查**模块文件**，允许 `tests/typing/` 这类测试夹具目录。

- 新增回归测试：`tests/test_check_integrity.py::test_test_fixture_directory_named_like_stdlib_is_allowed`
- 修复后 Agent 真实 `run_check` 在容器中运行 Click 目标测试成功返回 2 个结构化失败（不再是 shadowing 错误）。
- 全量离线回归：**309 passed, 1 skipped**（skip 为 Windows 符号链接权限；真实容器集成测试已改为 unittest 并通过）。

### 4.4 第二次运行（有界重试 + 24 calls / 360s）

- 任务：`click-help-collision-retry-0efc48ea`
- 目的：在 1M total token 预算内完成同一真实 Bug；不改变验收标准。
- 路由：任务目标要求跳过 planner/explorer，直接委派 engineer；这是预算控制，不是验收放宽。
- 结果：**budget_exhausted**
- 模型/工具：24 次模型调用、29 次工具调用、7 次工具错误
- Token：**399,142**（prompt 395,298 / completion 3,844）
- 角色：
  - coordinator 3 calls / 3 tools
  - planner / explorer idle
  - engineer 21 calls / 26 tools（两次委派：h1 12 calls 未 report；h2 9 calls 被共享预算中断）
  - reviewer idle
- 诊断：**d1 validated**
  - target test IDs：`tests.test_help_name_collision::test_argument_named_help`、`...::test_option_storage_named_help`
  - suspected file：`src/click/core.py`
  - 根因：自动 help option 从 `--help` 派生 storage name `help`，与用户同名参数冲突；建议给自动 help option 使用私有内部名
- Attempt / 补丁 / 审批：**全部为空**

### 4.5 已修复：RepairContract 诊断与 `update_plan` 写入门禁冲突

engineer 已获得 validated diagnosis，随后尝试编辑；4 次 `replace_text` / `invoke_skill` 均返回：

```text
ValueError: Call update_plan before editing files
```

原因：

- `EngineeringTools._editable` 要求 `self.plan` 非空才允许写入。
- engineer 的角色工具集中**没有** `update_plan`；`update_plan` 只属于 planner。
- 本次运行按预算要求跳过了 planner；即使不跳过，第一次运行的 planner 也因 worker 预算耗尽未 report。
- `submit_repair_strategy(update_plan)` 是修复反馈决策，不等同于 `EngineeringTools.update_plan`，不能建立 `self.plan`。
- 因此，在 planner 未成功建立 plan 的情况下，contract 诊断授权了写入，但通用写入门禁仍拒绝，且错误提示要求 engineer 调用一个它没有的工具。

这不是容器/安全门禁失败，也不是模型没有诊断；是 **RepairContract 流程与通用 plan 门禁的集成冲突**。

修复（最小、保留安全约束）：

- 诊断经 contract 验证后，`EngineeringTools.submit_diagnosis` 在 `self.plan` 为空时生成 runtime-owned contract plan，验收条件来自 trusted contract；planner 已建立的 plan 不被覆盖，planner 仍可 `update_plan` 修订。
- `_editable` 在 contract 模式下不再要求 engineer 调用它没有的 `update_plan`；没有诊断时由 repair gate 返回精确的 `diagnosis_required`，而不是误导性的计划错误。
- 未改变 engineer 角色权限、contract allowed/forbidden/test 门禁、Reviewer 批准门禁或 finish 门禁。
- 新增 4 个确定性回归测试：有效诊断 → plan 建立 → 合法编辑；无诊断 → `diagnosis_required`；planner plan 优先；无诊断反复编辑 → 受控 `blocked`、无 patch、无 Attempt。
- 全量离线回归：**309 passed, 1 skipped**。

### 4.6 修复后真实复验（55 calls / 900s，仅一次）

- 任务：`click-help-collision-validation-e9f6c9b4`
- 配置：`AGENT_MAX_STEPS=55`、`AGENT_WORKER_MAX_STEPS=12`、`AGENT_MAX_SECONDS=900`；完整多角色流程，真实 `deepseek-chat`，`container` 后端。
- 结果：**budget_exhausted**（738.1s）
- 模型/工具：55 次模型调用、85 次工具调用、4 次工具错误
- Token：**890,577**（prompt 880,190 / completion 10,387）
- 角色：
  - coordinator 7 calls / 7 tools
  - planner 12 calls / 21 tools，未 report
  - explorer 12 calls / 24 tools，未 report
  - engineer 24 calls / 33 tools（h3 12 calls 未 report；h4 6 calls 只提交诊断报告；h5 6 calls 提交 diagnosis 后被共享预算中断）
  - reviewer 0
- 诊断：**d1 validated**（h5 末尾），根因正确；结果中的 `plan` 已是 runtime-owned contract plan（`version=1`，验收条件为 contract target/regression + no test changes），说明 plan seed 修复生效；但**没有剩余模型调用执行编辑**。
- Attempt / 补丁 / Reviewer / 审批：**全部为空**。
- 关键观察：
  - h4 engineer 的报告明确为 “Diagnostic only, no edits made”；协调者把 engineer 用于 diagnostic-only 委派，h5 才真正实现，此时共享预算已耗尽。
  - planner 与 explorer 各耗尽 12 次 worker 预算且未 report；协调者没有及时转为工程实现。
  - 这不是 `update_plan`/plan seed 门禁失败；该路径已通过确定性测试。失败归因是 **协调者预算/路由**。
- 基于这次真实证据，已在 `multiagent.py` 增加 coordinator/engineer 角色指引：contract run 中优先一次 engineer 实现，避免 diagnostic-only engineer 与重复 planner/explorer，保留预算给工程与审查。该指引在唯一一次复验之后加入，**尚未经过真实模型复验**。

### 4.7 成本汇总

| 项 | 第一次 | 第二次 | 修复后复验 | 合计 |
|---|---:|---:|---:|---:|
| 模型调用 | 47 | 24 | 55 | **126** |
| 工具调用 | 76 | 29 | 85 | **190** |
| 输入 tokens | 647,033 | 395,298 | 880,190 | 1,922,521 |
| 输出 tokens | 7,613 | 3,844 | 10,387 | 21,844 |
| 总 tokens | 654,646 | 399,142 | 890,577 | **1,944,365** |
| 运行耗时 | 603.6s | 302.4s | 738.1s | ~1,644s |

- 复验使用单独的 55-call / 900s 有界预算；已用尽，**不再重试**。
- 第四次真实复验另计：48 model calls / 61 tool calls / 903,683 tokens / 822.5s；900k token 阈值触发。
- 第五次最终验收复验另计：48 model calls / 60 tool calls / 916,768 tokens / 434.85s；900k token 阈值触发，无补丁。
- 五次合计约 222 model calls / 311 tool calls / 3,764,816 tokens。
- 运行时 `cost=None`，未配置单价；本记录不伪造货币金额。

---

## 5. 目标/回归/独立验收结果

| 验收项 | 结果 |
|---|---|
| 修复前目标测试 | 2 failed（已在容器中复现） |
| 修复前全量回归 | 1833 passed, 24 skipped, 1 xfailed（仅目标 2 failed） |
| 修复前隐藏验收 | 3 failed, 1 passed |
| 官方参考修复全量 | 1843 passed, 24 skipped, 1 xfailed |
| 官方参考修复隐藏验收 | 4 passed |
| Agent 候选补丁 | **最终复验有**：`src/click/core.py`（candidate revision `3a66a4c6...`）；任务 status `failed`、approval `not_applicable` |
| Agent 候选补丁目标测试 | **2 passed / 2**（一次性隔离副本） |
| Agent 候选补丁全量回归 | **4 failed / 1831 passed**（`test_info_dict`；一次性隔离副本） |
| Agent 补丁独立隐藏验收 | **4 passed / 4**（一次性隔离副本；未 approve/apply 任务） |
| Agent 自身全量测试 | 运行当时 **120s 超时**（执行器 `-o addopts=` 清空 repo addopts；7.3 已修复；修复后同一候选约 7.4–8.9s 返回 4 个完整失败） |
| Reviewer 结论 | **未运行** |
| 人工审批状态 | **无人工批准**；approval `not_applicable`；未 approve/apply |
| 审批前原始副本 | revision 未变、`candidate_scope.files=[]`、source fingerprints 未变 |
| 上游原始仓库 | 未被修改 |

---

## 6. 失败归因

| 运行 | 主要归因 | 说明 |
|---|---|---|
| 第一次 | **工具**（主因）+ 运行时时间预算 + 模型过度探索 | `validate_test_imports` 误判 `tests/typing/`，目标测试完全无法运行；engineer 反复重试不同路径，600s 耗尽。模型已由 explorer 给出正确根因。 |
| 第二次 | **模型/Agent 预算管理**（主因）+ RepairContract/`update_plan` 门禁冲突 + 运行时 24-call 预算 | 目标测试已能运行，diagnosis 已 validated；engineer 的编辑被 `update_plan` 门禁拒绝，而它没有该工具；21 次调用后共享预算耗尽。 |
| 修复后复验 | **协调者预算/路由**（主因） | plan seed/`update_plan` 门禁已修复且确定性测试通过；但 planner/explorer 各耗尽 12 次未 report，协调者又做了 diagnostic-only engineer 委派，h5 才提交 diagnosis，已无调用编辑或审查。 |
| 容器/安全门禁 | **不是失败原因** | 非 root、禁网、资源限制、只读、超时、fail-closed 均通过；没有发生未授权写入。 |
| 验收标准 | **未放宽** | 目标/回归/隐藏验收与 pre-fix/reference 均未调整。 |

---

## 7. 发现的问题与修复

### 已修复

1. **`validate_test_imports` 误判测试夹具目录**（确定性工具缺陷）
   - 文件：`src/runtime/engineering_tools.py`
   - 修复：测试目录只检查模块文件，允许 `tests/typing/` 这类夹具目录；`root`/`root/src` 的 runner/stdlib shadow 检查保留。
   - 回归：`tests/test_check_integrity.py`；离线全量 **309 passed / 1 skipped**。
2. **RepairContract 诊断与 `update_plan` 写入门禁冲突**（确定性集成缺陷）
   - 修复：validated diagnosis 会在没有 planner plan 时生成 runtime-owned contract plan；`_editable` 在 contract 模式下不再要求 engineer 使用 planner-only 的 `update_plan`，无诊断时返回精确的 `diagnosis_required`。planner plan 优先，所有 contract/Reviewer/finish 门禁保持不变。
   - 回归：`tests/test_diagnosis_gate.py` 新增 4 个测试；全量 **309 passed / 1 skipped**。
3. **容器集成测试默认镜像缺 pytest**
   - 文件：`tests/test_test_execution.py`、`.env.example`
   - 修复：真实容器集成测试改用 `python:3.12-slim` 自带的 unittest；`.env.example` 说明镜像必须包含项目测试依赖。
   - 真实 pytest 容器路径已由 Click 案例验证（目标测试 2 failed、reference 1843 passed、隐藏 4 passed）。
4. **协调者预算/路由指引**（基于复验证据的跟进修复）
   - 文件：`src/runtime/multiagent.py`
   - 修改：coordinator/engineer prompt 明确 contract run 中优先一次 engineer 实现，避免 diagnostic-only engineer 和重复 planner/explorer，保留预算给工程与 Review。
   - **注意**：该指引在唯一一次复验之后加入，尚未经过真实模型复验。

### 事后专项修复（2026-12-14）

真实 Trace 暴露的协调者预算/路由问题已在运行时修复，见 7.1；真实模型复验尚未重新执行。

### 仍未验证

1. **真实仓库下的协调者预算/路由（真实模型）**
   - 运行时已加入状态驱动路由、探索上限、交付保留额和无进展终止；确定性 E2E 通过。真实模型是否会按新的路由完成编辑仍待一次有界复验；不能用 Prompt 改写代替该验证。
2. **默认镜像与 pytest/项目依赖**
   - `.env.example` 默认 `python:3.12-slim` 不含 pytest；真实 pytest 项目必须构建带依赖的镜像。已在注释中说明，但未改变默认镜像。

---

## 7.1 事后专项修复：Supervisor 状态驱动路由与预算

### 7.1.1 真实 Trace 归因

修复前唯一一次真实复验（55 calls / 900s）：

- planner 12 calls、explorer 12 calls，均未 report；
- 协调者把 engineer 用于 h3/h4 的 diagnostic-only 委派，h5 才提交 validated diagnosis；
- diagnosis 提交时共享预算已耗尽，engineer 24 calls 仍无 Attempt/编辑；
- reviewer 0 calls，无补丁/审批。

根因不是 `RepairContract`/`update_plan`（该门禁已修复并在复验结果中生成 contract plan），而是：

1. Supervisor 没有在 validated diagnosis 后强制进入 Engineer 编辑/测试；
2. 前期 planner/explorer/诊断委派没有探索上限与交付保留额；
3. 重复 diagnostic-only 委派没有运行时无进展终止。

### 7.1.2 运行时修改（`src/runtime/multiagent.py`）

- **诊断阶段同步**：记录 diagnosis 阶段起点；rollback 使 diagnosis 失效后重置，保留有界重新诊断能力。
- **探索上限**：pre-diagnosis planner/explorer 的共享模型调用上限为
  `max(6, min(2 * max_worker_steps, max_steps // 3))`；超出时拒绝委派并明确提示转 Engineer 诊断，而不是继续消耗预算。
- **交付保留额**：contract run 预留 `min(max_worker_steps, 12) + 5` 次调用给工程实现与 Review；探索委派不能耗尽它。
- **状态驱动路由**：
  - 有 validated diagnosis 且无 Attempt：planner/explorer 被拒绝，必须 delegate Engineer 编辑/测试；
  - Attempt 已 passed 且无当前 approval：只允许 Reviewer；只有 Reviewer `revise/blocked` 后才允许 Engineer 纠错；
  - Reviewer 在无 passing Attempt 时被拒绝，避免过早审查；
  - 有 Attempt 后（如失败/回滚）允许有界 replan/re-diagnosis，保留重新诊断能力。
- **Engineer diagnostic-only 报告门禁**：存在当前失败测试报告、但无 validated diagnosis 时，Engineer 的 `report` 被拒绝并提示先 `submit_diagnosis`；不能把 diagnostic-only 报告当作推进。
- **无进展终止**：连续 3 次委派没有 plan/diagnosis/attempt/workspace revision/test 进度时，以 `blocked` 终止，不继续烧预算。
- **可观测性**：`public_state.orchestration` 暴露 phase、next_action、allowed_delegations、exploration 剩余/上限、delivery reserve；`metrics.delegations_by_role`、`no_progress_delegations` 写入结果。
- 未改变 Engineer 工具权限、RepairContract allowed/forbidden/test 门禁、Reviewer 批准或 finish 门禁。

### 7.1.3 状态流转

```text
无 diagnosis
  -> Engineer 直接诊断，或最多一个有界 Planner/Explorer 探索
  -> validated diagnosis
  -> runtime seed contract plan（无 planner plan 时）
  -> Engineer 编辑 allowed paths + 目标/回归测试
  -> Attempt passed
  -> Reviewer 独立 diff + 自己的测试报告 + 契约覆盖
  -> approval current
  -> finish(completed)
```

- 失败 Attempt / rollback：diagnosis 失效，允许有界 replan/re-diagnosis；旧 approval/测试报告不可跨 revision 复用。
- 预算不足：探索被拒绝，保留工程/Review 额度；仍无法推进时 `finish(blocked)`。
- 连续无进展：运行时 `_StopRun("blocked", ...)`，不产生补丁。

### 7.1.4 确定性 E2E 与角色调用对比

新增 `tests/test_orchestration_budget.py`（5 个测试，全部通过）：

| 场景 | 结果 | 角色/委派 |
|---|---|---|
| 有效诊断→plan→编辑→测试→Reviewer→finish | **completed**，pending patch `calc.py`，Attempt passed，approval approved，plan version 1 | coordinator 4 calls；planner 0；explorer 0；engineer 9 calls / 1 委派；reviewer 3 calls / 1 委派 |
| validated diagnosis 后、首次编辑前误委派 planner | planner 被拒绝；随后 engineer 编辑/测试完成 | planner 0 calls；engineer 2 委派；最终 completed |
| 失败 Attempt 后重规划 | planner 被允许，plan 更新，Attempt failed，受控 blocked | planner >0 / 1 委派；无 completed |
| 预算不足 | 探索委派在 worker 启动前被拒绝，受控 blocked，无 patch | planner 0 calls / 0 委派 |
| 连续无进展委派 | 3 次后运行时 blocked 终止，无 patch | planner 3 calls / 3 委派；no_progress=3 |

修复前真实复验 vs 修复后确定性流程：

| 指标 | 修复前真实复验 | 修复后确定性 E2E |
|---|---|---|
| planner/explorer 调用 | 12 / 12 | 0 / 0（按需） |
| engineer 委派/调用 | 3 委派 / 24 calls，无编辑 | 1 委派 / 9 calls，完成编辑与测试 |
| reviewer | 0 | 1 委派 / 3 calls，approved |
| 结果 | budget_exhausted，无 patch | **completed**，pending patch |
| 计划 | 诊断末尾才 seed | 诊断即 seed，version 1 |
| 预算终止 | 共享预算耗尽 | 探索上限/保留额/无进展门禁 |

全量回归：**309 passed, 1 skipped**（skip 为 Windows 符号链接权限；Docker 真实容器测试通过）。编排修复轮未运行真实 LLM；最终真实复验见 7.2。

### 7.1.5 是否具备再次执行 Click 真实仓库验收的条件

**该条件已于 2026-12-14 的最终复验（7.2）执行。** 最终结果：产生候选补丁、目标 2/2、隐藏 4/4，但全量回归 4 失败、无 Reviewer/审批。以下为执行前的条件记录。

**当时具备条件，但尚未完成。** 代码层已具备：

- validated diagnosis 后强制 Engineer 方向；
- 探索上限 + 交付保留额；
- diagnostic-only report 门禁 + 无进展终止；
- 完整确定性状态流转与全量回归；
- Docker 容器隔离已验证。

仍需一次有界真实模型复验来确认模型会遵守新的状态路由并实际编辑/通过 Reviewer；本轮按要求未运行真实 LLM，也没有放宽验收标准。建议复用同一 Click 案例、同一容器/模型配置，使用明确的调用/时间上限；若仍失败，应按 Trace 归因，而不是放宽验收。

---

## 7.2 最终真实复验（2026-12-14）

任务：`click-help-collision-final-1a89ad80`。这是 7.1.5 所述条件下的唯一一次最终真实复验。

### 7.2.1 配置与总览

- 案例：同一 `pallets/click` / issue #2819 / 修复前 Commit `8c1a0a7`
- 目标/回归/隐藏验收：与之前完全一致，未修改标准
- 模型：真实 `deepseek-chat`
- 后端：Docker `container` / `testrepair-pytest:3.12`
- 预算：55 calls / 900s；并启用 **900,000 reported tokens 硬停止阈值**
- 结果：**failed**（822.5s）
- 模型调用：48（metrics；47 次有 usage 回报），工具调用 61，5 次测试运行
- Token：**903,683**（prompt 895,012 / completion 8,671）；阈值触发，`stopped=True`
- 角色：coordinator 8；engineer 40（4 次委派）；planner/explorer/reviewer 0
- 终态：`failed`，termination 包含 `Reported token budget exceeded: 903683 >= 900000`；approval `not_applicable`

### 7.2.2 编排表现

- 新 Supervisor **没有委派 planner/explorer**（0/0）；validated diagnosis 后直接让 engineer 编辑。
- engineer 4 次委派：
  - h1 blocked（worker 额度耗尽，无报告）；
  - h2 done（只提交诊断，未编辑）；
  - h3 blocked（worker 额度耗尽）；
  - h4 blocked（**产生真实补丁**，但全量回归超时）。
- diagnosis `d1` validated，根因正确；runtime contract plan 已建立；attempt `a1` 编辑 `src/click/core.py`。
- 新路由优化在真实模型下**部分得到验证**：消除了重复 planner/explorer，diagnosis 后进入 Engineer 编辑；但未完成 Reviewer/审批。

### 7.2.3 补丁与测试

候选补丁（唯一文件）：

```text
src/click/core.py
-            help_option(*help_option_names)(self)
+            help_option(*help_option_names, "click_auto_help")(self)
```

- candidate revision：`3a66a4c6...`（与数据库中记录一致）
- 目标测试：**2 passed / 2**（容器内）
- Agent 自身全量回归：两次 `pytest tests` 均在 **120s**（`run_check` 上限）超时，进度约 69%
- 独立验收（一次性副本 `final_candidate`，未 approve/apply 任务）：
  - 目标：**2 passed**
  - 全量：**4 failed, 1831 passed, 24 skipped, 1 xfailed**（5.46s）
  - 隐藏验收：**4 passed / 4**
- 全量失败测试：
  - `tests/test_info_dict.py::test_command[Command]`
  - `tests/test_info_dict.py::test_command[Group]`
  - `tests/test_info_dict.py::test_command[Nested Group]`
  - `tests/test_info_dict.py::test_context`
- 失败原因：Agent 选择了内部 storage name 方案（`click_auto_help`），该名称进入了 `to_info_dict()` 输出；pre-fix 的 `test_info_dict` 期望旧输出。官方修复 commit 同时更新了 `tests/test_info_dict.py`；但也可以选择 source-only 方案（例如 `expose_value=False` 时跳过参数/来源 bookkeeping）避免 info dict 变化。**该具体补丁**在“不修改测试标准”下无法通过全量回归；案例本身可能仍有 source-only 解，Agent 没有选择它。本轮不修改测试、不重试。

### 7.2.4 Reviewer / 审批 / 任务状态

- Reviewer：**未运行**
- 人工审批：**无**；approval `not_applicable`
- 任务项目：**未 approve/apply**；`agent_root/click` 保持 pre-fix 原状
- 上游 clone：未修改
- 失败阶段：engineer 的全量回归执行（120s 超时；根因是执行器 `-o addopts=` 清空 repo addopts，7.3 已修复）→ attempt 失败 → 继续重试 → 900k token 阈值触发 → coordinator 调用失败 → 任务 failed。修复后同一候选约 7.4–8.9s 返回 4 个完整失败，说明超时不再是运行时阻断。

### 7.2.5 最终判断

- **是否真正产生补丁：是**（`src/click/core.py`，行为上目标与隐藏验收通过）。
- **目标测试：通过 2/2。**
- **回归测试：不通过**（4 个 `test_info_dict` 失败；Agent 自身全量运行超时）。
- **Reviewer：未完成。**
- **独立隐藏验收：通过 4/4**（在一次性隔离副本上；未 approve/apply 任务）。
- **编排优化是否在真实模型下得到验证：部分验证。** 它确实消除了 planner/explorer 重复探索，并在 validated diagnosis 后进入 engineer 编辑，产生了补丁、目标与隐藏验收；但未完成全量回归、Reviewer 和人工审批。剩余问题不是重复诊断，而是 `test_info_dict` 测试标准与修复冲突、全量测试超时和 900k token 预算。
- 若要继续该案例，应让 Agent 选择不改变 info dict 的 source-only 修复（或把官方测试更新作为案例的一部分）；全量测试 120s 超时已定位为测试执行器缺陷并在 7.3 修复。本轮不修改测试标准、不重试。

---

## 7.3 测试执行器专项排查与修复（不调用 LLM）

### 7.3.1 根因：`-o addopts=` 清空了仓库的测试范围

复现对比（同一候选补丁，同一容器镜像）：

| 项 | Agent `run_check` 命令 | 独立全量命令 |
|---|---|---|
| pytest 参数 | `-q --tb=short --color=no -p no:cacheprovider -o addopts= --junitxml=/reports/report.xml -- /workspace/tests` | `-q -p no:cacheprovider tests` |
| 仓库 addopts | **被 `-o addopts=` 清空** | 生效：`addopts = "-m 'not stress'"` |
| 实际测试范围 | 1835 个常规测试 **+ 30,000 个 stress 测试** | 1860 个常规测试；30,000 stress **deselected** |
| 结果 | 120s 超时（约 69%），rc 124 | 5.46–7.31s 完成，4 failed / 1831 passed |
| JUnit | `/reports` 主机 bind mount | 无 |
| 资源 | 1 CPU / 512MB / tmpfs 64MB | 同一镜像；tmpfs 256MB |

**根因：** `LocalTrustedBackend` 与 `ContainerTestBackend` 的 pytest 命令都硬编码 `-o addopts=`，本意是中和仓库 addopts；它同时清掉了 Click 合法的 `-m 'not stress'`，导致 30,000 个 stress 测试被实际执行，120s 超时。独立断言、依赖、镜像、候选内容相同；差异由该参数造成。JUnit/`/reports`、tmpfs 大小是次要差异，不是主因。

### 7.3.2 失败反馈问题

- 修复前：`run_check("tests")` 返回 `test_report.status=timeout`、`timed_out=True`、`failures=[]`、`output_tail` 只有 69% 的进度点；Engineer 看不到 4 个真实失败，连续重试全量套件，随后 900k token 阈值触发。
- 修复后（同一候选补丁，`execute("run_check", {"kind":"pytest","target":"tests"})`）：
  - `timed_out=False`，耗时 **8.64s**（最终复检 7.44s），`test_report.status=failed`；当时 `tests_run=1831`，计数修正后为 **1835**；
  - **4 个完整失败**通过结构化报告返回：`tests/test_info_dict.py` 的 `test_command[Command]`、`[Group]`、`[Nested Group]`、`test_context`；
  - `output_tail` 包含完整 short summary；Engineer 可以据此采取行动，而不是盲目重试。

### 7.3.3 `test_info_dict` 4 项失败的性质

- 这些失败由 Agent 候选补丁把自动 help option 的内部 name 从 `help` 改为 `click_auto_help` 引起；该 name 出现在公开 introspection API `to_info_dict()` 中。
- 相对于官方 PR（同步更新 `tests/test_info_dict.py`），这是**被接受的预期输出变更**；相对于 pre-fix 可见测试标准，它是**真实的兼容性回归**（Agent 不得编辑测试）。二者不矛盾。
- 该 bug 存在 source-only 修复路径（例如 `expose_value=False` 时跳过参数/来源 bookkeeping），可保持 info dict 不变并同时通过目标、隐藏与全量回归；Agent 选择了内部名方案，因此该具体补丁不能通过全量回归。
- 这**不是测试执行器缺陷**，不能通过修改/放宽 `test_info_dict` 来解决；本轮未改测试标准。

### 7.3.4 实际修改与离线验证

- `src/runtime/test_execution.py`：移除 `LocalTrustedBackend` 与 `ContainerTestBackend` pytest 命令中的 `-o addopts=`；保留 `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`、`validate_test_imports`、容器隔离/资源限制/非 root/禁网，未放宽安全门禁。
- 新增回归测试：
  - `test_pytest_commands_preserve_repository_addopts`（local/container 命令均不再包含 `addopts=`）
  - `test_pytest_repository_addopts_marker_scope_is_honored`（`-m 'not stress'` 生效，stress 测试不执行）
  - `test_pytest_tests_run_counts_passed_and_failed`（`tests_run` 必须统计 passed+failed）
  - `test_repository_pytest_filter_cannot_hide_contract_target`（仓库 `-k 'not test_add'` 不能隐藏契约目标；`acceptance_status` 不通过）
- 离线候选验证：同一 `final_candidate` 通过 `EngineeringTools.run_check("pytest","tests")` 在容器内 **8.92s** 返回 4 个完整失败，无超时：
  - `tests_run=1835`、`tests_collected=1860`、`passed=1831`、`failed=4`、`skipped=25`
  - pytest 汇总为 `24 skipped + 1 xfailed`；报告将 xfail 计入 skipped（25），总数 1835+25=1860，统计一致
  - 修复前 `run_check` 只解析 “N passed”，会把同样的运行报告为 `tests_run=1831`；已改为以结构化报告为准
- `pytest` 配置不能绕过 RepairContract：仓库 `addopts = "-k 'not test_add'"` 会隐藏目标测试，`acceptance_status` 报 missing selector，不满足；新增确定性测试覆盖。
- 全量离线回归：**309 passed, 1 skipped**。
- 本轮未调用 LLM，未修改 `evals/`，未 approve/apply 任务，未 commit/push。

### 7.3.5 是否仍存在阻断 Agent 完成真实仓库修复的运行时问题

- **本次发现的执行器超时缺陷已修复**：Agent 现在能在约 7–9 秒内拿到全量回归的 4 个完整失败，不再因清空 repo addopts 跑 30,000 stress 测试而超时。
- **仍存在非运行时问题**：Agent 的具体补丁选择（内部 help name）导致 `to_info_dict` 兼容性回归；需要模型选择 source-only 修复。另有 900k token 预算/全量测试重试成本。
- 因此，**测试执行器/失败反馈层面不再阻断看到真实失败**；是否完成真实修复取决于 Agent 是否能选择兼容的 source-only patch，以及 Reviewer/审批门禁。若重新执行真实模型，应使用同一候选/case 和新的执行器修复；本轮不追加真实模型实验。

---

## 7.4 最终验收复验（2026-12-14，严格预算）

任务：`click-help-collision-acceptance-43d471e8`。同一 `pallets/click` / issue #2819 / 修复前 Commit，同一目标与回归标准；真实 `deepseek-chat`，Docker `container` 后端；预算 55 calls / 900s / 900,000 reported tokens；仅一次，不重试、不 approve/apply、不修改测试。

### 7.4.1 离线前置检查（不调用 LLM）

- 执行器修复后，对此前候选 `final_candidate` 运行全量 `pytest tests`：**7.44s**（pytest 自报 5.99s），collected **1860**，`tests_run=1835`，passed **1831**，failed **4**，skipped **25**；4 个 `test_info_dict` 失败完整可见，不再 120s 超时。
- 输出包含 `30000 deselected`，说明仓库 `addopts`（`-m 'not stress'`）被保留；`tests/test_diagnosis_gate.py` 中的契约过滤测试通过，仓库 pytest 配置/`-k` 不能隐藏 contract target。
- 离线定向回归：`tests/test_diagnosis_gate.py tests/test_test_execution.py tests/test_orchestration_budget.py` → **39 passed**。
- 离线全量回归：**309 passed / 1 skipped**。

### 7.4.2 运行总览

- 任务状态：**`blocked`**；耗时 **434.85s**（未到 900s）
- 模型调用：**48**（47 次有 usage 回报）；工具调用 **60**；测试运行 **1**（仅目标基线）
- Token：**916,768**（prompt 908,466 / completion 8,302）；900,000 阈值触发，`stopped=True`；42 次上下文压缩；最大上下文 79,821 字符
- 角色：coordinator **8**；engineer **40**（5 次委派）；planner / explorer / reviewer **0**
- 终止：`Repeated worker delegations without plan/diagnosis/attempt/test progress`；`no_progress_delegations=3`
- 候选：**无补丁**；attempts **0**；Reviewer **未运行**；审批 **无**（审批 API 返回 404 `Task has no candidate patch`）；`candidate_scope.clean=true`、`files=[]`

### 7.4.3 编排与诊断

- 目标基线：容器内 1.125s 返回 **2 failed**，结构化失败正常。
- h1 engineer：worker model-call 额度耗尽、无报告；22 次工具调用（含 19 次 read/search），无编辑。
- h2 engineer：提交 diagnosis `d1`，状态 **validated**，根因正确；明确未编辑源码（3 次工具调用）。
- h3 engineer：worker 额度耗尽、无报告；15 次 read/search，无编辑。
- h4 engineer：worker 额度耗尽、无报告；12 次 read/search，无编辑。
- h5 engineer：委派要求“直接编辑 + 最多 4 次工具调用”；engineer 在第一次模型调用即触发 900k Token 上限，未执行任何工具。
- 因此：**没有 Attempt、没有源码编辑、没有目标/回归验证、没有 Reviewer、没有人工审批**。validated diagnosis 与可编辑授权都存在，但 worker 未在额度内执行编辑。

### 7.4.4 失败归因（模型 / 编排 / 工具 / 预算 / 安全）

- **模型**：诊断正确，但在 validated diagnosis 后仍反复 `read_file` / `search_text`，未调用编辑工具；h4 已明确要求最小编辑，仍继续读源码。这是本轮的直接影响因素。h5 尚未执行工具即被 Token 上限停止。
- **编排**：先前的状态路由生效（planner/explorer 0 次，diagnosis 后只委派 engineer）；但每个 engineer delegation 的 worker model-call allowance 偏小，coordinator 在 h1/h3/h4 以近似目标重复委派，3 次无进展后按设计终止。问题从“重复诊断/探索”转为“worker 在额度内完不成编辑”。
- **工具/执行器**：未发现缺陷。目标测试 1.125s 返回结构化 2 failed；60 次工具调用中 4 次 `is_error` 均为 coordinator `delegate` 门禁拒绝（非执行器/容器错误）。上一轮修复的 `addopts` 与 `tests_run` 计数在离线检查中均正确。
- **预算**：900k reported tokens 主要由 47 次调用的 prompt 累积（平均约 19.3k prompt tokens/call，42 次压缩）；h5 在编辑前触发硬停止。即使没有 900k 停止，整体 55-call / 900s 预算也不足以同时完成反复源码阅读、编辑、目标、全量与反馈。
- **安全**：门禁全部保持——未编辑测试/配置、未 approve/apply、任务项目保持 pre-fix、隐藏验收未泄露。本次是“未产生候选”，不是安全越权或测试标准被绕过。

### 7.4.5 最终判断

- **是否产生补丁：否。**
- **目标测试 / 回归测试 / Reviewer / 审批：均未进入**（仅执行了目标基线）。
- **端到端真实修复：未完成。**
- 与 7.2 的区别：7.2 产生过候选补丁并完成独立目标/隐藏验收，但全量回归因补丁选择失败；本轮严格预算下没有走到补丁。
- **不能封版。** 若继续，应让模型在 validated diagnosis 后直接编辑、提高单次 worker 的执行效率/额度或降低 prompt 成本，并保留全量回归与 Reviewer/审批门禁。本轮按指令不重试、不 approve/apply、不修改测试标准。

---

## 8. 安全与仓库状态

- 所有第三方测试均在 Docker 容器中执行：`--network none`、非 root（65534）、只读根、`/workspace:ro`、资源限制、超时、fail-closed。
- 第一次运行中 engineer 对 `src/click/core.py` 执行了**语法 compile 检查**（不执行代码）；未在宿主机执行 Click 测试。
- 未向 Agent 提供官方修复 commit、参考补丁或隐藏验收；隐藏验收文件始终在 Agent 工作区之外。
- 最终复验的候选补丁在一次性副本上做了独立目标/全量/隐藏验收；**未 approve/apply 任务**，任务项目保持 pre-fix 原状；独立验收未调用模型。
- 7.3 的执行器修复仅移除 pytest 的 `-o addopts=`；保留 `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`、`validate_test_imports`、容器禁网/非 root/只读/资源限制，未放宽安全门禁。
- 未执行 `git commit` / `git push`。
- 未修改 `evals/` 下任何 Benchmark 原始记录。
- 上游 `upstream/click` 克隆保持 clean；任务副本在审批前未修改；无 approval 记录。
- API Key 未输出、未写入报告；`.env` 仍被 `.gitignore` 忽略。

---

## 9. 复现与证据位置

所有运行产物在本地 `.tmp_realworld/`（不提交）：

- 案例与预修复副本：`.tmp_realworld/agent_root/click`
- 第一次运行：`.tmp_realworld/agent_run/result.json`、`trace.json`、`run_real_case.log`
- 第二次运行：`.tmp_realworld/agent_run_retry/result.json`、`trace.json`、`run_real_case.log`
- 修复后复验：`.tmp_realworld/agent_run_validation/result.json`、`trace.json`、`run_real_case.log`
- 最终真实复验：`.tmp_realworld/agent_run_final/result.json`、`trace.json`、`run_real_case.log`、`independent_acceptance.json`
- 最终验收复验：`.tmp_realworld/agent_run_acceptance/result.json`、`trace.json`、`run_real_case.log`、`independent_acceptance.json`（无候选补丁，独立验收返回 `task did not reach a deliverable state`）
- 执行器修复后候选检查：`.tmp_realworld/agent_run_final/executor_scope_check.json`
- 最终候选补丁副本：`.tmp_realworld/final_candidate`（一次性，未 approve/apply）
- 隐藏验收：本地 evaluator-only 目录（不提交、不公开；本记录不包含测试源码）
- 案例元数据：`.tmp_realworld/case_metadata.json`
- 官方参考修复副本：`.tmp_realworld/reference_click`（仅评测侧）

关键命令（需在进程环境映射 DeepSeek 凭据，不能写入仓库）：

```powershell
# 容器后端验证
docker info
docker run --rm python:3.12-slim python --version

# 真实案例（API + Worker）
$env:AGENT_TEST_BACKEND="container"
$env:AGENT_TEST_IMAGE="testrepair-pytest:3.12"
$env:AGENT_TEST_DOCKER="C:\Program Files\Docker\Docker\resources\bin\docker.exe"
$env:AGENT_PROJECT_ROOT="<repo>\.tmp_realworld\agent_root"
$env:AGENT_DB_PATH="<repo>\.tmp_realworld\agent_run_final\tasks.sqlite3"
$env:MODEL_NAME="deepseek-chat"
$env:TOKEN_BUDGET="900000"
python .tmp_realworld\run_real_case_final.py
```

7.2 最终复验总计：48 model calls（metrics；47 usage-reported）、61 tool calls、903,683 reported tokens、822.5s；900,000 token 阈值触发。

7.4 最终验收复验总计：48 model calls（47 usage-reported）、60 tool calls、916,768 reported tokens、434.85s；900,000 token 阈值触发，无补丁。

---

## 10. 最终回答

1. **Docker 容器后端是否通过真实运行验证？**
   **是。** 真实 Linux 容器、非 root、禁网、只读、资源限制、超时和 fail-closed 均实测；五次 Agent 运行都实际使用了容器后端。

2. **TestRepair Agent 是否真正完成了一次真实开源仓库修复？**
   **否（未完成交付）。** 前三次 `timed_out` / `budget_exhausted`；第四次生成了候选补丁、目标测试 2/2 和隐藏验收 4/4 通过，但全量回归 4 个 `test_info_dict` 失败，未进入 Reviewer/审批；第五次最终验收复验（严格预算）在编辑前 `blocked`，没有补丁。

3. **真实模型是否自主完成诊断与代码修改？**
   **诊断：是。** 第二、复验、第四次、第五次均提交 validated diagnosis，根因正确。
   **代码修改：第四次是。** Engineer 编辑 `src/click/core.py`，给自动 help option 使用 `click_auto_help` 内部名，产生了候选补丁；但未完成验收/交付。第五次 Engineer 在拿到 validated diagnosis 后仍反复读源码，未在 worker 额度/Token 预算内执行编辑。

4. **补丁是否通过独立验收？**
   **第四次：部分通过；第五次：无候选补丁，不适用。** 第四次在一次性隔离副本（未 approve/apply 任务）上：目标 **2/2 通过**，隐藏验收 **4/4 通过**；全量回归 **4 failed / 1831 passed**（`test_info_dict`），因此整体验收不通过。任务 approval `not_applicable`，无人工审批。第五次审批 API 返回 404 `Task has no candidate patch`，独立验收脚本返回 `task did not reach a deliverable state`。

5. **是否存在影响核心业务逻辑的问题？**
   **是，且已完成针对性修复。**
   - 已修复：`validate_test_imports` 对测试夹具目录的误判（真实阻断）。
   - 已修复：RepairContract 诊断与 `update_plan` 写入门禁冲突；4 个确定性测试。
   - 已修复（运行时，非仅 Prompt）：Supervisor 在 validated diagnosis 后优先 Engineer；pre-diagnosis 探索上限；交付保留额；Reviewer 必须有 passing Attempt；diagnostic-only Engineer report 门禁；连续无进展 `blocked` 终止。新增 5 个确定性 E2E 测试。
   - 第四次复验暴露的问题：Agent 选择了内部 help name 方案，导致 `to_info_dict` 变化、4 个 pre-fix `test_info_dict` 失败；官方修复同步更新了测试，也可采用 source-only 方案避免（Agent 未选择）；900k token 阈值。
   - **已修复（7.3）**：全量测试 120s 超时由执行器 `-o addopts=` 清空仓库 addopts 导致（实际跑了 30,000 stress 测试）。移除该参数后，同一候选补丁 **7.44s**（pytest 自报 5.99s）返回 4 个完整失败，`tests_run=1835`、collected 1860、passed 1831、failed 4、skipped 25；新增 2 个回归测试。未放宽安全门禁/测试标准。
   - **第五次最终验收复验（7.4）**：执行器/工具层正常（目标基线 1.125s 返回 2 failed；4 次工具 error 均为 coordinator delegate 门禁拒绝）；失败属于**模型 + 编排 + 预算**：diagnosis 已 validated，但 engineer 在 h1/h3/h4 反复读源码、未调用编辑（h1/h3/h4 worker model-call 额度耗尽），h5 在编辑前触发 900k Token 上限。安全门禁未被突破。
   - 全量离线回归：**309 passed / 1 skipped**；定向编排/契约/执行器测试 **39 passed**。

6. **项目能否最终封版并发布 GitHub？**
   **仍不能以“已完成真实 GitHub 仓库修复验证”发布。** 离线回归 **309 passed / 1 skipped**、Docker 后端与安全隔离通过；第四次真实候选补丁目标/隐藏通过，但全量回归因 Agent 补丁选择失败、无 Reviewer/审批；第五次最终验收复验因 worker 额度/Token 预算在编辑前 `blocked`，无补丁、无 Reviewer/审批。编排优化在真实模型下**部分**验证（planner/explorer 0，diagnosis 后进入 Engineer；第四次产生补丁，第五次未产生），执行器超时缺陷已修复；但端到端交付仍未完成。若发布，必须如实标注本记录与限制；本次未执行 commit/push。
