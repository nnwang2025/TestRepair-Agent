# TestRepair Agent 最终报告：Round 9 系统集成、评测与 v0.6.0 封版

日期：2026-11-02（Round 9）；2026-12-14（v0.6.0 封版更新）
环境：Windows 11 Pro 10.0.26200、CPython 3.12.7、pytest 8.4.2、Node 24.16.0、Chrome 156.0.8078.79 headless  
真实模型：DeepSeek OpenAI 兼容端点，`deepseek-flash`  
容器状态：Round 9 时本机没有 Docker 命令，容器后端未实测；v0.6.0 封版前已补做容器后端与 Dockerfile 镜像验证，见 §12

本报告只记录本轮实际执行过的测试、真实模型运行和独立验收结果。没有用脚本化模型、硬编码修复步骤或预先指定的成功状态代替真实执行，也没有把参数级容器测试说成操作系统隔离验证。

## 1. 项目定位与业务场景

TestRepair Agent 面向**本地可信 Python 仓库的测试驱动缺陷修复**：

1. 用户选择一个受控目录内的项目，描述缺陷目标和可选测试契约。
2. Agent 在隔离的候选工作副本中复现失败、提交诊断、修改生产代码并运行真实测试。
3. 失败时读取结构化测试反馈，判断继续修改、回滚重试或终止。
4. Reviewer 独立检查当前 revision 的测试、diff 和候选文件范围后决定是否批准。
5. 系统只交付候选补丁；项目原文件在人工批准并明确应用之前保持不变。
6. API、单 Worker、SQLite、SSE 和 Web 控制台提供任务持久化、实时观察和人工门禁。

它适合单机、单用户、由使用者确认可信的代码仓库。不是多租户 SaaS，不提供登录、RBAC、远程公网部署建议，也不是针对恶意代码的生产级安全沙箱。

## 2. 实际架构与调用链

### 2.1 组件

```text
浏览器 Web UI / REST 客户端
          |
          v
FastAPI（src/api）
  - /tasks 提交、查询、取消、恢复、trace、diff、审批
  - /tasks/{id}/events/stream 只读 SSE
  - /ui 静态控制台
          |
          v
TaskManager（src/runtime/task_manager.py）
  - 单 Worker、SQLite 独占 Worker 锁
  - 任务级恢复、协作取消、超时
  - HarnessTaskExecutor
          |
          v
HarnessRuntime -> MultiAgentRunner
  - coordinator / planner / explorer / engineer / reviewer
  - 串行委派、单一写入角色
          |
          v
EngineeringTools + RepairContract + Workspace
  - 候选工作副本、测试执行、证据、Attempt、checkpoint、回滚
  - Reviewer 独立测试与交付门禁
          |
          v
候选补丁 -> Approval(pending) -> 人工批准 -> 显式应用 -> Workspace.apply
```

### 2.2 Web 任务调用链

```text
POST /tasks
  -> Pydantic 校验
  -> TaskManager.resolve_project_path（限制在 AGENT_PROJECT_ROOT）
  -> RepairContract 规范化/封印
  -> TaskRepository.create_task（queued，事务）
  -> 202 立即返回

TaskManager Worker
  -> claim_next（原子认领、Run、run_started）
  -> 项目 revision 复检
  -> HarnessRuntime.ask(repair_contract, max_seconds, cancel_check)
  -> MultiAgentRunner
     -> 真实测试/诊断/编辑/测试/反馈/策略/回滚/Reviewer
  -> finish_run（Run、Attempt、Event、Approval 同一事务）
  -> completed / needs_review / failed / blocked / budget_exhausted / timed_out

人工应用
  -> approve（只改审批状态，不写文件）
  -> apply(patch_id)
     -> 校验审批状态、候选 revision、源文件指纹
     -> Workspace.apply
     -> 已应用/过期/不一致状态
```

### 2.3 持久化与实时传输

- SQLite 使用 WAL、外键和 busy timeout；`Task / Run / Attempt / Event / Approval` 分表保存。
- 事件序号通过 Task 行上的原子 UPDATE 预留，避免并发追加冲突。
- Worker 启动时先获得同一数据库文件的独占锁，防止两个 Worker 错误接管任务。
- SSE 只读取 `task` 和 `events`，不认领、不取消、不恢复任何任务。
- 浏览器刷新后从 SQLite 重建任务、事件、Attempt 和 Approval，不依赖浏览器内存。
- SSE 的 `Last-Event-ID` 只补发持久化事件；它与 Agent 断点续跑无关。

### 2.4 本轮实际修复的集成缺陷

真实浏览器第一次提交 RepairContract 任务时，UI 收到了 `failed`，服务端错误为：

```text
RepairContractError: Unknown repair contract fields: ['contract_id']
```

根因不是模型，而是任务适配层把运行期封印后的 `contract_id` 写进 SQLite，重新加载时又用只接受调用方字段的 `RepairContract.from_mapping()` 解析。修复内容：

- 新写入的 `contract_json` 不再保存派生字段 `contract_id`。
- 读取旧行时允许存在 `contract_id`，但必须与重新封印得到的值完全一致；不一致直接拒绝。
- 新增 `test_repair_contract_round_trips_through_persistence_and_executor`，覆盖新格式、旧行兼容和篡改拒绝。

这个缺陷由真实 UI + 真实模型链路暴露，确定性单元测试此前没有覆盖“提交后 Worker 重新加载契约”的路径。

## 3. 自主诊断、修复、反馈与审查机制

### 3.1 诊断门禁

RepairContract 要求：

- 先运行目标失败测试，再读取结构化测试报告。
- Diagnosis 必须引用报告中真实存在的失败测试 ID、失败签名和源码证据。
- 测试 ID 是报告中的精确身份；契约选择器是模块/文件/类/方法前缀。运行时会规范化等价写法，但未知或歧义 ID 会被拒绝并返回可用值。
- 未验证 Diagnosis 不允许编辑生产文件。

