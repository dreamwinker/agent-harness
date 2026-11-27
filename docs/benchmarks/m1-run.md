# M1 验收记录（2026-11-27）

本文件的每个数字都来自同一次运行：

```
raw/d78f341-20261127T051535Z.json
```

生成命令（仓库根目录，数据库为空卷起库之后）：

```bash
docker compose down -v && docker compose up -d db     # 等 docker compose ps 显示 (healthy)
pip install -e ".[dev]"
python scripts/m1_evidence.py
```

## 环境

| 项 | 值 |
|---|---|
| 系统 | `Windows-10-10.0.19045-SP0`（Win10 22H2） |
| Python | 3.12.14 |
| 数据库 | PostgreSQL 16.4（`postgres:16.4-alpine`，Alpine 13.2.1 构建，musl） |
| 容器 | Docker Engine 29.9.3（Docker Desktop，WSL2 后端） |
| 连接 | `postgresql://harness:harness@127.0.0.1:5433/harness` |
| 提交 | `d78f341`，2026-11-27T13:14:28+08:00 |

## 每一步的命令与结果

| 步骤 | 命令 | 返回码 | 耗时 | 关键输出 |
|---|---|---|---|---|
| 迁移 | `python -m harness.db migrate` | 0 | 0.81s | `applied: 0001_init.sql` |
| 测试 | `python -m pytest -q` | 0 | 15.54s | `152 passed`（0 skipped） |
| 覆盖率 | `pytest --cov=harness --cov-branch` | 0 | 18.50s | 总计 **92.7%** |
| 跑任务 | `harness run evals/tasks/task-001.yaml --provider mock` | 0 | 2.35s | `status: succeeded`，`events: 35` |
| 时间线 | `harness inspect <task_id>` | 0 | 2.16s | 35 行人类可读时间线 |
| 机器可读 | `harness inspect <task_id> --json` | 0 | 1.65s | 供上面的汇总解析 |

迁移是在 **`docker compose down -v` 之后**跑的，也就是空卷、无 `schema_migrations` 表的初始状态，
不是"重新执行一次已经存在的迁移"。

## 四条验收

### 1. `docker compose up -d db && python -m harness.db migrate` 一次成功

空卷启动 → healthcheck 转 `(healthy)` 用了 8 秒（`docker inspect` 每 2 秒轮询，第 4 次命中）→
`migrate` 0.81 秒返回 `applied: 0001_init.sql`。六张表由 `migrations/0001_init.sql` 建立。

### 2. `harness run` 产出 ≥5 事件、五段齐全、终态 succeeded

| 指标 | 值 |
|---|---|
| 事件总数 | 35 |
| seq 连续 | `1..35`，无空洞（`seq_contiguous: true`） |
| 步骤数 | 4（3 次工具调用 + 1 次收尾判定） |
| 工具调用 | 3（`echo` / `add` / `echo`，全部 low risk） |
| 估算 token | 466（mock 的 `len(str(messages))//4`） |
| 终态 | `succeeded` |
| 快照 | 存在，最新一份 `plan_exit`@seq 33 |

事件分布（`kinds`）：

| kind | 条数 |
|---|---|
| `phase_enter` | 17 |
| `llm_request` | 4 |
| `llm_response` | 4 |
| `tool_call` | 3 |
| `tool_result` | 3 |
| `note` | 4 |

相位分布（`phases`）：`plan` 4、`approve` 3、`act` 3、`observe` 3、`verify` 4 —— 五段都覆盖，
且 `plan` 比其余多 1 次，因为最后一步判定 done 之后停在 `PLAN → VERIFY`。

### 3. `harness inspect <task_id>` 输出可读时间线

真实输出（未改写，只截取首尾）：

