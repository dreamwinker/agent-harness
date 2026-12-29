# Agent Harness v2

[![CI](https://github.com/dreamwinker/agent-harness/actions/workflows/ci.yml/badge.svg?branch=codex%2Fharness-v2)](https://github.com/dreamwinker/agent-harness/actions/workflows/ci.yml) · Python 3.12 · PostgreSQL 16 · [MIT](LICENSE)

**一个支持人工审批、进程恢复和写入核对的 Python Agent 运行时。** 适合需要读写文件、调用业务工具、在关键动作前等待人确认的多步任务。

举个例子，工具已经创建工单，Agent 却在保存结果之前崩溃。此时直接重试可能多建一张工单。Agent Harness 在执行前记录意图，恢复时检查台账。若写入结果未知，任务进入 `waiting_reconciliation`。核对外部回执后，可以补记结果、授权一次重试、继续等待或终止。

## 运行演示

下面是一次实际终端录制，GIF 约 3 倍速。脚本模型控制工具选择，PostgreSQL、HTTP 服务、SQLite 账本和被终止的子进程均真实运行。

![v2 终端演示，文件更新后重新读取，三个中断位置均恢复成功，独立账本各记录一次写入](docs/assets/v2-recovery.gif)

[原速 MP4](docs/assets/v2-recovery.mp4) · [演示入口](scripts/demo_v2.py) · [逐次实验数据](docs/benchmarks/raw/v2/matrix.json)

在仓库根目录使用 Python 3.12 和已启动的 Docker 引擎。以下命令适用于 Windows PowerShell，无需模型密钥。

```powershell
py -3.12 -m venv .venv
$py = '.\.venv\Scripts\python.exe'
& $py -m pip install -e ".[dev]"
& $py -m scripts.demo_v2
```

演示先把文件从 A 改成 B，删除文件后从事件恢复两次读取结果。随后在三个不同位置强制结束写入进程，查询独立账本，再让两个进程同时尝试恢复同一任务。

| 中断位置 | 可用证据 | 程序如何继续 |
|---|---|---|
| 写入意图刚提交 | 受控同步点证明请求尚未发出，旧进程已退出 | 记录核对决定，按原业务键重试一次 |
| 业务服务已提交，本地未保存 | 外部有匹配的回执 | 补记已有结果，不再次发送 |
| 本地台账已保存，结果事件未写入 | 本地存在已确认结果 | 补齐事件，继续原任务 |

演示会创建并停止独立的临时 PostgreSQL 容器。输出保留在 `runs/demo-<id>/`，包括 `reads.json`、`report.json`、`events.log` 和 `ledger.db`。加 `--no-deduplication` 可关闭模拟服务的去重，使用 `--repeat 10` 可在每个中断位置重复 10 次。

## 实测结果

| 实验 | 结果 | 证据 |
|---|---|---|
| 同一参数重复查询，中间更新文件 | 旧版 10 次均读到 A、A，v2 的 10 次均读到 A、B。删除文件后仍能重放 | [v1](docs/benchmarks/raw/v2/read-v1.json) · [v2](docs/benchmarks/raw/v2/read-v2.json) |
| 三处中断，每处 10 次 | 20 次先核对，10 次直接继续。30 次均只有一个恢复进程推进，外部请求与实际写入各一次 | [30 条记录](docs/benchmarks/raw/v2/matrix.json) |
| 关闭外部服务去重 | 三处各补测一次，3 次均只写入一次 | [3 条记录](docs/benchmarks/raw/v2/matrix-no-dedup.json) |
| DeepSeek 读取冻结的项目源码 | v2 的 24 题均完成并调用 `read_file`，22 题通过关键词检查。旧版为 21 题 | [原版](docs/benchmarks/raw/v2/live-v1.json) · [v2](docs/benchmarks/raw/v2/live-v2.json) |

**复算已提交记录**只需运行 `python scripts/verify_v2.py`。它不会请求模型或启动数据库。故障实验中的核对决定由脚本根据预设同步点和账本模拟。真实模型每版只跑一轮，分数差异不足以推断模型能力提升。受控实验也不能保证任意外部系统恰好执行一次。

[完整评测口径与限制](docs/benchmarks/v2-acceptance.md) · [故障实验复现步骤](docs/benchmarks/recovery-matrix.md)

## 执行架构

```mermaid
flowchart TD
    CLI["CLI / Python 调用方"] --> R["Runtime 驱动任务"]
    R --> P["Provider 提出工具调用或最终回答"]
    P --> A{"白名单、参数与风险检查"}
    A -->|需审批| H["持久化审批请求并暂停"]
    H -->|批准后恢复| T["登记意图并执行工具"]
    A -->|允许直接执行| T
    T -->|有结果| V["保存结果、观察与核验"]
    V -->|继续| P
    P -->|最终回答| F["核验并结束"]
    T -->|写入结果未知| Q["等待外部回执核对"]
    Q -->|已有回执| V
    Q -->|确认未执行且授权| T
    R --> E["状态机校验与事件提交"]
    E --> DB[("PostgreSQL")]
    DB --> L["Replay 重建状态与对话"]
    L --> R
```

| 实现 | 关键约束 |
|---|---|
| [运行时](src/harness/runtime.py) · [状态机](src/harness/fsm.py) | PLAN、APPROVE、ACT、OBSERVE、VERIFY 描述当前步骤。等待审批或核对时保存状态并释放执行权。进入终态后拒绝再次推进。 |
| [调用身份](src/harness/execution/identity.py) · [工具契约](src/harness/tools/registry.py) | `call_id` 标识一次逻辑调用，`fingerprint` 校验参数和契约，`operation_id` 标识业务写入。同参数的新查询可以看到新数据。 |
| [存储](src/harness/store.py) · [数据库迁移](src/harness/migrations) | PostgreSQL 会话锁对同一任务互斥。追加事件时检查 `expected_seq`，将事件、状态和相关审批请求或核对更新放进同一事务。 |
| [重放](src/harness/replay.py) · [核对](src/harness/reconciliation.py) | 重放检查序号、内容引用、调用身份与快照，期间不调用外部工具。恢复根据已保存结果选择下一步。v2 禁止 `--assume-applied`。 |
| [模型协议](src/harness/llm/provider.py) · [评测](src/harness/eval.py) | 提供脚本模型和 DeepSeek 流式适配，分别记录运行状态、实际调用工具、内容规则、耗时与 token。 |

## 运行一个可审批的任务

如需跨命令保留任务，使用项目的 Compose 数据库。它与上面的临时演示库相互独立。以下示例在新的工作目录中写入一个演示文件。

```powershell
docker compose up -d db
docker compose ps
# 等待 db 显示 healthy
$py = '.\.venv\Scripts\python.exe'
$cli = '.\.venv\Scripts\harness.exe'
$env:PYTHONUTF8 = '1'
$env:DATABASE_URL = 'postgresql://harness:harness@127.0.0.1:5433/harness'
$env:HARNESS_WORKSPACE = Join-Path $PWD ("runs\approval-" + [guid]::NewGuid().ToString('N'))
& $py -m harness.db migrate
& $cli run evals/tasks/task-003-approval.yaml --provider mock --mock-plan approval
& $cli pending
$taskId = Read-Host '输入刚才输出的 task_id'
& $cli inspect $taskId
```

此时任务停在 `waiting_approval`，`run` 返回 1。检查目标和参数后再批准。以下用 `--no-resume` 把审批和实际执行分开，以便检查两者之间的状态。

```powershell
& $cli approve $taskId --yes --no-resume
& $cli resume $taskId --dry-run
& $cli resume $taskId
Get-Content (Join-Path $env:HARNESS_WORKSPACE 'approval-demo.txt')
```

若其他任务停在 `waiting_reconciliation`，使用 `harness reconcile TASK_ID` 预览操作键与序号，按[核对规程](docs/benchmarks/v2-acceptance.md#人工核对操作)处理。仅凭超时或查不到一条本地记录，无法判断外部请求是否已经生效。

## 集成与限制

- 通过 `Runtime(..., registry=...)` 注入任务工具。工具声明风险等级、读写属性、参数模式和资源范围。改变实现语义时更新 `implementation_version`。跨任务去重需要业务方提供稳定操作键和外部约束。
- 演示仅使用本地服务。接入真实模型前检查发送的内容，仅通过环境变量或未提交的 `.env` 配置 `DEEPSEEK_API_KEY`。不要把密钥、私有数据或未脱敏日志提交到仓库。
- `read_file` 和 `write_file` 受工作目录和大小限制。运行代码前检查沙箱后端，本地回退环境的隔离能力弱于 Docker。当前运行时按单次模型决策处理一个工具调用。
- 数据库测试会清空专用测试表。只对可丢弃的库设置 `HARNESS_TEST_DATABASE_URL`。离线测试使用 `python -m pytest -q -m "not db"`，完整验证见 [CI 配置](.github/workflows/ci.yml)。

<details>
<summary>历史版本与实验资料</summary>

- v1 真实模型录像：[人工审批](docs/assets/agent-harness-real-approval.mp4) · [进程中断](docs/assets/agent-harness-real-recovery.mp4)。旧版停止策略和 v2 的核对流程不同。
- [历史实验记录](docs/benchmarks/README.md) · [软件研发题集](docs/09-软件研发评测集.md) · [真实模型评测](docs/benchmarks/real-evaluation-20261213.md)
- [早期架构设计](docs/02-架构设计.md) · [隔离与威胁模型](docs/05-M3-隔离与威胁模型.md) · [运维和监控](docs/06-运维与监控.md)

</details>