### 3.2 Attempt、checkpoint 与回滚

- 每次 Attempt 绑定诊断、候选 revision、checkpoint、测试运行和 diff。
- 编辑只允许发生在契约 `allowed_edit_paths` 内；测试和测试配置是永久只读路径。
- 失败后运行时生成真实反馈：失败签名、新增/已解决/持续失败、目标/回归覆盖、异常、diff、剩余预算、无进展计数。
- 模型必须提交修复策略：探索、检查 traceback、更新假设、更新计划、回滚重试、修改补丁或终止。
- `rollback_and_retry` 会恢复 checkpoint；旧诊断、旧测试报告和旧 Reviewer 批准不能跨 revision 复用。
- 达到最大 Attempt、测试运行次数、契约秒数或无进展阈值后终止，不把 `running` 改写成 `completed`。

### 3.3 Reviewer 与交付

- Reviewer 必须在当前 revision 独立运行测试并检查 diff。
- 目标与回归选择器未完整覆盖时不能批准。
- 协调者 `finish` 还要求当前证据、候选 revision 和 Reviewer 批准一致。
- 仅 `completed/needs_review` 可以形成待审批补丁；失败、受阻、预算耗尽不能走应用接口。
- 人工批准不等于应用；应用时再次校验 `patch_id`、候选 revision 和源文件指纹。

### 3.4 真实模型证据边界

本轮浏览器成功案例是**第一次 Attempt 即通过**，因此它证明了：

```text
真实失败 -> 合法诊断 -> 候选编辑 -> 目标/回归测试 -> Reviewer -> finish
-> pending patch -> 人工批准 -> 版本校验应用 -> 独立隐藏验收
```

它**不证明**模型一定会在第一次 Attempt 失败后自主回滚并完成第二次 Attempt。该路径由确定性运行时测试覆盖。除 7.4 的多阶段探针外，2026-11-03 又执行了 3 次跨 Attempt 专项真实模型实验（见 7.5），三次仍都是首次 Attempt 通过，没有回滚或第二次 Attempt。因此本轮明确标记真实模型跨 Attempt 能力为**未验证**，不用脚本化轨迹或确定性测试冒充。专项记录见 [testrepair_iteration_validation.md](testrepair_iteration_validation.md)。

## 4. 后端、任务、持久化与 Web 功能

### 4.1 已实现

| 功能 | 状态 |
|---|---|
| 异步任务提交，202 立即返回 | 已实现并测试 |
| 单 Worker 原子认领、租约、取消 | 已实现并测试 |
| SQLite WAL、任务/Run/Attempt/Event/Approval | 已实现并测试 |
| 任务级安全重试，不宣称断点续跑 | 已实现并测试 |
| `interrupted/timed_out` 人工重试 | 已实现并测试 |
| 项目路径限制到 `AGENT_PROJECT_ROOT` | 已实现并测试 |
| 项目候选列表只返回受控相对路径、一层目录 | 已实现并测试 |
| SSE 序号、重放、心跳、终态关闭 | 已实现并测试 |
| SSE 消费不改变任务状态 | 已实现并测试 |
| 原生 HTML/CSS/JS 控制台 | 已实现并在 Chrome 实测 |
| 任务列表、状态筛选、分页 | 已实现 |
| 当前阶段、预算、测试、终止原因 | 已实现 |
| Agent 时间线、Attempt 时间线 | 已实现并在真实任务中观察 |
| 候选 diff、批准/拒绝/应用 | 已实现并由真实任务验证 |
| 刷新恢复历史 | 已实现并由真实浏览器刷新验证 |
| stale/inconsistent/重复应用保护 | 已实现并测试 |
| UI 自动批准/自动应用 | 未实现，明确禁止 |
| 多用户、认证、多 Worker、微服务 | 未实现，也不在本项目范围 |

### 4.2 启动与数据库初始化

- 启动：`python src/main.py <project-root> --serve --port 8000`。
- 未显式设置 `AGENT_PROJECT_ROOT` 时，`--serve` 使用位置参数解析后的受控项目根；本轮已用该方式启动并验证项目列表。
- SQLite 在首次连接时 `create_all`，并对 Round 7.1 前的数据库执行一个幂等的 `next_event_sequence` 加列/回填迁移。
- 项目明确不使用迁移框架；当前只支持这种向后兼容的加列迁移。破坏性 schema 变更需要人工迁移。
- `.env` 被忽略，不进入候选工作副本；运行时只读 `OPENAI_*` 凭据，凭据不写入数据库或 Trace。

### 4.3 API 错误、日志与状态一致性

- 领域错误有明确状态码：任务不存在 `404`、状态/版本冲突与不一致 `409`、路径或参数错误 `400`、服务未初始化 `503`；未知异常映射为 `500`，并由 Uvicorn 访问日志记录请求结果。错误响应不包含请求头、模型凭据或补丁正文。
- 当前没有独立的集中式结构化日志系统；诊断主要依赖 Uvicorn 访问日志、持久化 Task/Run 错误和 Trace 事件。这是本地单用户交付范围，不宣称具备生产级日志聚合。
- Worker 把执行异常写入 Run/Task 的 `error` 和终态，不把异常任务留在 `running`；持久化失败会尝试降级为 `inconsistent`，而不是伪装完成。
- 任务载荷、Trace、SSE 出站数据都经过 `redact_sensitive`；本轮另外用精确密钥值扫描了 SQLite 和全部 Round-9 原始结果，未发现命中。
- 状态写入与事件写入在同一事务中完成；应用/审批记录、候选 revision 与源文件指纹一起校验。服务重启只做任务级恢复，不宣称模型上下文或工具调用可精确续跑。

### 4.4 Web 安全边界

