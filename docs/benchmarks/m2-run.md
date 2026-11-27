# M2 验收记录：进程被强杀后，真的能接着跑，且没有重做副作用

- **唯一证据文件**：[`raw/2e4dbf7-20261127T054554Z.json`](raw/2e4dbf7-20261127T054554Z.json)
- 生成命令：`python scripts/m2_evidence.py`
- 代码版本：`2e4dbf7`，commit 时间 `2026-11-27T13:44:51+08:00`
- 生成时间：`2026-11-27T05:45:54Z`（本地 13:45:54）
- **重生成前必须先 `docker compose down -v && docker compose up -d db` 并等 healthy**，
  否则 migrate 那一步不是"空库首次应用"，证据的语义就变了。

本文件里的每个数字都能在上面那份 JSON 里找到对应的命令、返回码与原始输出。
手写数字一律不采信。

## 环境（JSON 的 `env` 与 `steps[0]`）

| 项 | 值 |
|---|---|
| OS | Windows 10 `10.0.19045`（家庭中文版 22H2） |
| Python | 3.12.14 |
| PostgreSQL | 16.4-alpine（docker compose，容器 `harness-db`，宿主端口 5433） |
| Docker | 29.9.3（WSL2 后端） |
| provider | `mock`（零成本、可复现；本记录不含任何真实模型调用） |

## 现场做了什么

1. 空库 → `python -m harness.db migrate`：`applied: 0001_init.sql`、`0002_tasks_spec.sql`。
2. 起子进程跑 `evals/tasks/task-002-resume.yaml`（剧本最后一步是 `sleep(3000ms)`）。
3. 轮询数据库，直到 `sleep` 的 `tool_call` 落库——**0.558 秒**等到。此刻 effects 里
   已经有这一行的 intent，但 `applied_at` 还是 NULL，工具正在 sleep。
4. `taskkill /F /PID`：进程在 **0.106 秒**内退出，返回码 1（被强杀，不是自己退的）。
5. 查库：任务状态仍是 `running`；`effects` 三行，前两行（echo、add）已 applied，
   第三行 `applied_at` 与 `result` 都是 NULL。
6. `harness resume <task_id> --assume-applied`：重放 26 条事件后续跑，**1.333 秒**跑完。
7. `harness inspect` 与 `--json` 留档。

## 数字（全部来自 JSON）

| 命令 | 返回码 | 耗时 |
|---|---|---|
| `python -m harness.db migrate` | 0 | 0.886 s |
| `python -m pytest -q` | 0 | 35.179 s（`178 passed in 33.91s`） |
| 子进程 `harness run ... --mock-plan resume` | 1（被 taskkill） | 等到 sleep 0.558 s，杀到退出 0.106 s |
| `harness resume <id> --assume-applied` | 0 | 1.333 s |
| `harness inspect <id>` | 0 | 1.081 s |
| `harness inspect <id> --json` | 0 | 1.083 s |
| 整个恢复实验（含轮询与两次 inspect） | — | 5.541 s |

恢复后的关键指标（JSON 的 `summary`）：

| 指标 | 值 | 要求 |
|---|---|---|
| 终态 | `succeeded` | 必须成功恢复 |
| 事件总数 | 35，seq 连续 1..35 | 不许有洞 |
| `tool_call` 次数 | 3 | **必须还是 3**：一次都不能重做 |
| `effects` 行数 | 3，未完成 0 | 每个副作用一行，且全部收敛 |
| 缓存命中率 | 100.00% | replay 模式下必须 100% |
| `resume_ms`（进程启动 → 首条新事件） | 293 ms | < 30 000 ms |
| sleep 那一行的处置 | `assumed_applied: true` | 显式认账，不静默重跑 |

## 恢复边界在事件流里长什么样

`inspect` 原文（第 21–35 条；第 1–20 条是杀进程前已经落库的历史）：

