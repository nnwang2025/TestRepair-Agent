# MiniDevAgent 学习路线：从能读 Python 到能解释、调试和修改系统

适用起点：能读懂 Python，尚不熟悉 Agent 和工程架构。

现在就可以开始。当前实现已经覆盖一次工程任务的主要机制，也留下了真实失败案例。学习目标是掌握它为什么这样设计、运行时实际做了什么、哪些地方仍不可靠。真实任务表现及限制见 [验证记录](evals/real_world/RESULTS.md)。

按一次请求的数据流阅读。每节只追踪几个函数，读完后用自己的话解释，再对照一个测试或运行记录。节次表示阅读顺序，不要求一天学完一节。

## 先分清五个概念

| 概念 | 在这个项目里是什么 | 不能混淆的地方 |
|---|---|---|
| 模型 | 接收消息和工具定义，返回文字或结构化调用请求 | 请求“修改文件”不等于已经修改文件 |
| Agent | 有角色、上下文、可用动作，并能多轮根据观察选择行动的执行单元 | 数模型 API Key、类名或提示词段数不能确定 Agent 数量 |
| 运行时 | Python 程序，组织循环、执行请求、管理状态和预算 | 模型选择下一步，运行时决定该动作能否执行 |
| 工具 / Skill | 工具完成读写、测试等动作；Skill 封装已有的分析或编辑能力 | 当前 Skill 是 Python 类，不是另外一个独立决策 Agent |
| 验证 | 运行时检查证据与审查条件；外部评测器另做独立验收 | 运行时接受 completed 不等于完整需求已被客观证明 |

先能解释这三个问题：**谁提出下一步动作？谁真正执行？谁检查是否达到完成条件？**

## 第 1 节：一次请求怎样进入系统

读 [命令行入口](src/main.py) 中的 `run_cli`、`_ask_and_maybe_apply`，接着读 [Harness](src/runtime/harness.py) 的 `create_session` 和 `ask`。第一遍只看分支与函数调用，不展开历史检索和补丁细节。

当前主调用链：

```text
先建立会话：命令行 run_cli / HTTP /session/create
  → HarnessRuntime.create_session：绑定目标仓库，准备会话与历史

再提交任务：命令行 _ask_and_maybe_apply / HTTP /ask
  → HarnessRuntime.ask：选择引擎、传入任务与上下文
  → MultiAgentRunner.run
  → _TeamRun.run：创建工作副本和五个角色会话
  → coordinator 的 loop：模型开始选择动作
  → 返回 status、plan、agent_trace、verification、pending_patch 等结果
  → Harness 保存记录和待审查补丁
  → 用户确认应用时，另行调用 apply_pending_patch
```

`auto` 是选择策略：有可用模型时选择 `multiagent`；`autonomous` 是显式的单 Agent 引擎；`legacy` 是原有 Skill 路由流程。无模型时的只读回退并不是自主多 Agent 执行。

**过关要求：**画出上述调用链；说明 `session_id` 标识会话、`run_id` 标识一次执行、`patch_id` 标识待确认的补丁。说明为什么 `ask` 返回补丁时，目标源码还没有被应用修改。

## 第 2 节：大模型怎样“使用工具”

读 [模型接口](src/llm_client.py) 的 `ToolDefinition`、`ToolCall`、`ChatResponse` 和 `chat_with_tools_multi_turn`；再读 [工程工具](src/runtime/engineering_tools.py) 的 `validate_arguments` 和 `EngineeringTools.execute`。

例如模型可以返回类似下面的动作请求：

```json
{"name": "read_file", "arguments": {"path": "calculator.py", "start_line": 1, "end_line": 20}}
```

接口把请求解析为 `ToolCall`。运行时检查角色权限和参数，再调用 Python 方法；读取结果以 `role="tool"` 消息返回模型，并用 `tool_call_id` 对应原请求。模型下一轮看到的是增加了实际观察的对话。

**过关要求：**能区分工具定义、调用请求、执行结果；能解释为什么一句“我已经改好了”不能当作文件修改记录。找到未知工具和错误参数如何变成反馈。

