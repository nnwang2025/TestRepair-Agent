# 固定真实仓库任务集：real-world-small-v1

本套件在两个真实开源 Python 仓库的固定源码快照上提供 3 个工程任务，覆盖功能开发、缺陷修复、重构。**任务由本项目编写；不是 SWE-bench，也不冒充已登记的上游 issue 或上游接受的补丁。** 三份任务初始源码均与锁定的上游归档一致，没有注入人为缺陷。

这是一组范围有限的可重复工程案例，用来检查执行流程和开始收集真实模型结果。仅 2 个仓库、3 个局部任务不能证明普遍的软件工程能力。准备程序和参考答案通过验收，也不等于 Agent 完成了任务。

## 来源和固定版本

| 仓库 | 版本 / 固定提交 | 许可证 |
|---|---|---|
| [more-itertools](https://github.com/more-itertools/more-itertools) | v10.5.0 / `4998a257373f36e91edef7324572ed8df10f39d1` | [MIT，固定版本原文](https://github.com/more-itertools/more-itertools/blob/4998a257373f36e91edef7324572ed8df10f39d1/LICENSE) |
| [boltons](https://github.com/mahmoud/boltons) | 24.0.0 / `992a58c1036fcf4d52cbf3313b6217b7c07b11d9` | [BSD-3-Clause，固定版本原文](https://github.com/mahmoud/boltons/blob/992a58c1036fcf4d52cbf3313b6217b7c07b11d9/LICENSE) |

标签经官方 GitHub API 解析到上述完整 commit；Boltons 使用注解标签，锁定的是该标签指向的 commit。下载使用 commit URL，下载归档的 SHA256、归档根目录、来源 URL 和许可证路径保存在 [sources.lock.json](sources.lock.json)。归档 SHA 不匹配会停止准备，不自动接受新哈希或回退到其他版本。

源码与原始 LICENSE 一起保存在 ignored `eval-results/real-world/repos` 中，不把整份上游代码加入本项目版本控制。准备后输出 `provenance.json`，包含每个任务的源归档哈希、源码树哈希、commit、许可证和空的 `source_mutations` 列表。

## 三个任务

| ID | 类型与任务来源 | 独立验收 |
|---|---|---|
| `more-itertools-chunked-fillvalue` | 为现有 `chunked` 增加 keyword-only `fillvalue`；是本项目提出的新功能要求 | 6 项 unittest，检查 API 形式、显式 None、对象身份、空输入、strict 优先、默认兼容和惰性消费 |
| `boltons-xfrange-negative-step` | 阅读固定版本后发现 `xfrange` 只使用升序终止条件，与同模块 `frange` 的降序行为不一致；没有人为注入修改 | 5 项 unittest，检查降序、单参数、步长方向、边界、zero-step 和生成器行为；错误方向用 islice 限制取值，避免基线无限迭代 |
| `boltons-chunked-postprocess-refactor` | 本项目提出将 `chunked_iter` 的输出类型转换提取为私有 helper 的结构要求 | 5 项行为测试加 1 项结构测试；检查 list/str/bytes、填充值、错误、惰性以及每个 chunk 实际调用 helper，禁止仅新增闲置函数冒充重构 |

完整需求在 [tasks.json](tasks.json)。模型只接收任务描述和被测仓库。验收测试保存在仓库外的 `acceptance/`，由 `evaluate_agent.py` 在模型结束后注入副本。

`reference_solutions.py` 是评测者编写的可行解，用于离线确认验收可满足，**不表示最佳实现、上游接受或任务唯一答案**。它只应用到临时 reference 副本；不会写入已准备的仓库，也不通过 prompt 或工具反馈交给被测 Agent。测试通过之外，仍要审查补丁范围、文档和新增测试质量。

`acceptance/` 和 `reference_solutions.py` 是 evaluator-only 材料，已从公开仓库排除，只保留在评测机器上。公开克隆无法重放隐藏验收；这是防止答案泄漏的有意设计，不是遗漏。

## 准备和离线校验

在项目根目录使用 Python 3.12 执行，无需安装两个目标仓库或 pytest：

```powershell
.\.venv\Scripts\python.exe scripts/prepare_realworld_eval.py --download --verify
.\.venv\Scripts\python.exe scripts/evaluate_agent.py eval-results/real-world/tasks.json --validate-only
```

`--download` 只允许获取缺失的官方锁定归档；有缓存时仍逐个校验 SHA。省略该参数则完全离线，缓存缺失时提示退出。`--verify` 在临时目录执行上游冒烟检查、独立验收和参考解验收；整个准备过程没有 LLM 调用。

准备过程拒绝归档路径穿越、链接、大小超限、大小写冲突和 Windows 特殊文件名。再次准备同一目录会核对现有源码树，发现改动后退出，保留已有文件；可以用 `--output-root` 指定新的输出位置。生成 manifest 使用绝对路径，跟随指定输出位置，不依赖手工修改任务 JSON。

输出文件：

- `eval-results/real-world/tasks.json`：可以直接交给评测运行器的 manifest。
- `eval-results/real-world/provenance.json`：来源和源码树指纹。
- `eval-results/real-world/preparation-report.json`：基线、参考解和上游冒烟的原始输出及退出码。
- `eval-results/real-world/repos/<task-id>/`：三个互相独立、保留许可证的干净源码快照。

临时目录提供文件隔离，并不是操作系统沙箱；验证会执行这些固定上游仓库的受信任代码。准备进程不把模型凭据传给测试子进程。

## 已实际验证的结果

2026-09-15，在 Windows / CPython 3.12.7 上运行上述命令，报告 `all_valid: true`、`no_model_calls: true`。

| 任务 | 原始源码独立验收 | 参考解独立验收 |
|---|---|---|
| chunked fillvalue | 执行 6 项，缺少 fillvalue 参数导致预期失败 | 6 / 6 通过 |
| xfrange negative step | 执行 5 项，降序和错误方向断言失败 | 5 / 5 通过 |
| chunked postprocess refactor | 5 项行为通过，1 项结构因缺少 helper 失败 | 6 / 6 通过 |

同时，more-itertools 原有 `tests.test_more.ChunkedTests` 的 6 项测试通过。Boltons `iterutils.py` 的原始 doctest 通过；执行时显式使用 `NORMALIZE_WHITESPACE`，因为上游示例的一行期望值带有尾随空格。该选项不修改源码或数值断言。没有运行两仓库的完整上游测试套件。

准备程序回归：

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_realworld_eval -v
```

当前 9 项通过，覆盖归档校验、路径/链接/大小防护、离线模式、重复准备、保留用户改动、验收隔离及凭据不外传。这些单元测试使用的小型合成归档仅用于验证准备程序，**不计入真实任务或 Agent 成功率**。

## 实际 Agent 评测

2026-09-17 已完成首轮真实模型运行，当前 Qwen3-8B 配置下结果为 **0 / 3**。这是 Agent 结果，与上面的参考解 17 项通过相互独立。配置、源码指纹、失败轨迹和后续修复见 [收尾验证记录](RESULTS.md)。

准备验证完成后，配置模型并显式执行：

```powershell
.\.venv\Scripts\python.exe scripts/evaluate_agent.py eval-results/real-world/tasks.json --execute --engine multiagent --output eval-results/real-world/results-multiagent.json
.\.venv\Scripts\python.exe scripts/evaluate_agent.py eval-results/real-world/tasks.json --execute --engine autonomous --output eval-results/real-world/results-autonomous.json
```

执行会消耗真实模型额度。比较时固定模型、预算和任务，保留全部成功与失败记录；不要把准备报告中的参考解通过率写成 Agent 成功率，也不要把这组小样本的结果外推成广泛真实仓库成功率。