- 页面无内联脚本、无 `innerHTML`/`eval`，服务端文本和 diff 使用 `textContent`/DOM 写入。
- CSP 限制为 `'self'`，禁止 iframe，带 `nosniff`、`no-referrer`、`no-store`。
- API 不接受客户端上传补丁内容，只接受 `patch_id`。
- 项目选择不是文件浏览器，只列受控根的一层非隐藏项目。
- UI 不提供任意宿主文件读取，不显示模型凭据。
- 可信勾选是使用者确认，不是新的隔离机制。
- Round 9 时本机 Docker 不可用，UI 默认 `local-trusted`；v0.6.0 已补做容器后端验证，但 UI 的默认后端仍是 `local-trusted`，不能把可信勾选当成容器隔离。

### 4.5 失败、取消、超时、刷新与重启的验证边界

| 场景 | 真实浏览器 | REST/Worker 自动化 |
|---|---|---|
| 任务失败终态与错误展示 | 首次 UI 运行真实失败，页面显示“失败”，无补丁 | 有失败终态、错误事件和取消测试 |
| 排队任务取消 | 未在浏览器执行 | API 取消后 `cancelled` |
| 运行中取消 | 未在浏览器执行 | 协作取消在安全边界停止，状态为 `cancelled` |
| 超时 | 未在浏览器执行 | 超时任务记录 `timed_out`，不改成 `completed` |
| 页面刷新 | 真实刷新后恢复 129 条事件、Attempt、审批和任务卡片 | SSE 重放/历史查询测试 |
| Worker/服务重启 | 未在真实浏览器中强杀进程 | 跨进程恢复测试：`running` 变为 `interrupted`，可安全重试；源文件变化或状态不一致转人工 `manual_review` |
| 批准/拒绝/应用 | 真实浏览器完成批准与应用 | 拒绝、重复应用、stale revision 与源指纹冲突测试 |

没有把未在浏览器执行的取消/超时/强杀场景写成浏览器实测；它们由 API、SSE、持久化和跨进程测试覆盖。

## 5. 安全设计与实际验证范围

### 5.1 已实际验证

| 控制 | 验证方式 | 结果 |
|---|---|---|
| 项目路径越界拒绝 | API/单元测试 | 通过 |
| 测试与配置不可编辑 | RepairContract/工具测试 | 通过 |
| 候选副本隔离，应用前原项目不变 | 真实浏览器 + 文件读取 | 通过 |
| 批准不写文件，应用才写 | 真实浏览器 + API 测试 | 通过 |
| stale 源文件拒绝应用 | API 测试 | 通过 |
| 重复应用返回冲突 | API/仓储测试 | 通过 |
| `local-trusted` 实际执行真实测试 | 本轮所有真实模型任务 | 通过 |
| 凭据不进入 SQLite/Trace | 脱敏测试 + 本轮精确密钥扫描 | 通过 |
| SSE 只读 | 生成器/API 测试 | 通过 |
| UI XSS 文本化 | 测试 + 静态脚本检查 | 通过 |
| 容器命令参数（无网络、非 root、cap drop、只读、CPU/内存/PID/时间限制） | 构造命令测试；v0.6.0 真实容器复验 | 参数与真实容器隔离均通过（见 §12） |
| 容器缺失时 fail-closed | 单元测试 | 通过 |
| 真实容器隔离、挂载权限、资源上限 | v0.6.0 独立容器 | **已验证（测试执行容器）**；不覆盖服务部署或生产级沙箱 |

### 5.2 明确限制

- `local-trusted` 测试代码以当前 Windows 用户权限运行，没有网络命名空间、seccomp、cgroup 或虚拟机隔离。
- 不能安全运行陌生不可信仓库；本项目只允许受控、可信项目。
- Round 9 时容器后端只有参数化命令与失败关闭逻辑；v0.6.0 已用独立 Docker 容器完成真实测试执行验证（`--network none`、非 root、只读根、资源限制、超时等），但仍不宣称生产级安全沙箱。
- 不宣称生产级安全沙箱，也不宣称 OS 级隔离；本轮只验证了测试执行容器以及服务容器的健康启动，没有在容器内执行完整修复任务。
- Windows 上父进程提前退出后的部分后台子进程不保证全部清理。
- 单机单 Worker，没有分布式事务、会话共享或高可用。
- 应用多文件补丁不是文件系统级全局事务；强杀/断电可能需要按备份人工恢复。

## 6. 完整 Benchmark 与失败

### 6.1 评测设计

本轮只使用 `evals/testrepair/tasks.v2.json`（`task_set_version: 2`，10 个任务），不把 v1 或早期单任务试跑混入统计。这些任务是为 Runtime 回归和交付成功率编写的本地可信 Python 修复夹具，包含隐藏验收和参考解，但不是 SWE-bench、上游 issue 集或真实项目分布样本；成功率不能外推为通用软件工程能力。

| 项目 | 值 |
|---|---|
| Manifest SHA256 | `b2e1d6ceced7ff3480b7208e4c2f7de2ebc130103368151b2d1b5bad99b8c6f9` |
| 评测脚本 SHA256 | `98dc5978c5f52180a18860facbc0f9899f84188f12093c1c00da9321597f7e98` |
| Agent 源码指纹（A/B 运行） | `8b259029266dd0ee51ff22a38531e86dd59ec93985b2fe029544f3615beff920`（82 个 `src/**/*.py`） |
| 模型 | `deepseek-flash`，真实 API，无 ScriptedModel |
| 环境 | Windows 11 10.0.26200、CPython 3.12.7、项目虚拟环境 |
| 总预算 | `AGENT_MAX_STEPS=50`、`AGENT_WORKER_MAX_STEPS=12`、`AGENT_MAX_SECONDS=600` |
| 执行预算 | 每个任务 `max_test_runs=8`、测试执行累计 `max_seconds=300` |
| A 臂 | `baseline_single`，`max_attempts=1` |
| B 臂 | `feedback_iterative`，`max_attempts=3` |

