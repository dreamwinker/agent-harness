# agent-harness

把「模型决策 → 工具执行 → 人工审批 → 结果核验」做成一条**可中断、可恢复、可审计**的长任务流水线。

> 当前状态：**M1 进行中**（循环与事件）。数字只出现在 `docs/benchmarks/`，且每个数字都带运行命令、git sha、原始 JSON 与日期。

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
        │ (MCP + 内置)  │   │ (风险分级)     │   │ (Docker)     │
        └──────────────┘   └───────────────┘   └──────────────┘
```

一步 = `PLAN → APPROVE → ACT → OBSERVE → VERIFY`：

- **PLAN** 模型产出 `tool_call` 或 `final_answer`
- **APPROVE** 风险分级；`low` 直通，`medium/high` 落库并阻塞为 `waiting_approval`
- **ACT** 沙箱内真实执行；先写 `effects.intent`，成功再补 `applied_at`
- **OBSERVE** 结果落事件 + 打 `untrusted` 标签，大文本只留 `artifact_hash`
- **VERIFY** 判定 达成 / 重试 / 放弃（重试有预算）

## 快速开始

```powershell
# 需要 Python 3.12 与 Docker（Postgres 16 跑在 5433）
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

copy .env.example .env
docker compose up -d db
python -m harness.db migrate

pytest -q
harness run evals/tasks/task-001.yaml --provider mock
harness inspect <task_id>
```

无 Docker 时 M1 可先看纯函数测试：`pytest -q -m "not db"`。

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
| M1 | `harness run` 跑完多步任务，事件流五段齐全 | `docs/benchmarks/m1-*.md` |
| M2 | 第 3 次工具调用时 `kill -9`，重启 <30s 续跑且不重复副作用 | `docs/benchmarks/m2-*.md` |
| M3 | 子 Agent 只回三段式摘要；高风险工具被审批队列卡住；容器断网 | `docs/benchmarks/m3-*.md` |
| M4 | 120 条任务集跑 3 次出成功率±标准差；Prefix Cache 开/关对比 | `docs/benchmarks/m4-*.md` |

## 已知限制（刻意没做）

- 不做多租户 SaaS、Web 编排画布、K8s 调度、任意语言 SDK、生产级 RBAC、模型微调。这些是 6 个月工程。
- 单机单写者语义：`events` 的 seq 靠 `pg_advisory_xact_lock` 串行化，够用但不追求水平扩展。
- 本机开发用原生 PostgreSQL 17（端口 5433）替代容器验证；`docker-compose.yml` 是规范路径，M1 末尾会用容器复跑一遍。
- 沙箱在 M1/M2 用 `LocalSandbox`（subprocess + 超时 + 目录限制），M3 换 `DockerSandbox`，接口不变。

## 目录

```
src/harness/
  fsm.py       纯函数状态机（零 IO，100% 分支覆盖）
  store.py     events/snapshots 读写 + seq 分配
  artifacts.py 内容寻址缓存（canonical json → sha256）
  runtime.py   五段循环调度
  cli.py       init/run/inspect/...
  llm/mock.py  确定性 mock provider（测试与 CI 唯一允许的来源）
docs/          立项、需求、架构、benchmarks
evals/tasks/   任务集 YAML
tests/         pytest
```

## License

MIT