```
task   1bb84fee-c156-44a7-bb3c-86cffa11bbd4
status succeeded   budget 20000
goal   用三步低风险工具调用验证「决策 → 执行 → 观测 → 核验」闭环，并给出结论
latest snapshot @ seq 33 (plan_exit)

  1  phase_enter       -> plan
  2  llm_request       deepseek-chat messages=2
  3  llm_response      tool_call tokens=63/11 tool=echo args={"text": "step-1"}
  4  phase_enter       -> approve
  5  phase_enter       -> act
  6  tool_call         echo({"text": "step-1"})
  7  tool_result       echo -> {"echo": "step-1"}
  8  phase_enter       -> observe
  9  phase_enter       -> verify
 ...
 33  llm_response      final tokens=149/10 text=mock: 三步工具调用已完成，未执行任何真实副作用。
 34  phase_enter       -> verify
 35  note              decision=done reason=None
```

### 4. `pytest` 全绿

`152 passed in 15.54s`，**0 skipped**——这次数据库可用，原来被跳过的 21 条 DB 用例全部执行。
覆盖率总计 92.7%，按模块：

| 模块 | 覆盖率 |
|---|---|
| `fsm.py` | 100.0 |
| `artifacts.py` | 100.0 |
| `config.py` | 100.0 |
| `obs.py` | 100.0 |
| `llm/mock.py` | 100.0 |
| `llm/__init__.py` | 100.0 |
| `tools/builtin.py` | 100.0 |
| `runtime.py` | 97.2 |
| `store.py` | 95.8 |
| `llm/provider.py` | 95.7 |
| `tools/registry.py` | 94.9 |
| `cli.py` | 79.8 |
| `db.py` | 66.7 |

`db.py` 余下的分支是"迁移并发被别的进程抢先应用"和"建池失败"两条，需要人为制造并发
或断连才能覆盖；`cli.py` 余下的是 `--json` 各分支的错误处理。都不影响 M1 的四条验收。

### 5. ≥8 次写"为什么"的 commit

实际 **16 次**（`git rev-list --count HEAD` = 16），每次正文都写了取舍理由，例如：

- `da943aa feat(db): 事件 seq 交给 advisory lock，不靠 max()+1 裸写`
- `fa8960f fix: localhost 在 Windows 上会先走 ::1，连不上还卡住不报错`
- `d78f341 fix(store): 裸字符串 kind 在入口就报清楚，别拖到下面变成 AttributeError`

## 这次连上真库才发现的三个问题

1. **`append_event` 收到裸字符串 kind 时炸在 `kind.value`**，报错是
   `'str' object has no attribute 'value'`，完全看不出是调用方传错了类型。改成入口校验（`d78f341`）。
2. **那条"数据库拒绝非法 kind"的测试其实没测到约束**：它走的是 `append_event`，先被类型检查挡住，
   根本没到 PostgreSQL。改成裸 SQL 插入、断言 `psycopg.errors.CheckViolation`，现在才真的验证
   `events_kind_check` 兜底。
3. **`localhost` 在 Windows 上先解析到 `::1`**，连接被防火墙静默丢弃后挂在 IPv4 重试上，
   `migrate` 两分钟没有任何输出。已改 `127.0.0.1` + `connect_timeout=5`（`fa8960f`）。

## 这份记录不算数的部分（诚实边界）

- 全程 **`--provider mock`**：token 数是 `len(str(messages))//4` 的估算，不是真实 API 计费；
  没有任何真实模型参与，因此这里的"35 条事件"证明的是**运行时与持久化**，不是模型质量。
- 只有一个任务模板（`evals/tasks/task-001.yaml`），工具只有 `echo`/`add` 两个无副作用函数。
- 没有崩溃恢复、没有重放校验、没有并发多进程写入——这些是 M2 的内容，M1 只断言单进程顺序正确。
- 覆盖率是行/分支覆盖，不是"行为覆盖"：它证明代码被执行过，不证明断言足够强；
  真正承重的是 `test_fsm` 的全量边穷举与 `test_runtime` 的事件序列断言。