两臂使用同一 manifest、模型、解释器、总预算和执行预算；唯一设计差异是 Attempt 上限。隐藏验收只在 Agent 运行结束后注入，独立检查基线与候选，不向模型暴露测试内容。结果数字来自 `eval-results/round9-v2-ab.json` 的原始行和 Trace，不由模型自述代替。

上表指纹与评测脚本 SHA 是 A/B 实际运行时状态。之后为修复跨 Attempt 验证中发现的诊断选择器缺陷，`src/runtime/repair_contract.py` 和评测器脚本有最小改动；最终源码指纹为 `7497641138b9fb193443de8cfff93e08f138d0bd6c861aae9a1e4931926c17bf`（82 个文件），评测器 SHA 为 `ea3296d4ce2467ea472fe178d5cb972d55dcc1cfb453fab9fa62f69642d381dd`。A/B 的 20 条结果未用新指纹重跑；改动只涉及测试选择器匹配和可选的 manifest 目标/回归选择器，不改变 A/B 的任务、预算或验收。

### 6.2 全量 A/B 结果

| 任务 | A 交付 | A Attempt | A 秒 | B 交付 | B Attempt | B 秒 |
|---|---|---|---|---|---|---|
| tr-01-clamp-boundary | 成功 | 1 | 313.9 | **失败（预算耗尽）** | 1 | 357.9 |
| tr-02-parse-port-boundary | 成功 | 1 | 203.5 | 成功 | 1 | 186.8 |
| tr-03-parse-quantity-exceptions | 成功 | 1 | 176.4 | 成功 | 1 | 196.4 |
| tr-04-tag-normalization-type | 成功 | 1 | 281.2 | 成功 | 1 | 231.9 |
| tr-05-checkout-tax-call | 成功 | 1 | 169.7 | 成功 | 1 | 293.8 |
| tr-06-registry-mutable-default | 成功 | 1 | 200.1 | 成功 | 1 | 177.7 |
| tr-07-pipeline-exception-scope | 成功 | 1 | 193.4 | 成功 | 1 | 228.7 |
| tr-08-dedupe-order | 成功 | 1 | 150.7 | 成功 | 1 | 168.8 |
| tr-09-flag-parser-localization | 成功 | 1 | 142.2 | 成功 | 1 | 171.7 |
| tr-10-config-store-multifailure | 成功 | 1 | 305.3 | 成功 | 1 | 169.2 |

| 指标 | 本轮 A | 本轮 B | 5.1 前 A | 5.1 前 B |
|---|---|---|---|---|
| 端到端交付成功 | **10/10（100%）** | **9/10（90%）** | 3/10（30%） | 1/10（10%） |
| 可见测试全通过 | 10/10 | 9/10 | 3/10 | 1/10 |
| 独立隐藏验收通过 | 10/10 | 9/10 | 3/10 | 1/10 |
| 首次 Attempt 成功 | 10/10 | 9/10 | 3/10 | 1/10 |
| 平均 Attempt 数 | 1.0 | 1.0 | 0.9 | 0.8 |
| 平均模型调用 | 34.3 | 36.0 | 46.0 | 47.1 |
| 平均工具调用 | 47.0 | 49.8 | 60.3 | 60.6 |
| 平均验证运行 | 4.9 | 4.6 | 5.5 | 5.3 |
| 平均 tokens | **545,115** | 570,691 | 786,731 | 819,629 |
| 平均耗时（秒） | **213.6** | 218.3 | 352.9 | 361.6 |
| 门禁拒绝 | 0 | 0 | 62 | 69 |
| Attempt 通过但未交付 | 0 | 1 | 6 | 7 |
| 回滚次数 | 0 | 0 | 0 | 0 |
| 终止原因 | 10× finish 门禁接受 | 9× finish 门禁接受；1× 模型调用预算耗尽 | 6×/7× 预算耗尽等 | 7× 预算耗尽等 |

两臂合计严格交付成功 **19 / 20**（A 10/10，B 9/10）。严格交付成功指运行以可交付终态结束、可见目标与回归测试通过、独立隐藏验收通过并形成待人工审批候选；B 的 `tr-01-clamp-boundary` 预算耗尽失败按失败计入，不按候选补丁内容补分。

### 6.3 如何解读

1. **5.1 之后交付成功率显著提高。** A 从 3/10 到 10/10，B 从 1/10 到 9/10；可见测试、隐藏验收和首次 Attempt 成功数同步提高。5.1 前大量任务已经有“Attempt 通过但未交付”，本轮 A 为 0，B 仅剩 1。
2. **效率同时改善。** A 平均模型调用从 46.0 降到 34.3，tokens 从 786,731 降到 545,115，耗时从 352.9 秒降到 213.6 秒；B 的 tokens 从 819,629 降到 570,691。门禁拒绝从 62/69 降到 0/0，说明测试 ID 规范化和交付预留确实减少了反复试错。
3. **更大的 Attempt 上限没有带来更高成功率。** B 的 `max_attempts=3` 没有产生任何第二次 Attempt；唯一失败发生在 `finish` 证据格式与 Reviewer 批准交互上，而不是补丁内容。因此本轮**不能**宣称“反馈迭代臂优于单次臂”；A 反而更省 token 和更稳定。
4. **比较不是严格受控实验。** 5.1 前数据来自 Round 5 的多次同配置分段运行合并，执行预算为 180 秒；本轮是单次全量运行，执行预算 300 秒，且 `tr-04` 使用了修正后的 v2 夹具。任务、模型和总预算相同，但运行批次、执行预算和任务定义修正仍可能影响结果。这里的数字只说明这批本地夹具上的实际观察，不外推为通用软件工程能力。
5. **原始材料保留。** 完整 20 行结果、每条 Trace、契约、token、终止原因和环境摘要保存在 `eval-results/round9-v2-ab.json`。失败行没有被人工改成成功。评测器在 20 行全部写完后，因为存在一个非成功行而返回 exit 1；这是预期的失败信号，不是脚本崩溃，也没有据此重跑挑成功。

