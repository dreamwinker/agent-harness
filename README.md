# Agent Harness

[![CI](https://github.com/dreamwinker/agent-harness/actions/workflows/ci.yml/badge.svg)](https://github.com/dreamwinker/agent-harness/actions/workflows/ci.yml)

Agent Harness 是一个基于 Python、PostgreSQL 和可插拔模型 Provider 的受控 Agent 运行时。它把模型决策、工具执行、人工审批和结果核验组织成可中断、可恢复、可审计的任务流程。

运行时使用自研状态机，而不是把任务状态交给现成 workflow 引擎：模型决定每一步的边界，工具执行可能产生外部副作用，审批也可能插在任意一次工具调用之前。事件日志、内容寻址缓存和副作用台账共同支持恢复与审计。

## v2 快速演示

在 Python 3.12 环境安装依赖并启动 Docker Desktop 后，从仓库根目录运行以下命令。无需模型密钥或已有数据库。

```powershell
python -m pip install -e ".[dev]"
python -m scripts.demo_v2
python scripts/verify_v2.py
```

第一条演示先验证同一文件更新后能读到新值，再在三个写入位置强杀进程，用独立的 SQLite 回执服务核对结果，让两个进程竞争恢复。脚本自动建立并停止临时 PostgreSQL 容器。传入 `--no-deduplication` 可关闭回执服务的去重。最后一条命令离线复核已提交的实验记录。

| 已验证场景 | 结果 |
|---|---|
| 同参数两次读，中间文件从 A 变为 B | 原版 10/10 返回 A、A，新版 10/10 返回 A、B |
| 三个中断位置各 10 次，使用脚本模型 | 20 次需要核对、10 次直接继续。30 次各有一次外部请求和一次生效 |
| 关闭模拟服务去重后补测 | 三个位置各一次，3/3 符合预期 |
| DeepSeek 读取冻结源码 | 新版 24/24 运行完成并读文件，22/24 通过关键词检查。原版 21/24 |

[阶段学习报告、核对命令和实测限制](docs/benchmarks/v2-acceptance.md) · [进程故障实验](docs/benchmarks/recovery-matrix.md)

## 历史演示（v1 录制）

v2 遇到未知写入时进入 `waiting_reconciliation`，可用 `harness reconcile TASK_ID` 查看核对要求。下方旧录像保留用于比较。

### 真实模型审批与写入

模型提出文件写入请求后，任务停在 `waiting_approval`。人工批准后，运行时继续执行写入，并检查结果。

![真实模型审批、批准与写入](docs/assets/agent-harness-real-approval.gif)

[观看 MP4](docs/assets/agent-harness-real-approval.mp4)

### 进程中断与不确定副作用处置

进程在工具调用后被强制终止。恢复时发现存在 intent、但没有 `applied_at` 记录，因此将结果标为 `uncertain` 并停止，不自动重跑副作用。

![真实模型中断与安全恢复](docs/assets/agent-harness-real-recovery.gif)

[观看 MP4](docs/assets/agent-harness-real-recovery.mp4)

录像由真实模型请求驱动，命令之间约有 4 秒停顿。项目也提供无需 API Key 的确定性演示：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\demo.ps1
```

脚本会检查 Docker Desktop、创建虚拟环境、安装依赖、启动 PostgreSQL、执行迁移并运行 `harness demo`。它使用 MockProvider 验证运行时生命周期，不代表模型能力。脚本不会删除数据库卷。

## 能力概览

- **五阶段状态机**：`PLAN → APPROVE → ACT → OBSERVE → VERIFY`。状态转换由纯函数状态机校验。
- **事件溯源与检查点**：PostgreSQL 保存事件、快照、任务、审批和副作用记录；事件日志用于重放和审计。
- **确定性重放**：模型响应和工具结果存为内容寻址 artifact；输入不一致时显式报告重放分歧。
- **副作用保护**：工具执行前记录 intent，执行成功后记录结果和 `applied_at`。恢复时遇到状态不确定的副作用默认停止，由人核验后决定下一步。
- **人工审批**：中高风险工具在执行前持久化审批请求；审批决定与任务事件关联。
- **受限工具**：`read_file` 和 `write_file` 仅允许访问配置的 workspace，相对路径经过校验，文件大小有上限；`write_file` 需要审批。研发沙箱优先使用 Docker。
- **评测与观测**：记录运行状态、内容评分、token、TTFT、耗时和事件轨迹；日志与评测产物可追溯。

## 环境要求

- Python 3.12
- Docker Desktop（运行 PostgreSQL 和完整集成测试）
- Windows PowerShell 或其他支持的 Python 环境
- 可选：DeepSeek API Key，用于真实模型运行

## 安装与快速开始

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

if (-not (Test-Path .env)) { Copy-Item .env.example .env }
docker compose up -d db
python -m harness.db migrate

# 运行确定性任务
harness run evals/tasks/task-001.yaml --provider mock

# 查看任务事件
harness inspect <task_id>

# 强制中断并从事件日志恢复的运行时演示
harness demo

# 自动化测试
pytest -q
```

默认 Provider 是 `mock`，不联网，也不需要 API Key。要运行真实模型，请在环境变量或未提交的 `.env` 中设置 `DEEPSEEK_API_KEY`，并将 `HARNESS_PROVIDER` 设为 `deepseek`。不要把真实凭据写入 README、任务 YAML 或提交记录。

## 评测

本仓库包含两类软件研发任务：

| 任务集 | 任务数 | 评测内容 | 最近记录 |
|---|---:|---|---|
| `evals/software_review/` | 24 | 给定代码与故障场景，分析根因、修复和测试 | 3 轮真实模型运行；运行成功率 100%，rubric 内容通过率 30.6% ± 6.4pp |
| `evals/repo_analysis/` | 24 | 读取真实项目源码，再分析实现和风险；评分核验 `read_file` 工具轨迹 | 1 轮真实模型运行；运行成功 24/24，内容通过 20/24，读取工具调用 24/24 |

源码分析评测的平均 TTFT 为 982 ms，任务耗时 P95 为 10.31 秒。内容评分使用确定性关键词 rubric，可能漏掉同义表达，也不能完全判断论证是否正确；请结合原始回答阅读，不要把运行成功率当作答案正确率。

运行代码分析任务集：

```powershell
$stamp = [DateTime]::UtcNow.ToString("yyyyMMddTHHmmssZ")
$sha = git rev-parse --short HEAD
harness eval --set evals/software_review --repeat 3 --provider deepseek --json "docs/benchmarks/raw/software-review-$stamp-$sha.json"
```

仓库源码题通过 `HARNESS_WORKSPACE` 读取文件。先将源码复制到隔离 workspace，再运行评测；这样读取工具不会访问仓库根目录中的 `.env`：

```powershell
$fixtureRoot = Join-Path $PWD "runs/workspace/repo-analysis"
$fixtureCode = Join-Path $fixtureRoot "harness"
New-Item -ItemType Directory -Force -Path $fixtureCode | Out-Null
$sourceCode = (Resolve-Path "src/harness").Path
Copy-Item -Path (Join-Path $sourceCode "*") -Destination $fixtureCode -Recurse -Force
$env:HARNESS_WORKSPACE = $fixtureRoot

$stamp = [DateTime]::UtcNow.ToString("yyyyMMddTHHmmssZ")
$sha = git rev-parse --short HEAD
harness eval --set evals/repo_analysis --repeat 1 --provider deepseek --json "docs/benchmarks/raw/repo-analysis-$stamp-$sha.json"
```

两类任务共 48 个不同任务。故障注入和 Prefix Cache 对照也有单独原始记录。完整方法、各项结果和能力边界见[评测记录](docs/benchmarks/real-evaluation-20261213.md)；任务与评分设计见[软件研发评测说明](docs/09-软件研发评测集.md)。

## v1 历史验证结果

2026-12-13 的工作树：

- 自动化测试：264 passed，1 skipped。
- Ruff 与 mypy：通过。
- 故障注入：HTTP 500、错误 JSON、工具超时各 20 次，运行时均按预期记录和处理。这验证的是运行时故障路径，不是模型能力。
- Prefix Cache 对照：缓存开启时缓存 token 占 64.6%，输入 token 少约 4.2%；该样本没有显示 TTFT 提升，也不支持成本下降 30% 的结论。

## 安全边界与限制

- 未决副作用默认不重跑。外部服务调用超时或进程中断，不能据此推断副作用没有发生；需通过外部系统查询、对账或审计记录核验。
- `read_file`、`write_file` 限定在 workspace 内，单文件最多 64 KiB。不要把敏感文件复制进 Agent workspace。
- 本地沙箱是 Docker 不可用时的回退实现，隔离能力弱于容器；运行任意代码前应确认实际选用的后端。
- 真实模型评测集仍较小，尚未覆盖 120 个不同任务，也没有验证模型修改项目文件后能否通过项目测试。
- 尚未测量 Subagent 上下文节省、成本下降或摘要返工率。相关目标需要独立、可复算的对照实验。
- DeepSeek Provider 当前支持流式 Chat Completions 和 function calling；并行工具调用及其他未测接口能力不在支持承诺内。

## 项目结构

```text
src/harness/              状态机、运行时、存储、工具、Provider、评测与 CLI
evals/tasks/               运行时端到端任务
evals/eval/                基础评测任务
evals/software_review/     代码分析任务
evals/repo_analysis/       仓库源码读取与分析任务
scripts/                   演示、评测与运行时验证脚本
docs/benchmarks/           验收报告与原始评测数据
tests/                     单元、集成与端到端测试
```

## 文档

- [架构设计](docs/02-架构设计.md)
- [安全与威胁模型](docs/05-M3-隔离与威胁模型.md)
- [运维与监控](docs/06-运维与监控.md)
- [演示验收说明](docs/08-演示验收讲解稿.md)
- [软件研发评测集](docs/09-软件研发评测集.md)
- [真实模型评测与演示记录](docs/benchmarks/real-evaluation-20261213.md)

## License

MIT