## 第 3 节：先看懂一个工具反馈循环

先把 [单 Agent 执行器](src/runtime/autonomous.py) 的 `AutonomousRunner.run` 当作简化对照，阅读它的循环主体，再进入多 Agent。它不是当前默认架构，但能少带一层委派概念。

追踪：构造 messages → 调用模型 → 执行 tool calls → 记录 observation → 追加消息 → 再调用模型。重点看出错、重复动作、预算耗尽和 `finish` 分支。

对照 [单 Agent 测试](tests/test_autonomous.py) 的 `test_real_test_feedback_drives_multifile_correction`。

**过关要求：**指出下一步在哪里由模型选择，哪些限制由代码固定；解释“根据测试反馈纠错”发生在下一次模型调用，而不是 Python 自动知道应该怎样修代码。

## 第 4 节：从一个循环到多个角色

读 [多 Agent 执行器](src/runtime/multiagent.py)，按这个顺序展开：

1. `ROLE_TOOLS`、`ROLE_PROMPTS`、`ROLE_SCOPES`：角色的能力与交付范围。
2. `AgentSession`：每个角色自己的消息组、可见证据和计数。
3. `_TeamRun.run`、`loop`：角色创建与共同的执行循环。
4. `delegate`、`report`：委派与返回控制权。
5. `messages`、`public_state`：模型每轮实际能看到什么。

Supervisor 可调用 `delegate` 选择 planner、explorer、engineer 或 reviewer；角色名字不是独立工具名。各角色在一次任务中保留自己的对话，通过报告和指定证据交换信息。新任务会创建新的一组角色会话，历史摘要由 Harness 另行传入。

当前采用串行委派，只有 Engineer 能写源码；不是五个角色同时改文件。角色职责固定，下一次委派由模型选择，不要求每项任务都调用全部角色。

先读 [多 Agent 测试](tests/test_multiagent.py) 的 `test_read_only_analysis_can_use_fewer_workers_and_real_skill`，再读 `test_review_failure_redelegates_engineer_and_rechecks_real_multifile_patch`。

这两个测试中的 `RoleModel` 按预设脚本返回模型动作，目的是稳定验证机制；实际文件操作、Skill 和测试进程仍会执行。测试脚本固定，不代表真实模型执行时也按该脚本走，更不能据此声称模型会自主解决相同任务。

**过关要求：**画出一次 reviewer 返回 revise、coordinator 重新委派 engineer、再次 reviewer 检查的过程。说明为什么共用一个底层模型仍有多个独立角色上下文。

## 第 5 节：Skill 怎样真正接入

读 [Skill 适配层](src/runtime/skill_bridge.py) 的 `SKILL_CLASSES`、`ROLE_SKILLS`、`definitions` 和 `execute`；沿一次 `function_analysis` 调到 [FunctionExplainSkill](src/skills/function_skill.py)，再沿 `code_edit` 调到 [CodeEditSkill](src/skills/code_edit_skill.py) 的 `_proposed_edit`。

默认多 Agent 路径会给编辑类 Skill 传 `proposed_content`，并以 `allow_model=False` 构造它。代码由 Engineer 的模型提出，Skill 校验和生成候选修改，不在内部再偷偷调用一个模型。最终写入仍通过 `EngineeringTools`。

注意 `proposed_content` 的契约是完整文件内容；局部函数片段不满足保留其余源码的任务要求。精确局部修改还可以使用 `replace_text`，它要求旧文本在当前文件中恰好匹配一次。

对照 [Skill 测试](tests/test_skill_bridge.py) 的 `test_all_six_read_skills_really_execute_and_share_evidence`、`test_both_edit_skills_execute_without_nested_llm_or_symbol_guessing`、`test_read_roles_advertise_only_parameters_they_can_execute`。

**过关要求：**追踪一次工具名、Skill key、Python 类名之间的映射；解释只读角色为何不应该看到编辑参数，以及 Skill 和 Agent 各自做了什么。

## 第 6 节：副本、证据、测试和审查

这一节分两次读更容易。