## 7. 真实成功与失败 Trace

### 7.1 真实浏览器端到端成功案例

任务：`web-0c997f014b85cdb3aa04595c3290803e`  
项目：受控临时目录 `.round9_live/project` 中的 `clamp` 边界缺陷（运行产物已清理，证据保留在下方文件）  
执行方式：Chrome headless + CDP，从 UI 表单提交真实模型任务，不使用 ScriptedModel。

实际观察：

- 页面显示“服务在线 · Worker 运行中”。
- 浏览器通过 `/ui/` 提交 multiagent 任务，RepairContract 目标/回归为 `test_clamp`，允许编辑 `clamp.py`，最大 3 Attempt、8 次测试运行、300 秒。
- SSE 连接后显示“SSE 已连接”，任务从“排队中”进入“执行中”。
- 执行期间时间线增至 127 条事件（完成后 129 条），包含诊断、Attempt、编辑、测试、反馈、Reviewer 和 finish。
- 状态最终为 `completed`，阶段“等待人工审批”；1 个待审批补丁。
- 模型调用 34 次、工具调用 45 次、5 次验证运行、3 次上下文压缩、509,550 tokens、199.6 秒，终止原因为 `Supervisor finish accepted by evidence and independent-review gates`。
- Attempt 1 状态 `passed`；候选 revision `6112cc5c...`，源 revision `77990aab...`。
- 应用前读取原项目，内容仍是错误版本；批准后仍未变化。
- 应用后 `Workspace.apply` 写入正确版本；页面刷新后从 SQLite 恢复“已应用”、129 条事件和任务卡片。
- 浏览器无异常、无 console error、无日志 error。
- 应用后的项目独立运行可见测试 3/3 通过，隐藏验收 5/5 通过。

原始材料：

- `eval-results/round9-ui-e2e-browser.json`
- `eval-results/round9-ui-e2e-tr01-acceptance.json`
- `eval-results/round9-ui-e2e-tasks.sqlite3`
- `docs/assets/round9-ui-e2e.png`

### 7.2 真实集成失败案例（已修复）

第一次 UI 真实任务在模型调用前失败：

```text
RepairContractError: Unknown repair contract fields: ['contract_id']
```

UI 显示“失败”，SSE 以失败终态结束，没有生成补丁或 Approval。该失败被保留为 `eval-results/round9-ui-e2e-prefix-browser-failure.log`；修复后同一浏览器流程重跑成功。它说明集成测试确实能够暴露单元测试未覆盖的真实链路问题。

### 7.3 真实 Benchmark 失败案例（未修复，计数为失败）

B 臂 `tr-01-clamp-boundary` 的结果是 `budget_exhausted`，不是成功：

```text
agent_status = budget_exhausted
attempt_count = 1
attempt[0].status = passed
candidate_revision = 6112cc5cdcc85bf341876afb97828e2fbd6461b4631b8fc386111d61699e61f4
patch_digest = d2d2e2f82221a2fd3ba86b7df50a45fb4acaeaabbd4e3d9e680987321fe73ec6
model_calls = 50 / 50
visible / hidden acceptance = 未应用补丁，因此均为失败
```

失败发生在外层交付编排，而不是候选补丁内容：

- Reviewer 多次以 `findings` 非空提交 `approved`，被门禁以 `Unresolved findings require revise or blocked, not approved` 拒绝；这些 `findings` 实际是“已完成验证”的陈述，不是未解决问题。模型后来改为空 `findings`，Reviewer 才在当前 revision 上批准。
- 协调者的 `finish` 连续三次被拒绝，错误包括 `Each criterion needs current source or successful behavioral evidence; plans/history alone are insufficient` 和 `Report exactly one criteria_results entry for every planned acceptance criterion`。
- 模型调用耗尽时仍未修正 `finish` 的证据条目，因此没有形成可应用补丁。B 臂补丁摘要与 A 臂成功补丁相同，但本轮不把“补丁内容可能正确”事后改写成成功。

这说明 5.1 的 Reviewer/交付编排仍未完全消除重复报告和证据格式试错。本轮没有放宽任何批准或完成门禁，也没有把该任务人工改成 `completed`。

### 7.4 真实多阶段反馈探针（未产生跨 Attempt）

为了观察模型是否会在首次候选破坏回归后回滚并重新诊断，Round 9 增加了一个与 `tasks.v2.json` 分离的可信夹具 `evals/round9_multistage`。夹具中的 `_apply(a, b)` 被 `add` 和 `subtract` 共用，初始实现是减法；`add` 的可见目标测试失败，`subtract` 的可见回归测试通过。任务要求修复 `add` 且不能破坏 `subtract`，最大 3 个 Attempt、8 次测试运行、300 秒。隐藏验收和参考修复不在候选工作区中，评测器在 Agent 结束后才注入隐藏验收。

2026-11-02 使用同一 DeepSeek `deepseek-flash` 配置真实执行一次，结果为：

```text
agent_status = completed
final_success = true
attempt_count = 1
attempt[0].status = passed
first_attempt_passed = true
visible / hidden acceptance = 4/4, 6/6
model / tool calls = 28 / 41
verification runs = 4
elapsed = 192.4 s
total tokens = 458,070
修复尝试回滚 / 修复策略 / 修复门禁拒绝 = 0 / 0 / 0
termination = Supervisor finish accepted by evidence and independent-review gates
```

模型的首次候选把 `_apply(a, b)` 改为 `_apply(a, b, op)`，并让 `add` 传入加法、`subtract` 传入减法，因此目标与回归测试在同一个 Attempt 内一起通过。**没有出现首次 Attempt 失败、回滚、第二诊断或第二 Attempt**。该结果说明模型能够识别共享原语并避免“修好 add、破坏 subtract”的直接回归，但不能证明真实模型具备跨 Attempt 自主恢复能力。

