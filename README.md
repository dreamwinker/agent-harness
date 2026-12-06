# agent-harness

[![ci](https://github.com/dreamwinker/agent-harness/actions/workflows/ci.yml/badge.svg)](https://github.com/dreamwinker/agent-harness/actions/workflows/ci.yml)

把「模型决策 → 工具执行 → 人工审批 → 结果核验」做成一条**可中断、可恢复、可审计**的长任务流水线。

> 当前状态：**M1–M4 已完成**（2026-11-27）。M1 验收见 [`docs/benchmarks/m1-run.md`](docs/benchmarks/m1-run.md)，
> M2（崩溃恢复）见 [`docs/benchmarks/m2-run.md`](docs/benchmarks/m2-run.md)，
> M3（审批闸门 + 容器沙箱 + 子 Agent 摘要）见 [`docs/benchmarks/m3-run.md`](docs/benchmarks/m3-run.md)，
> M4（真实模型评测 + 故障注入 + Prefix Cache + LangGraph 对照组）见
> [`docs/benchmarks/m4-run.md`](docs/benchmarks/m4-run.md) 与
> [`docs/benchmarks/m4-prefix-cache.md`](docs/benchmarks/m4-prefix-cache.md)，
> 原始输出在 `docs/benchmarks/raw/` 下。
> 数字只出现在 `docs/benchmarks/`，且每个数字都带运行命令、git sha、原始 JSON 与日期。
> 简历指标与证据边界见 [`docs/07-简历项目评估.md`](docs/07-简历项目评估.md)。

## 为什么不用现成 workflow 引擎

Agent 的"一步"边界由**模型**决定，不是代码里写死的 activity；而且要在"任意一次工具调用之后"插入人工审批。
Temporal / Restate 的重试与事务语义建立在"activity 是确定的、可重放的代码"之上，与"每次决策都可能不同"的 LLM 调用正面冲突。
所以自研状态机，把**事件日志**当唯一真相，用 **checkpoint + 内容寻址缓存**换取恢复。

配套取舍（面试时要能背）：

| 被否方案 | 否的理由 |
|---|---|
| Temporal | 重试/事务语义对不上；重依赖掩盖要展示的自研部分 |
| Celery | 只是队列，没有长任务状态与恢复语义 |
| LangGraph 作为运行时 | 黑盒，讲不清内部；仅留作 M4 对照组 |
| 多 provider 抽象层 | 三周项目，先跑通再抽象；`HARNESS_PROVIDER=mock\|deepseek` 两个实现足够 |

## 架构

```
        ┌──────────────┐   goal    ┌────────────────────────────────┐
 CLI ──▶│ Runner/FSM   │──────────▶│  Planner (LLM)                 │
        │  (runtime)   │◀──────────│  → 计划/工具调用/最终答案        │
        └──────┬───────┘           └────────────────────────────────┘
               │ 每步事件
        ┌──────▼───────┐   写事件    ┌──────────────┐
        │ Event Store  │────────────▶│ PostgreSQL   │
        │  + Snapshot  │             │ events/      │
        └──────┬───────┘             │ snapshots/   │
               │                     │ artifacts/   │
        ┌──────▼───────┐  cache hit  │ effects/     │
        │ Artifact Cache│◀───────────│ approvals    │
        └──────┬───────┘             └──────────────┘
               │ miss
        ┌──────▼───────┐   ┌───────────────┐   ┌──────────────┐
        │ Tool Executor │──▶│ Policy → HITL │──▶│ Sandbox      │
        │ (内置工具)     │   │ (风险分级)     │   │ (Docker)     │
        └──────────────┘   └───────────────┘   └──────────────┘
```

一步 = `PLAN → APPROVE → ACT → OBSERVE → VERIFY`：

- **PLAN** 模型产出 `tool_call` 或 `final_answer`
- **APPROVE** 风险分级；`low` 直通，`medium/high` 落库并阻塞为 `waiting_approval`
- **ACT** 沙箱内真实执行；先写 `effects.intent`，成功再补 `applied_at`
- **OBSERVE** 结果落事件 + 打 `untrusted` 标签，大文本只留 `artifact_hash`
- **VERIFY** 判定 达成 / 重试 / 放弃（重试有预算）

## 面试演示（Mock，无 API Key）

首次演示只需要准备好 **Python 3.12** 和已启动的 **Docker Desktop**。无需手动填写环境变量或单独建库：

1. 克隆仓库，并等待 Docker Desktop 显示引擎已就绪。
2. 在仓库根目录运行下面这一条命令：

   ```powershell
   powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\demo.ps1
   ```

3. 脚本自动创建虚拟环境、安装依赖、启动 PostgreSQL、执行迁移并运行 `harness demo`。Demo 使用确定性 mock，不需要 API Key；终端会逐步显示子进程启动、检查点落库、强制终止、待定副作用核验和恢复重放，再输出事件时间线与重复调用检查。脚本不会删除数据库卷。

仓库同时提供终端 GIF 和面试现场备用 MP4：

![Agent Harness 中断恢复 Demo](docs/assets/agent-harness-demo.gif)

[下载 MP4 备用视频](docs/assets/agent-harness-demo.mp4)

屏幕共享时建议把终端字号调到 16–18 pt，并保留至少 120 列宽度。

## 快速开始

```powershell
# 需要 Python 3.12 与 Docker（Postgres 16 跑在 5433）
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

Copy-Item .env.example .env      # 只是本地默认值；密钥从环境变量读
docker compose up -d db          # 等 docker compose ps 显示 healthy 再做下一步
python -m harness.db migrate     # 期望：applied: 0001_init.sql

pytest -q                        # 期望：全绿（DB 用例需要上面那个库，否则 skip）
harness run evals/tasks/task-001.yaml --provider mock
harness inspect <task_id>
harness demo                     # 真起进程、真 kill -9、真从事件日志续跑（约 6 秒）
```

只用 mock provider、零 API 成本：`pytest -q` 与上面几条命令都不联网。
没有 Docker 时 `pytest -q -m "not db"` 只跑纯函数部分（状态机、幂等键、脱敏、mock 剧本）。

`harness demo` 是给"不想读文档的人"准备的一分钟：它把 M2 的崩溃恢复当场演一遍，
报表里每个数字都来自这一次真实运行。想先看"现在坏没坏"就跑 `python scripts/ops_report.py`
（退出码 0/1/3，能进 cron），细节见 [`docs/06-运维与监控.md`](docs/06-运维与监控.md)。

## 两个设计问答（开工前先想清楚）

**1. snapshot 为什么设在 OBSERVE 出口，而不只是 PLAN 出口？**

OBSERVE 出口是唯一"外部世界的效果已落地、且已被记录"的时刻：`tool_result` 已写、`effects.applied_at` 已补。
在 PLAN 出口快照，状态里只有"打算调用工具 X"——此时崩溃，恢复时要么跳过 X（漏掉副作用），要么重跑 X（重复副作用），两条路都要额外的 uncertain 判定。
所以**正确性锚点只有 OBSERVE 出口**；PLAN 出口的那份快照是加速点（省一次纯 LLM 重算），可以丢掉而不影响正确性。

**2. artifact 缓存不命中时，为什么选择 fail 而不是重跑？**

replay 模式要验证的是"确定性"本身。同 `idem_key` 算出不同内容，说明有未固定的输入（温度、模型名、工具 schema hash 没进 key）。
静默重跑会把不确定性藏进"这次抽到了什么"，让恢复结果不可复现，直接破坏"事件是唯一真相"。
fail-fast 把它暴露成 `ReplayDivergence` → `failed(reason=divergence)`，逼着在 PLAN 阶段修确定性，而不是在恢复阶段用重试掩盖；
同时保住 `idem_key → artifact` 的函数性质，缓存才有意义。

## 里程碑与证据

| 里程碑 | 可演示现象 | 证据 |
|---|---|---|
| M1 ✅ | `harness run` 跑完多步任务，事件流五段齐全 | [`docs/benchmarks/m1-run.md`](docs/benchmarks/m1-run.md) |
| M2 ✅ | 第 3 次工具调用时 `kill -9`，重启 <30s 续跑且不重复副作用 | [`docs/benchmarks/m2-run.md`](docs/benchmarks/m2-run.md) |
| M3 ✅ | 中风险工具停在 `waiting_approval`，`approve --yes` 后同一任务续跑；容器断网/只读/内存/越界四条 | [`docs/benchmarks/m3-run.md`](docs/benchmarks/m3-run.md) |
| M4 ✅ | 真实 `deepseek-chat` 跑 8 条任务 × 3 轮：成功率 ± 标准差、token、TTFT、P95；三类故障各 20/20 被正确判失败；Prefix Cache 开/关；LangGraph 对照组 | [`docs/benchmarks/m4-run.md`](docs/benchmarks/m4-run.md)、[`docs/benchmarks/m4-prefix-cache.md`](docs/benchmarks/m4-prefix-cache.md) |
| 运维 | `harness demo` 现场杀一次并恢复；`scripts/ops_report.py` 体检带退出码 | [`docs/06-运维与监控.md`](docs/06-运维与监控.md) |

## 已知限制（刻意没做）

- 不做多租户 SaaS、Web 编排画布、K8s 调度、任意语言 SDK、生产级 RBAC、模型微调。这些是 6 个月工程。
- 单机单写者语义：`events` 的 seq 靠 `pg_advisory_xact_lock` 串行化，够用但不追求水平扩展。
- **M3 现场证据只演了审批的放行路径**：`approve --no` 的拒绝收尾在测试里
  （`tests/test_approvals.py`、`tests/test_cli.py`），不在 `m3-run.md` 的数字里；
  子 Agent 摘要的"被拒后重试"也只用脚本化 provider 验过，没接真实模型跑过。
  威胁模型与不做清单见 [`docs/05-M3-隔离与威胁模型.md`](docs/05-M3-隔离与威胁模型.md)。
- 沙箱退出码/超时在 Windows 上有平台特异性（`docker kill` 兜底、124 表示超时），
  这些行为只在 Windows 10 + Docker Desktop 29.9.3 上实测过。
- **评估任务只有 8 条，且都是确定性工具调用**：成功率 100% 说明"流水线在真实 API 上不崩"，
  不说明模型能力强；120 条那种规模没做，也不打算用合成任务凑数。见 `m4-run.md` 的"泼冷水"段。
- **Prefix Cache 只测到"省钱"没测到"提速"**：命中率能压到 0 也能回到 64%，但 TTFT 在 ±7 ms 噪声里
  看不出差别；大上下文（20k+ token）场景没有测，结论不能外推。
- `deepseek` provider 只支持 `chat/completions` 的流式文本 + function calling：
  没有 tool_choice 强制、没有并行工具调用的多轮合并、没有 JSON mode；这些没验证过的能力不写进 README。

## 目录

```
src/harness/
  fsm.py       纯函数状态机（零 IO，100% 分支覆盖）
  store.py     events/snapshots 读写 + seq 分配
  artifacts.py 内容寻址缓存（canonical json → sha256）
  runtime.py   五段循环调度（run / resume）
  replay.py    重放：seq 连续性、幂等键、快照比对
  sandbox.py   容器隔离（DockerSandbox / LocalSandbox）
  subagent.py  子 Agent 摘要闸门（≤800 token，必须带证据）
  eval.py      评测口径：成功率±标准差、token、TTFT、P95
  faults.py    故障注入（只换传输层，解析路径不变）
  demo.py      一条命令演一遍"被杀 → 从事件日志续跑"
  cli.py       init/run/resume/approve/inspect/pending/eval/demo
  llm/mock.py  确定性 mock provider（测试与 CI 唯一允许的来源）
  llm/deepseek.py  OpenAI 兼容流式客户端（真实模型）
docs/          立项、需求、架构、benchmarks
evals/tasks/   端到端任务 YAML（含审批、恢复）
evals/eval/    评测任务集（8 条确定性任务）
scripts/       验收证据脚本（m1/m2/m3/m4）、对照组、探针、ops_report.py 体检
docs/06-运维与监控.md  日志/指标/告警/排查手册
tests/         pytest
```

## License

MIT