先读 [Workspace](src/runtime/workspace.py) 的构造、`revision`、`export_patch`、`apply`。再读 [工程工具](src/runtime/engineering_tools.py) 的 `run_check`、`verification`、`finish`，以及 [多 Agent 执行器](src/runtime/multiagent.py) 的 `report` 和 `execute` 中的完成检查。

| 标识或状态 | 含义 |
|---|---|
| evidence ID，如 e1 | 证据账本里的一个观察条目，不是模型随意编的标签 |
| candidate revision | 候选文件内容的指纹；后续修改会改变它 |
| plan version | 验收计划的版本；重规划会影响已有审查批准 |
| handoff ID | 一次委派；Reviewer 必须在自己的当前委派中检查 diff 和行为 |
| pending patch | 可供查看的候选修改；能否应用还取决于状态、补丁身份和源码是否过期 |

语法检查不证明行为正确，零测试不证明验证成功，Engineer 的测试也不能冒充 Reviewer 亲自做的检查。运行时门禁检查这些条件；外部评测器随后才用未提供给 Agent 的测试评价任务效果。

临时目录隔离的是候选文件，不是操作系统沙箱。测试进程仍会执行仓库代码；这也是为何学习实验选可信的小仓库。

对照 [多 Agent 测试](tests/test_multiagent.py) 的 `test_reviewer_cannot_reuse_engineer_check_as_own`、`test_replanning_invalidates_review_approval`，以及 [副本测试](tests/test_workspace.py) 的 `test_stale_file_rejects_entire_batch`。

**过关要求：**解释“测试通过后又改了一行代码，为什么不能沿用旧批准”；解释“审查时是 A 补丁，应用时为何不能随便传入 B 补丁”。

## 第 7 节：失败恢复、上下文和会话

回到 [多 Agent 执行器](src/runtime/multiagent.py) 阅读 `budget`、`repeat_fingerprint`、`delegate` 的部分证据处理和 `messages` 的上下文裁剪。结合 [Harness](src/runtime/harness.py) 的会话锁、待审查补丁、`_persist_run`，再读 [会话状态](src/runtime/state.py)。

一次委派失败可以保留当前版本的部分观察；这些事实能交给另一个角色继续查，但不能直接包装成“任务完成”。Worker 新委派有新的局部重复计数，Supervisor 仍保留跨委派防循环。预算由所有角色共享，增加角色不会免费增加调用额度。

读 [历史采集入口](src/ingestion/pipeline.py)、[热记忆](src/memory/hot_memory.py) 和 [冷记忆](src/memory/cold_memory.py) 时，只先追踪 `create_session` 如何获得 records，以及 `ask` 如何传入历史。默认多 Agent 的历史检索走 `recall_memory` / `_SuppliedMemory` 的词法路径，不等于所有向量检索实现都参与了本次运行。

对照 `test_partial_evidence_requires_explicit_followup_report_before_finish` 和 `test_shared_model_budget_includes_nested_worker_turns`（位于 [多 Agent 测试](tests/test_multiagent.py)）。

**过关要求：**区分一次会话、一次任务、一次委派的状态寿命；说明为什么不能删除一半工具对话来节省上下文；说明 Redis 记忆支持不等于会话和锁已经分布式化。

## 第 8 节：入口统一、评测和真实失败复盘

读 [API 路由](src/api/routes.py) 和 [请求/响应结构](src/api/schemas.py)，核对命令行与 HTTP 都调用同一个 Harness。对照 [接口测试](tests/test_harness.py) 的 `test_api_roundtrip_trace_and_patch_identity`。

随后读 [评测说明](evals/README.md) 和 [评测运行器](scripts/evaluate_agent.py) 的 `run_task`、`run_acceptance`、`summarize`。看懂基线、候选副本、独立验收和模型宣称状态为何分别记录。

最后拿 [真实失败报告](evals/real_world/RESULTS.md) 中的 xfrange 复测做一次复盘：Planner/Explorer 已报告，Engineer 把局部代码作为整文件内容提交，测试暴露错误后仍使用旧行号，最终预算耗尽。