本轮没有在观察到首次通过后修改任务、注入人为失败或提高预算来“凑出”第二 Attempt。跨 Attempt 路径仍只有确定性运行时测试覆盖；这是一个未验证限制，不用脚本化模型或确定性测试冒充实模型证据。原始结果保存在 `eval-results/round9-multistage-real.json`，确定性夹具验证保存在 `eval-results/round9-multistage-validation.json`。

### 7.5 跨 Attempt 专项三次真实实验（仍未出现跨 Attempt）

2026-11-03 使用同一真实模型 `deepseek-flash` 执行了 3 次受控实验，任务分别为 `tr-r9-quantity-consumers`、`tr-r9-quantity-contract` 和 `tr-r9-quantity-split`。三次都是第一次 Attempt 直接通过可见测试，`attempt_count=1`、`修复尝试回滚=0`，没有失败 Attempt、诊断失效或第二次诊断。第 3 次目标/回归/隐藏验收全部通过，Reviewer 独立批准，`final_success=true`；第 1 次隐藏验收发现“非法新库存 SKU 被写入零值键”的真实语义缺陷，第 2 次的隐藏验收最初对非文本输入异常子类过度约束，修正后 6/6 通过。

因此，跨 Attempt 能力在真实模型上仍为**未验证**。原因分类是模型策略：模型在首次诊断阶段读取了全部可见测试、源码调用方和回归要求，把目标修复与消费者容错合并到首个补丁；不是运行时阻止了回滚，也不是运行时把失败误判为成功。专项记录、逐次 Attempt/Diff/测试/Reviewer 证据和成本见 [testrepair_iteration_validation.md](testrepair_iteration_validation.md)。

## 8. 最终测试、部署与演示步骤

### 8.1 环境准备

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

复制 `.env.example`，在进程环境中配置：

```dotenv
OPENAI_API_KEY=<provider-key>
OPENAI_BASE_URL=https://api.deepseek.com
MODEL_NAME=deepseek-flash
```

运行时只读取 `OPENAI_*`。如果本地 `.env` 使用 `DEEPSEEK_*` 命名，需要在启动进程时映射：

```powershell
$env:OPENAI_API_KEY=$env:DEEPSEEK_API_KEY
$env:OPENAI_BASE_URL=$env:DEEPSEEK_BASE_URL
$env:MODEL_NAME=$env:DEEPSEEK_MODEL
```

不要把真实密钥写入仓库、数据库或报告。

### 8.2 启动

```powershell
$env:AGENT_DB_PATH=".minidevagent/tasks.sqlite3"
$env:AGENT_MAX_STEPS="50"
$env:AGENT_WORKER_MAX_STEPS="12"
$env:AGENT_MAX_SECONDS="600"
python src/main.py <trusted-project-root> --serve --port 8000
```

访问 `http://127.0.0.1:8000/ui/`。API 文档：`http://127.0.0.1:8000/docs`。

### 8.3 自动测试

```powershell
python -m pytest tests -q
```

仓库根的 `pytest.ini` 将默认收集范围固定为 `tests/`，避免把 `evals/` 下的夹具和验收文件当成产品测试。

### 8.4 真实模型集成

```powershell
python scripts/live_agent_smoke.py --execute
```

或从 UI 提交一个受控项目的修复任务。任何真实模型结果都应同时核验：

- `agent_status` 与最终任务状态；
- 是否有真实测试运行和 Reviewer 批准；
- 应用前的原项目是否未变；
- 应用后的可见测试与独立隐藏验收；
- 模型调用、工具调用、token、耗时和终止原因。

### 8.5 Benchmark

```powershell
python scripts/evaluate_testrepair_round5.py evals/testrepair/tasks.v2.json --validate-only
python scripts/evaluate_testrepair_round5.py evals/testrepair/tasks.v2.json --execute `
  --arm baseline_single --arm feedback_iterative `
  --max-test-runs 8 --contract-seconds 300 --timeout 120
```

固定预算建议与本轮一致：`AGENT_MAX_STEPS=50`、`AGENT_WORKER_MAX_STEPS=12`、`AGENT_MAX_SECONDS=600`。

### 8.6 安全演示边界

- 只对可信本地项目演示。
- 不把 `local-trusted` 当成沙箱。
- 容器不可用时不演示容器隔离，并在结论中标记未验证；v0.6.0 已验证测试执行容器，但不要把该验证外推为服务部署或任意不可信代码的隔离保证。
- 演示者必须手动点击批准和应用；UI 不会自动批准。

## 9. 已实现、未验证与风险

### 9.1 已达到交付条件

- 本地单用户 Web/API/SQLite/Worker/SSE 任务链路。
- 真实模型驱动的失败复现、诊断、候选修复、真实测试和 Reviewer 门禁。
- 人工批准才能应用，应用前原项目不变。
- 源文件指纹、revision、`patch_id` 防止过期/重复应用。
- 任务级恢复与失败关闭。
- 凭据脱敏、路径限制、测试文件保护、补丁内容不接受客户端上传。
- 真实浏览器端到端案例和独立隐藏验收。
- v0.6.0：Docker 测试执行容器、Dockerfile 镜像构建与容器 `/health` 验证通过。

### 9.2 需要继续修复或验证