```text
 21  phase_enter       -> plan
 22  llm_request       deepseek-chat messages=6
 23  llm_response      tool_call tokens=130/10 tool=sleep args={"ms": 3000}
 24  phase_enter       -> approve
 25  phase_enter       -> act
 26  tool_call         sleep({"ms": 3000})
 27  tool_result       sleep -> {"reason": "进程在工具执行中被杀，--assume-applied 视为已生效", "assumed_applied": true}  [assumed_applied]
 28  phase_enter       -> observe
 29  phase_enter       -> verify
 30  note              decision=retry reason=resumed_assumed_applied
 31  phase_enter       -> plan
 32  llm_request       deepseek-chat messages=8
 33  llm_response      final tokens=171/10 text=mock: 崩溃后恢复并跑完剩余步骤，副作用未重复执行。
 34  phase_enter       -> verify
 35  note              decision=done reason=None
```

第 26 条是杀进程前最后一条事件；第 27 条起是恢复后写的。中间没有"tool_call 再来一次"，
也没有任何一条事件被覆盖——这正是"恢复"与"重跑"的区别。

`resume` 的输出原文：

```text
task_id: 77931491-a4c6-4a6f-8e34-30534e9dd55b
status:  succeeded
events:  35  steps: 4  tools: 3  tokens: 519
恢复:    重放 26 条事件，首条新事件耗时 293 ms，缓存命中率 100.00%
answer:  mock: 崩溃后恢复并跑完剩余步骤，副作用未重复执行。
```

## 四条验收对应的证据

| 验收项 | 证据位置 |
|---|---|
| 进程在工具执行中途被 `taskkill /F`，`resume` 后能跑完 | `steps[2]`（rc=1、`kill_to_exit_s`、`status_after_kill`）→ `steps[3]`（rc=0、`status: succeeded`） |
| `resume_ms < 30 000` | `summary.resume_ms_reported = 293.0`，且 `steps[3].duration_s = 1.333` |
| 副作用不重复执行 | `summary.tool_calls = 3`（杀之前也是 3 次调用，没有第 4 次）、`effects = 3` |
| replay 模式下 artifact 命中率 100% | `summary.cache_hit_rate_reported = 1.0`，断言写在 `tests/test_replay.py` 与 `tests/test_resume.py` |
| `resume --dry-run` 只读 | `tests/test_resume.py::test_dry_run只读不写`：断言 dry-run 后事件条数不变、状态仍是 `running` |

`pytest` 那一项不是"跑了一下"，它包含 6 条真杀进程的用例：杀在 sleep 中间断言
effects 停在 intent、默认 resume 判失败且不补写结果、`--assume-applied` 跑完、
恢复后事件仍可重放、dry-run 不写、终态任务拒绝恢复。

## 这份记录不算数的部分

- **只有 mock。** 真实模型的延迟、限流、参数漂移都没测；恢复时"缓存不命中"这条
  分支，真实 provider 上会常见得多。
- **只有一个杀点。** 杀在 sleep 中间（最难的窗口），但没有覆盖"杀在写事件途中"、
  "杀在 provider 返回之前"、"DB 连接中途断开"这些情形。
- **单机单库。** 没有网络分区，没有主备切换；`resume_ms` 也没包含连接池重建的真实抖动。
- **`--assume-applied` 是显式认账。** 默认行为（不重跑、判 failed）才是安全默认值；
  这里为了让任务跑完用了这个开关，等于承认"我们不知道 sleep 到底做没做完"。
  换成真实副作用（写文件、扣款），正确做法是人工核对后再关掉该开关重试。
- **`resume_ms` 的起点是模块导入时刻**，不是 shell 拉起进程的时刻。它衡量的是
  "恢复逻辑本身有多快"，比验收线严格；但不要拿它当端到端冷启动时延。
- **上一版证据已删除。** `raw/486f939-*.json` 记录的是同一实验，但它暴露了一个真 bug：
  resume 时用的是默认 mock 剧本，而子进程用的是 resume 剧本（见提交 `2e4dbf7`）。
  那份终稿文本对不上，留着会误导，所以移除；数字本身（事件数、副作用行数）当时是对的。
