# TestRepair Agent

面向可信 Python 项目的自主测试诊断与修复 Agent。

TestRepair Agent（内部包名 `MiniDevAgent`）接收一个修复目标或失败测试，在候选工作副本中复现问题、定位代码、生成补丁、运行目标与回归测试，再由独立的 Reviewer 检查当前候选版本。运行结束后不会自动修改原项目：补丁先进入人工审批，只有明确批准并再次确认应用，才会经过源文件指纹和 revision 校验写入项目。

当前版本：**v0.6.0**（2026-12-14）。本版冻结核心功能，只做一致性、发布材料与离线验证整理。

> **定位边界**：这是一个面向本地可信仓库的工程执行系统，不是通用软件工程平台，也不是操作系统级安全沙箱。评测样本为 10 个小型 Python 修复夹具；结果不能外推到任意上游 issue、大型仓库或生产环境。

## 目录

- [核心能力](#核心能力)
- [技术栈](#技术栈)
- [系统架构](#系统架构)
- [Web 控制台](#web-控制台)
- [快速开始](#快速开始)
- [Benchmark 结果](#benchmark-结果)
- [验证边界与已知限制](#验证边界与已知限制)
- [测试与 CI](#测试与-ci)
- [项目结构](#项目结构)
- [文档](#文档)
- [License](#license)

## 核心能力

| 能力 | 实现 |
|---|---|
| 失败复现与诊断 | 在候选副本运行可见测试，保存结构化失败信息、目标测试和候选 revision |
| Multi-Agent 协作 | Supervisor 动态委派 Planner、Explorer、Engineer、Reviewer；串行委派、单一写入角色 |
| 候选工作副本 | 所有编辑先发生在临时工作副本；按源文件指纹和 revision 判断证据是否仍然有效 |
| 结构化测试反馈 | `unittest` / `pytest` 的命令、输出、退出码、超时和测试数回传给角色，而不是只给一句“失败” |
| 独立 Reviewer | Reviewer 亲自检查当前 diff，并在当前 candidate revision 上运行测试；不能修改代码 |
| Finish Gate | 修改任务声明完成前，检查证据、验收条件、候选 revision 和独立审查批准 |
| Attempt 与回滚 | 实现 Attempt、checkpoint、结构化失败反馈和回滚路径；真实模型的跨 Attempt 行为尚未验证 |
| 人工交付 | 补丁只作为候选展示；批准不等于写入，应用前再次校验指纹、revision 和 `patch_id` |
| 任务服务 | FastAPI + SQLite 持久化任务、Run、Attempt、Event、Approval；单 Worker 异步执行 |
| 实时观察 | 只读 SSE 事件流和原生 Web UI；刷新后从 SQLite 恢复历史，断线重连不续跑 Agent |
| 可复用 Skill | 8 个分析、历史与编辑 Skill，通过 `invoke_skill` 接入多 Agent 角色，也服务 legacy 引擎 |

`completed` 表示运行时交付检查通过，**不等于需求已被完整证明**。验收条件仍由模型提出，测试通过也只覆盖这些测试检查的行为。

## 技术栈

| 层 | 技术 |
|---|---|
| 语言与运行时 | Python 3.12、`unittest` / `pytest` 子进程 |
| Agent Runtime | 本项目实现的 Supervisor 编排、角色工具循环、证据账本、共享预算 |
| 模型接入 | OpenAI 兼容 Chat Completions API，支持多轮 tool calling；固定 v2 A/B 使用 DeepSeek `deepseek-flash`，Click 真实仓库专项验收使用 `deepseek-chat` |
| Web 服务 | FastAPI、Pydantic v2、Uvicorn |
| 持久化 | SQLAlchemy 2.x、SQLite（WAL、外键、`busy_timeout`） |
| 前端 | 无构建步骤的原生 HTML / CSS / JavaScript；SSE |
| 可选组件 | Redis 会话记忆；Docker 测试执行容器（已实测）；Dockerfile 镜像构建与容器 `/health` 已实测；Compose 仅做配置校验 |

多 Agent 编排由本项目运行时实现，不依赖 LangGraph、CrewAI 或其他 Agent 框架。

## 系统架构

### Multi-Agent Runtime

```mermaid
flowchart LR
    U["用户任务<br/>修复目标 / 失败测试"] --> S["Supervisor<br/>coordinator"]

    S -->|delegate| P["Planner<br/>计划与验收条件"]
    S -->|delegate| E["Explorer<br/>定位代码与证据"]
    S -->|delegate| G["Engineer<br/>修改与运行测试"]
    S -->|delegate| R["Reviewer<br/>独立验证当前 revision"]

    P -->|report| S
    E -->|report| S
    G -->|report| S
    R -->|"approve / revise"| S

    subgraph Shared["共享执行上下文"]
        W["Candidate Workspace<br/>单一写入者"]
        L["Evidence Ledger<br/>证据 ID 与时效"]
        B["Shared Budget<br/>模型调用 / 工具 / 时间"]
        T["Test Runner<br/>unittest / pytest"]
    end

    P -.->|只读| W
    E -.->|只读| W
    G -->|"write / edit"| W
    G --> T
    R --> T
    S --> B
```

各角色共享候选工作副本、证据账本和全局预算，但不共享完整模型对话：角色通过 `report` 和证据 ID 交换结论。当前采用**串行委派、单一写入角色**，没有并行修改同一仓库。

| Agent | 权限与职责 |
|---|---|
| `coordinator` | `delegate` / `team_state` / `finish`；动态委派和汇总，不能直接读写代码或执行测试 |
| `planner` | 读取、搜索、分析 Skill、`update_plan`；维护验收条件，不能修改代码 |
| `explorer` | 读取、搜索、历史与分析 Skill；定位代码和证据，不能修改计划或代码 |
| `engineer` | 读取、修改、测试和全部 Skill；不能自行改写验收条件或批准交付 |
| `reviewer` | 读取、测试、分析 Skill；独立审查，不能修改代码或验收条件 |

### 从失败测试到人工交付

```mermaid
flowchart TD
    A["失败测试 + 修复目标"] --> B["复现与诊断"]
    B --> C["在候选工作副本生成补丁"]
    C --> D["运行目标测试与回归测试"]
    D -->|失败| E["结构化失败反馈<br/>命令 / 输出 / 退出码 / 测试数"]
    E --> C
    D -->|通过| F["Reviewer 独立检查 diff<br/>并运行当前 revision 测试"]
    F -->|revise| C
    F -->|approved| G["Finish Gate<br/>证据 + 验收条件 + 当前候选"]
    G --> H["候选补丁<br/>尚未写入项目"]
    H --> I["人工审批"]
    I -->|拒绝| J["丢弃候选，保留审计记录"]
    I -->|批准并应用| K["校验源文件指纹 / revision / patch_id<br/>逐文件原子写入，失败回滚"]
    K --> L["项目文件更新"]
```

在反馈迭代臂中，运行时可保留 Attempt 历史并在测试失败后重新修改；本轮真实模型运行没有触发第二次 Attempt，因此图中的重试路径不能视为已经在真实模型中验证。

### FastAPI、SQLite、Worker、SSE 与 Web UI

```mermaid
flowchart LR
    UI["Web UI<br/>原生 HTML / CSS / JS"] -->|REST| API["FastAPI"]
    UI -->|只读 SSE| API
    API --> DB[("SQLite<br/>Task / Run / Attempt / Event / Approval")]
    API --> TM["TaskManager<br/>单 Worker + 租约"]
    TM --> DB
    TM --> RT["Agent Runtime<br/>Harness / MultiAgentRunner"]
    RT --> WS["候选工作副本"]
    RT --> TR["测试执行后端<br/>local-trusted / container"]
    API --> STATIC["/ui 静态资源"]
```

- 任务写入 SQLite，单 Worker 认领并执行；服务重启时按状态恢复或要求人工处理。
- SSE 只读取已持久化事件，通过 `Last-Event-ID` 或 `after` 游标补发；断开连接不会取消或续跑任务。
- Web UI 支持任务列表、阶段与预算、测试结果、时间线、候选 diff、人工批准和应用。
- API 没有身份认证，默认只应监听本机；不要直接公开部署。

## Web 控制台

以下截图来自本地演示数据库和合成的 `clamp` 修复任务，已移除本机绝对路径、凭据和真实模型调用记录；它们是 UI 展示，不是 v2 Benchmark 的运行结果。

| 任务列表 | 任务详情 |
|---|---|
| ![任务列表](docs/assets/ui-task-list.png) | ![任务详情](docs/assets/ui-task-overview.png) |
| **Agent 执行时间线** | **候选补丁 Diff 与人工审批** |
| ![Agent 执行时间线](docs/assets/ui-agent-timeline.png) | ![候选补丁 Diff](docs/assets/ui-patch-diff.png) |

UI 不使用 `innerHTML` / `eval` 渲染服务端数据，代码片段和 Trace 作为文本写入 DOM；页面设置 CSP、`nosniff`、`no-referrer` 和禁止 iframe 嵌入。历史 headless Chrome E2E 曾跑通任务详情、时间线和补丁流程，但本 README 截图使用脱敏演示数据。

## 快速开始

### 环境要求

- Python 3.12（开发与 CI 验证版本）
- 一个支持多轮 tool calling 的 OpenAI 兼容模型端点
- 仅对可信 Python 仓库运行测试；工作副本是文件隔离，不是 OS 沙箱

### 安装

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

Linux / macOS：

```bash
python3.12 -m venv .venv
./.venv/bin/python -m pip install -r requirements-dev.txt
```

### 配置模型

复制 `.env.example` 为 `.env`，填入你自己的端点信息：

```dotenv
OPENAI_API_KEY=your-api-key
OPENAI_BASE_URL=https://your-provider.example/v1
MODEL_NAME=your-tool-calling-model
TOOL_ONLY=false
APP_PORT=8000
```

`.env.example` 中的端点和模型只是占位示例，不是本轮 Benchmark 配置。运行时只读取 `OPENAI_*` 和 `MODEL_NAME`；不要把真实密钥提交到仓库、日志或数据库。

首次接入先做离线配置检查，再显式执行协议握手：

```powershell
python scripts/check_model.py
python scripts/check_model.py --execute --timeout 30
```

第二条命令会调用模型并消耗额度。`TOOL_ONLY=true` 会阻止模型调用，适合离线测试。

### 使用 CLI

```powershell
python src/main.py "C:\projects\your-python-repo" --engine multiagent --trace
```

非交互调用：

```powershell
python src/main.py "C:\projects\your-python-repo" --engine multiagent --trace `
  --question "修复分页越界问题，保留已有接口行为"
```

任务结束后展示状态、diff 和运行记录。CLI 中可输入 `yes` 或 `:apply` 应用，`:patch` 查看差异，`:discard` 丢弃。`--yes` 只自动确认可交付补丁；失败、受阻或预算耗尽的补丁不会被应用。

### 启动 Web 控制台

```powershell
python src/main.py demo_project --serve --port 8000
```

- Web UI：<http://127.0.0.1:8000/ui/>
- Swagger：<http://127.0.0.1:8000/docs>
- 健康检查：<http://127.0.0.1:8000/health>

任务提交的项目必须位于 `AGENT_PROJECT_ROOT` 允许的根目录内。提交前需要确认目录可信；该确认不替代后端门禁，测试仍以当前用户权限运行。

## Benchmark 结果

### 固定 v2 任务集

当前冻结任务集：[`evals/testrepair/tasks.v2.json`](evals/testrepair/tasks.v2.json)。

- 10 个小型 Python 修复任务，全部为 `task_type: fix`，覆盖单文件逻辑、参数边界、异常处理、数据类型、跨文件调用、可变默认值、异常作用域、数据处理顺序、反馈定位和多缺陷修复。
- 每个任务有可见失败测试、仓库外的隐藏验收测试和参考解；参考解与隐藏验收不进入 Agent 可见仓库。
- v2 manifest SHA256：`b2e1d6ceced7ff3480b7208e4c2f7de2ebc130103368151b2d1b5bad99b8c6f9`。
- 任务规模固定为 10 个小型夹具，不等于上游 issue 集、SWE-bench 或真实仓库分布。

### A/B 实测结果

2026-11-02 使用 DeepSeek `deepseek-flash` 完成一次统一 A/B。两个臂使用同一 manifest、模型、解释器和总预算；每臂 10 个任务，各运行一次：

| 臂 | 配置 | 独立验收成功 | 平均 Agent 耗时 | 总 Token | 平均 Token |
|---|---|---:|---:|---:|---:|
| `baseline_single` | `max_attempts=1` | **10 / 10** | 213.6 s | 5,451,148 | 545,115 |
| `feedback_iterative` | `max_attempts=3` | **9 / 10** | 218.3 s | 5,706,909 | 570,691 |

两臂合计 **19 / 20 次严格交付成功**：A 臂 10/10，B 臂 9/10。这里的“严格交付成功”指运行以可交付终态结束（`completed` / `needs_review`）、可见目标与回归测试通过、独立隐藏验收通过，并形成待人工审批的候选；不按候选补丁内容人工补分。B 的唯一失败是 `tr-01-clamp-boundary` 在 finish gate 前耗尽共享模型调用预算，按失败计入。

固定预算：`AGENT_MAX_STEPS=50`、`AGENT_WORKER_MAX_STEPS=12`、`AGENT_MAX_SECONDS=600`、`max_test_runs=8`、RepairContract 时间 300 秒。

A 臂平均 34.3 次模型调用、47.0 次工具调用；B 臂平均 36.0 次模型调用、49.8 次工具调用。两臂合计 **11,158,057 tokens**（20 次任务运行）。

B 的唯一失败是 `tr-01-clamp-boundary`：任务在 finish gate 前耗尽共享模型调用预算，属于交付编排失败，不是隐藏验收回归。该任务的候选补丁摘要与 A 臂相同，但按运行状态计为失败，没有人工补分。

### 如何解读

- 这是**单次小样本 A/B**，没有重复种子、方差或置信区间。A 高于 B 不能证明单 Agent 普遍优于多 Agent，也不能证明反馈迭代机制无效。
- B 的 `max_attempts=3` 没有带来第二次 Attempt；所有真实运行的 `average_attempts=1.0`、`rollbacks=0`。因此本轮不能宣称多次修复或跨 Attempt 回滚已经得到真实模型验证。
- **Token 成本**以运行时实际返回的 token 统计为准；原始结果中的 `cost` 字段为空，仓库不伪造货币金额。若需要费用，应按供应商当前单价换算，并同时报告样本、模型、预算和失败案例。
- 原始结果保留在评测机器的 `eval-results/round9-v2-ab.json`（默认不提交）；逐任务分析与复现命令见 [最终交付报告](docs/testrepair_final_report.md)。
- 隐藏验收和 reference patch 是评测者材料，**不会发布到公开仓库**；公开克隆只能运行 fixture 结构校验和可见测试，不能重放隐藏验收。

## 验证边界与已知限制

| 项目 | 当前状态 |
|---|---|
| 固定 v2 评测集 | 两臂合计 **19 / 20 次严格交付成功**（A 10/10，B 9/10）；单次 A/B、无重复种子或置信区间，不能外推为通用成功率 |
| 跨 Attempt 真实模型自主回滚 | **未验证**。A/B 和 2026-11-03 的三次专项实验都在首次 Attempt 通过，没有第二 Attempt 或回滚 |
| Click 真实仓库完整交付 | **未成功**。第四次复验候选补丁目标 2/2、隐藏验收 4/4，但全量回归 4 个 `test_info_dict` 失败；第五次严格预算验收在编辑前 `blocked`，无补丁、无 Reviewer、无审批。详见 [Click 验证记录](docs/testrepair_realworld_validation.md) |
| Docker 测试执行容器 | **已实测（2026-12-14）**。独立 Linux 容器、非 root、禁网、只读根、资源限制、超时与 fail-closed；Dockerfile 镜像构建、容器 `/health` 和 `/ui/` 也已验证。Compose 只做了 `config` 校验，未做完整编排运行 |
| 测试执行隔离 | 默认 `local-trusted`，测试以当前用户权限运行，不是安全沙箱；不可信代码需要外部 VM / 容器 |
| 服务部署 | 单 Worker、单进程会话；接口无身份认证；仅适合本机可信环境 |
| Benchmark 外推 | 10 个小型修复夹具，全部为缺陷修复；不能代表功能开发、大型重构或真实上游 issue 成功率 |
| Web UI 截图 | 使用脱敏演示数据，不是真实模型 Benchmark 记录 |
| 浏览器 E2E | 曾用 headless Chrome 做过本地流程验证，但未纳入本轮离线 CI |

## 测试与 CI

### 本地离线测试

```powershell
python -m pytest tests -q
python -m unittest discover -s tests -v
python scripts/smoke_test.py
python scripts/maintenance_smoke_test.py
python scripts/validate_public_benchmark.py
```

v0.6.0 封版时的本机结果：**309 passed / 1 skipped**（skip 为 Windows 符号链接权限；Docker 容器集成用例通过）。

`pytest.ini` 将默认收集范围固定为 `tests/`，避免裸 `pytest` 误收集 `evals/` 下的独立夹具和验收文件。

公开克隆没有隐藏验收材料时，相关评测测试会自动跳过；`validate_public_benchmark.py` 只检查 manifest、fixture 目录、可见测试和隔离边界，不导入 Agent、不调用模型、不执行 fixture 代码。

### 有 evaluator-only 材料时的本地校验

```powershell
python scripts/validate_testrepair_benchmark.py
python scripts/evaluate_testrepair_round5.py evals/testrepair/tasks.v2.json --validate-only
```

这些命令需要本地保留的 `oracle/`、隐藏验收和 reference patch，**不在公开 CI 中运行**。

### GitHub Actions

[`.github/workflows/ci.yml`](.github/workflows/ci.yml) 提供最简离线 CI：

1. Python 3.12 依赖安装；
2. `pytest` 全量离线测试；
3. `validate_public_benchmark.py` fixture 结构校验。

CI 不读取真实 API Key，不调用付费模型，不运行隐藏验收或不可信第三方仓库。

可选的真实模型集成检查需要显式执行：

```powershell
python scripts/live_agent_smoke.py --execute
```

它会消耗已配置模型的额度，结果默认写入 `eval-results/` 下的时间戳 JSON；合成示例的通过不能作为真实仓库成功率。

## 项目结构

```text
src/
  agents/         旧版 Planner / Answer 组件（legacy 引擎）
  api/            FastAPI 路由、任务 API、SSE、UI 路由
  persistence/    SQLAlchemy 模型与 TaskRepository
  runtime/        Harness、MultiAgentRunner、Workspace、TaskManager 等
  skills/         8 个可复用分析、历史与编辑 Skill
  memory/         项目历史与会话记忆
  web/            原生 Web UI 资源
  main.py         CLI 与服务启动入口
evals/
  testrepair/     v2 修复夹具与公开 manifest
  real_world/     固定上游仓库小任务集
  tasks.example.json
scripts/          评测、校验、冒烟与模型检查脚本
tests/            离线运行时与真实子进程回归测试
docs/             评测报告、验证记录与展示截图
.github/workflows/ci.yml
```

评测者材料 `evals/**/oracle/`、`evals/real_world/acceptance/`、`evals/real_world/reference_solutions.py` 通过 `.gitignore` 排除，保留在本地用于独立验证，不进入公开仓库。

## 文档

- [最终交付报告](docs/testrepair_final_report.md)：完整架构、真实模型评测、预算、失败分析和发布边界。
- [跨 Attempt 验证记录](docs/testrepair_iteration_validation.md)：三次专项实验为什么没有验证回滚能力。
- [Click 真实仓库验证记录](docs/testrepair_realworld_validation.md)：issue #2819 的容器隔离、真实模型运行、补丁与未完成交付边界。
- [Eval 评测体系设计](docs/testrepair_eval_system_design.md)：评测指标、公平对照、分层任务集与历史数据审计；这是评测方案与历史审计，不是新的模型评测结果。
- [第三方许可证说明](THIRD_PARTY_NOTICES.md)：直接依赖、宽松许可证清单与 Docker 再分发注意事项。
- [源码学习路线](LEARNING_GUIDE.md)：按一次任务追踪工具循环、多 Agent 协作、Skill、证据和独立验收。
- [评测说明](evals/README.md)：任务格式、指标、正确解读方式和 Round-9 入口。
- [TestRepair Benchmark](evals/testrepair/README.md)：fixture 结构、隔离边界和 evaluator-only 材料说明。
- [真实仓库小任务集](evals/real_world/README.md)：固定上游版本、准备流程和限制。

## License

本仓库采用 [MIT License](LICENSE)，Copyright (c) 2026 nnwang2025。

第三方依赖保留各自许可证；直接依赖清单、再分发注意事项和仓库内代码来源说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