- 容器验证边界：v0.6.0 已实测测试执行容器（禁网、非 root、只读根、资源限制、超时、fail-closed），但未做 Compose 完整编排运行；容器验证不等同生产级安全沙箱。
- 真实模型跨 Attempt 自主回滚：浏览器案例、独立多阶段探针和 2026-11-03 的 3 次专项实验都是首次 Attempt 通过；全量 A/B 的 20 次执行也全部只产生 1 个 Attempt，`修复尝试回滚` 计数为 0。跨 Attempt 路径目前只有确定性运行时测试覆盖，尚未由真实模型验证。三次专项实验均为首次成功，达到预定上限后停止；详见 [testrepair_iteration_validation.md](testrepair_iteration_validation.md)。
- 真实上游仓库完整交付：Click #2819 第四次候选补丁目标/隐藏验收通过但全量回归失败，第五次严格预算验收无补丁、无 Reviewer/审批；未完成端到端交付。详见 [Click 验证记录](testrepair_realworld_validation.md)。
- Reviewer 仍有重复报告/调用效率问题（Round 5.1 已记录），可能消耗预算，尚未完全消除。
- 单 Worker、单用户、无认证，不能直接公网部署。
- 任务恢复是任务级重试，不是模型上下文/工具状态的精确续跑。
- 多文件应用不是原子文件系统事务。
- Windows 子进程清理不保证覆盖所有逃逸后代。

### 9.3 不得对外宣称

- 不得宣称已经实现经过验证的生产级安全沙箱。
- 不得把测试执行容器的实测外推为 Compose 服务编排或任意不可信代码隔离已经验证。
- 不得宣称 Click 真实仓库修复已端到端完成：最终验收无补丁、无 Reviewer/审批；第四次候选补丁的全量回归失败。
- 不得宣称所有真实模型任务都能首次修复。
- 不得把脚本化模型、硬编码修复或强制成功计入真实自主迭代。
- 不得把 SSE 重放说成 Agent 断点续跑。
- 不得把 `running` 或失败运行说成 `completed`。

## 10. 简历与面试亮点（仅基于真实实现和结果）

- 设计并实现了一个 Supervisor 主导的串行多 Agent Python 修复运行时：角色隔离、单一写入、证据账本、共享预算和独立 Reviewer。
- 实现了候选工作副本、RepairContract、诊断/测试门禁、checkpoint、Attempt 回滚和失败反馈分类；项目原文件在人工应用前保持不变。
- 实现了 SQLite 持久化异步任务、单 Worker 原子认领、任务级恢复、只读 SSE 和原生 Web 控制台。
- 用真实 DeepSeek 模型完成浏览器端到端修复：34 次模型调用、45 次工具调用、509,550 tokens、199.6 秒，最终隐藏验收 5/5 通过（该案例为首次 Attempt 成功）。
- 在同一 v2 manifest、同一模型和同一预算下完成 20 次真实模型 A/B：单次修复臂 10/10，反馈迭代臂 9/10，两臂合计 **19/20 严格交付成功**；未把 B 的唯一预算耗尽失败改写成成功。与 5.1 之前的合并数据相比，A 从 3/10 提升到 10/10，B 从 1/10 提升到 9/10，token 与耗时也下降（比较口径不完全一致，见 6.3）。
- 通过真实集成暴露并修复了 RepairContract 序列化重新加载缺陷，并补了回归测试。
- 在 Round 9 无 Docker 的 Windows 环境中明确区分了“容器命令参数测试”和“真实容器隔离验证”；v0.6.0 补齐真实容器后端验证，但仍区分测试执行容器与生产级沙箱。

## 11. Round 9 测试与验证结果（历史）

以下为 Round 9（2026-11-02/03）的历史数字；v0.6.0 封版结果见 §12。

2026-11-02 在 Windows 11 Pro 10.0.26200、CPython 3.12.7、pytest 8.4.2 环境完成最终检查；2026-11-03 补充跨 Attempt 专项验证后重新运行：

| 检查 | 命令 | 实际结果 |
|---|---|---|
| 完整自动化测试 | `python -m pytest tests -q` | **288 passed, 2 skipped in 110.82s**（专项修改后重跑） |
| 修复机制定向测试 | `python -m pytest tests/test_repair_iteration.py tests/test_repair_rollback.py tests/test_repair_replanning.py tests/test_repair_feedback.py tests/test_repair_contract.py -q` | **34 passed in 14.07s** |
| 跨 Attempt 专项夹具确定性验证 | `python scripts/validate_testrepair_benchmark.py --manifest evals/round9_iteration/tasks.json` | **3/3**；三套夹具可见测试与隐藏验收均按预期由失败转为通过 |
| 跨 Attempt 专项真实模型实验 | 见 [testrepair_iteration_validation.md](testrepair_iteration_validation.md) | 3 次完成，均为首次 Attempt 通过；跨 Attempt 未出现，记为未验证 |
| 持久化/SSE/审批/契约定向测试 | `python -m pytest tests/test_task_persistence.py tests/test_task_cross_process.py tests/test_web_ui.py tests/test_task_sse.py tests/test_repair_contract.py -q` | **42 passed in 17.16s** |
| 主流程冒烟 | `python scripts/smoke_test.py` | `smoke tests passed` |
| 维护任务冒烟 | `python scripts/maintenance_smoke_test.py` | `maintenance smoke tests passed` |
| v2 manifest 配置检查 | `python scripts/evaluate_testrepair_round5.py evals/testrepair/tasks.v2.json --validate-only` | 10 个任务、2 个臂、`scripted_model_used=false` |
| 多阶段夹具确定性验证 | `python scripts/validate_testrepair_benchmark.py --manifest evals/round9_multistage/tasks.json` | **1/1**；可见 4 失败→4 通过，隐藏验收 6 失败→6 通过 |
| 真实模型全量 A/B | 见 6.1 命令 | 20/20 行完成，A 10/10、B 9/10 |
| 真实浏览器 E2E | Chrome headless + CDP | 11 个步骤通过，隐藏验收 5/5，原项目在应用前未变 |
| 真实多阶段探针 | 见 7.4 | 1 次执行完成，首次 Attempt 通过；跨 Attempt 未出现 |

两个 skip 的准确原因：

```text
SKIPPED tests/test_test_execution.py:210
  Docker daemon and python:3.12-slim image unavailable
SKIPPED tests/test_workspace.py:259
  Symlinks unavailable: [WinError 1314] 客户端没有所需的特权
```