写一张自己的因果表：

| 实际观察 | 你的解释 | 对应代码 | 最小改进设想 | 如何验证 |
|---|---|---|---|---|
| 候选模块丢失其余内容 | 完整文件契约与局部修改意图不匹配 | SkillBridge / CodeEditSkill / write_file | 比较局部编辑接口与修改前检查的取舍 | 不破坏无关符号，也不误拒合法重构 |
| 修改后继续读取原行号 | 模型没有根据新文件状态重新定位 | read_file / search_text / 工具反馈 | 让错误反馈携带有用的当前文件信息 | 观察是否恢复定位并最终通过验收 |

这些是学习后的候选改进，不是已完成的修复。先复现问题，再决定修改和回归，最后用真实任务检查效果；不要为了一个失败样本直接堆更多角色。

**过关要求：**解释离线回归、参考解验收和 Agent 任务成功率的区别。知道当前评测可对 needs_review 的补丁做独立验收，因此补丁正确与完整自主交付要分别统计。

## 最后补读：历史实现与可选模块

| 文件或目录 | 当前定位 | 阅读时注意 |
|---|---|---|
| [src/agents](src/agents) 与 [src/prompts](src/prompts) | 原有 Agent 类、提示词；部分由 legacy 路径使用 | 默认五角色在 multiagent.py 创建；Harness 的 planner.llm 被新引擎复用，不意味着旧 PlannerAgent.plan 负责默认规划 |
| [src/mcp](src/mcp) 与 [patch_generator.py](src/runtime/patch_generator.py) | 原有编辑路径的工具与补丁封装 | MCPClient 是进程内对象分发；此目录本身不证明已实现协议传输。默认多 Agent 写入走 EngineeringTools / Workspace |
| [context_manager.py](src/runtime/context_manager.py) | legacy 的上下文组织 | 默认角色上下文的组织与裁剪应读 multiagent.py 的 messages |
| [Redis 支持](src/memory/redis_backend.py) | 可选记忆后端 | 会话注册表和执行锁仍在当前进程内 |
| [config.py](src/config.py)、[日志](src/utils/logger.py)、依赖与容器配置 | 启动和运行支撑 | 区分配置被读取、分支实际使用、功能经过验证这三个层次 |

学完整体以后再逐项补读，能说明哪些走在默认路径上、哪些用于对照或兼容，就比记住目录名更有价值。

## 第一轮学习的实际动作

先完成第 1～2 节，然后读第 4 节提到的只读分析测试。可以在项目根目录运行：

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_multiagent.MultiAgentTests.test_read_only_analysis_can_use_fewer_workers_and_real_skill -v
```

这条测试不调用真实模型。结合断点观察 `RoleModel.chat_with_tools_multi_turn`、`_TeamRun.execute` 和 `delegate`；确认角色消息没有互相全量复制、Skill 被实际执行、原项目未产生补丁。

随后阅读有审查驳回的集成测试，并按需单独运行：

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_multiagent.MultiAgentTests.test_review_failure_redelegates_engineer_and_rechecks_real_multifile_patch -v
```

观察 `handoffs`、`agent_trace`、`verification.checks` 与 `pending_patch`。测试结束会清理临时目录，需要查看文件时在清理前暂停调试。真实模型实验放在能读懂轨迹之后，并保留之前的失败报告。

## 怎样判断自己已经“吃透”

- 不看 README，能从用户输入讲到补丁交付，并指出主要函数。
- 能解释模型决策、程序约束、Skill 执行和外部验收的边界。
- 能从一条失败轨迹定位到具体代码，分清模型错误、工具设计问题、测试问题和环境问题。
- 能修改一个有明确目的的小行为，并用相关回归证明未破坏已有条件。
- 能说明多 Agent 相比单 Agent 多了什么开销、解决了什么问题，以及当前还缺什么实测证据。
- 面对整文件误改、旧证据、超时、未运行测试等反例，能说明哪些会被拦住、哪些仍会导致任务失败。

学习完成的标志是能够解释、预测、调试和修改。后续优化优先选择你已经能复现和验证的问题。