该 Docker skip 是 Round 9 的状态，**不构成容器隔离通过**；v0.6.0 已补做真实容器验证（§12），但该验证只覆盖测试执行容器。符号链接测试因 Windows 当前账户缺少创建符号链接权限而跳过，不能据此宣称符号链接逃逸已被实测拦截。

补充检查：

- `eval-results/round9-v2-ab.json` 共 20 行、8,382,240 字节，SHA256 `9402b27782279e4733231574202c804a4cdf63bb0f074395133365c708e3007f`；其中 `test_execution_backend` 全为 `local-trusted`（70 次）、`os_sandbox` 全为 `False`（289 次）、`original_unchanged` 全为 `True`（44 次）。
- 对浏览器 E2E SQLite 的 `tasks/runs/attempts/events/approvals` 全表扫描，以及 `eval-results`/`docs` 文本扫描，未发现 `sk-*`、`DEEPSEEK_API_KEY` 或 Bearer token 模式；`.env` 仍被 `.gitignore` 忽略。
- 真实多阶段探针报告 SHA256 `b899e7233a154f11e24f2e688bc6f2c761854ec00f0c2ebf2fe3e4883334b5c0`；浏览器 E2E 报告 SHA256 `df5ca1994d35984ed43290207f5a4c66fac2651006db22efe8b5726ec88a9140`。
- 本轮所有真实模型执行均使用 `deepseek-flash`，未使用 `ScriptedModel` 替代；失败行保留为失败。

## 12. v0.6.0 封版验证与发布边界（2026-12-14）

版本：`src/api/__init__.py`、API `/health`/OpenAPI、Dockerfile 标签均为 **0.6.0**。本版冻结核心功能，不新增模块、不重构架构；本轮封版检查未调用真实 LLM。

### 12.1 当前离线与启动验证

| 检查 | 实际结果 |
|---|---|
| 全量离线测试 `python -m pytest tests -q` | **309 passed, 1 skipped in 111.59s** |
| 编排/契约/执行器定向测试 | **39 passed** |
| `scripts/smoke_test.py` | `smoke tests passed` |
| `scripts/maintenance_smoke_test.py` | `maintenance smoke tests passed` |
| `scripts/validate_public_benchmark.py` | `ok: true`；10 个任务；`model_calls: 0`；`fixture_code_executed: false` |
| `pip check` | `No broken requirements found.` |
| Dockerfile 构建 | `testrepair-agent:0.6.0` 构建成功 |
| 容器启动 `/health` `/ui/` `/docs` | **200 / 200 / 200**；版本 0.6.0 |
| Compose 配置校验 | `docker compose config` 退出码 0 |

唯一 skip 是 Windows 当前账户缺少创建符号链接权限（`WinError 1314`）；Docker 测试执行集成用例通过。

### 12.2 固定评测集口径

固定 v2 任务集（`evals/testrepair/tasks.v2.json`，10 个任务、两臂）保持 **19 / 20 次严格交付成功**：A 臂 10/10，B 臂 9/10。严格交付成功指可交付终态、可见目标/回归测试通过、独立隐藏验收通过并形成待人工审批候选；B 的 `tr-01-clamp-boundary` 预算耗尽失败按失败计入，不按补丁内容补分。该结果是单次小样本 A/B，不能外推为通用软件工程能力。

### 12.3 Click 真实仓库边界

Click issue #2819 专项验收不改变上述 19/20 口径，也不构成一次成功的真实仓库交付：

- 第四次复验产生了候选补丁：目标 2/2、独立隐藏验收 4/4，但全量回归 **4 failed / 1831 passed**（`test_info_dict`），未进入 Reviewer/审批。
- 第五次严格预算验收（真实 `deepseek-chat`，55 calls / 900s / 900,000 reported tokens）终态 `blocked`、434.85s、48 次模型调用、**916,768 tokens**；只有目标基线，**无补丁、无 Attempt、无 Reviewer、无审批**。
- 真实模型跨 Attempt 自主回滚仍未验证；A/B 与三次专项实验都在首次 Attempt 通过。
- 结论：真实开源仓库修复**未完成端到端验收**，不能以“真实仓库修复已验证”封版；容器隔离与执行器反馈修复是独立成立的。

### 12.4 发布前检查与剩余事项

1. **LICENSE：已加入 MIT License。** Copyright (c) 2026 nnwang2025；第三方依赖与再分发说明见 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)。
2. **本地 `.env` 含真实密钥。** 该文件已被 `.gitignore` 忽略，未进入 tracked 文件或 Git 历史；发布前仍建议轮换该 key，并再次确认 `.env` 未被暂存。
3. **本地自定义 ref。** `main` 历史未包含 evaluator-only 的 `oracle/`、`acceptance/`、`reference_solutions.py` 或 source zip；但本地 `refs/agents/...`、`refs/codex/...` 指向含这些材料的检查点。发布时只执行 `git push origin main`，不要使用 `git push --mirror` / `--all`；也可在确认不再需要后删除这些本地 ref。
4. **版本标签。** 当前无 `v0.6.0` tag；应在最终提交后创建并单独推送。
5. **Compose 完整运行。** 仅验证了 `docker compose config`，未启动 Redis/API/CLI 全编排。

### 12.5 封版建议

- **可以作为工程执行系统 v0.6.0 封版**：离线回归、公开 Benchmark 校验、冒烟、Dockerfile 构建与服务容器健康启动均通过，固定 v2 评测口径明确为 19/20。
- **不可以宣称“真实 GitHub 仓库修复已验证”**：Click #2819 未完成端到端交付，跨 Attempt 真实模型能力未验证。
- MIT LICENSE 已加入；在轮换本地 `.env` 密钥、确认只推送 `main` 而不推送自定义 ref、创建 `v0.6.0` tag 后，即可进入正式发布流程。

本轮未 approve/apply 任何真实候选，未 commit/push，未修改 `evals/` 下的评测记录。
