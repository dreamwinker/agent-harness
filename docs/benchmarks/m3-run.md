# M3 验收记录：没有人的批准就不执行，能跑代码的破坏半径收在容器里

- **唯一证据文件**：[`raw/1b74242-20261127T101333Z.json`](raw/1b74242-20261127T101333Z.json)
- 生成命令：`python scripts/m3_evidence.py`
- 代码版本：`1b74242`，commit 时间 `2026-11-27T18:12:16+08:00`
- 生成时间：`2026-11-27T10:13:33Z`（本地 18:13:33）
- **重生成前必须先 `docker compose down -v && docker compose up -d db` 并等 healthy**，
  否则 migrate 那一步不是"空库首次应用"。脚本每次开跑前会先删掉演示文件
  `runs/workspace/approval-demo.txt`，这样"文件存在"只可能来自本次批准后的执行。

本文件里的每个数字都能在上面那份 JSON 里找到对应的命令、返回码与原始输出。
手写数字一律不采信。

## 环境（JSON 的 `env`）

| 项 | 值 |
|---|---|
| OS | Windows 10 `10.0.19045`（家庭中文版 22H2） |
| Python | 3.12.14 |
| PostgreSQL | 16.4-alpine（docker compose，容器 `harness-db`，宿主端口 5433） |
| Docker | 29.9.3（WSL2 后端） |
| provider | `mock`（零成本、可复现；本记录不含任何真实模型调用） |

## 脚本按顺序做了什么

1. 删掉上次留下的演示文件，然后 `python -m harness.db migrate`（空库）。
2. 全量 `pytest -q`（230 条，含审批、恢复、沙箱、子 agent 摘要）。
3. 单独再跑一遍 `tests/test_sandbox.py -q -rA`，把每条隔离用例的名字与结果记下来。
4. 子 agent 摘要闸门：喂一份没有 evidence 的摘要，必须被拒；喂一份合法但装不下的
   摘要，压缩后必须 ≤800 token 且证据条数不变（JSON 的 `steps[3].result`）。
5. `harness run evals/tasks/task-003-approval.yaml --provider mock --mock-plan approval`：
   第一步就是 `write_file`（risk medium），期望**停在 waiting_approval**，返回码 1。
6. `inspect` / `inspect --json` / `pending`：确认此刻事件里**没有 tool_call**，
   数据库里的审批行是 `pending`，演示文件不存在。
7. `harness approve <id> --yes --by m3-evidence`：人点一下批准，命令内部自动 resume。
8. 再 `inspect` / `inspect --json`：确认 `succeeded`、文件真的写了、且只写了一次。

## 数字（全部来自 JSON）

| 命令 | 返回码 | 耗时 |
|---|---|---|
| `python -m harness.db migrate` | 0 | 0.873 s |
| `python -m pytest -q` | 0 | 48.129 s（`230 passed in 46.84s`） |
| `python -m pytest tests/test_sandbox.py -q -rA` | 0 | 7.903 s（`16 passed in 6.69s`） |
| 子 agent 摘要闸门演示 | 0 | 0.497 s |
| `harness run … --mock-plan approval` | **1**（按设计停在审批） | 1.136 s |
| `harness inspect <id>`（批准前） | 0 | 1.050 s |
| `harness pending` | 0 | 1.070 s |
| `harness approve <id> --yes` | 0 | 1.847 s |
| `harness inspect <id>`（批准后） | 0 | 1.060 s |

审批闸门的关键指标：

| 指标 | 批准前 | 批准后 | 要求 |
|---|---|---|---|
| 任务状态 | `waiting_approval` | `succeeded` | 必须停住，批准后必须跑完 |
| 事件数 | 5 | 37，seq 连续 1..37 | 不许有洞 |
| `tool_call` 次数 | **0** | 3 | 批准前一次都不能有 |
| 审批行 | 1 行 `pending`（write_file / medium） | 1 行 `approved`，`decided_by=m3-evidence` | 决定要落到库里 |
| 演示文件 | 不存在 | 存在，17 字节，内容 `approved by human` | 批准前不能出现 |
| `tool_call` 是否都晚于审批决定 | — | 是（`8,18,28` > `6`） | 顺序不能倒 |
| 恢复方式 | — | 重放 5 条事件，首条新事件 358 ms，命中率 100.00% | 恢复走同一条 replay 路径 |

## 闸门在事件流里长什么样

批准前 `inspect` 的原文（全部 5 条，注意第 5 条之后就没了）：

```text
task   0a7e0f55-d895-4589-90c5-022be373fc68
status waiting_approval   budget 20000
goal   在人工批准后写一个演示文件，再用两步低风险工具收尾并给出结论
latest snapshot @ seq 3 (plan_exit)

  1  phase_enter       -> plan
  2  llm_request       deepseek-chat messages=2
  3  llm_response      tool_call tokens=86/23 tool=write_file args={"path": "approval-demo.txt", "content": "approved by human"}
  4  phase_enter       -> approve
  5  approval_request  write_file risk=medium approval=932c5794-5d20-4aae-9d2f-1103426f706a expires=2026-11-28T10:13:25.801738+00:00
```

批准之后同一任务的前 11 条：第 6 条是决定，第 7 条才进 ACT，第 8 条才是 `tool_call`。

```text
  6  approval_decision approved=True by=m3-evidence
  7  phase_enter       -> act
  8  tool_call         write_file({"path": "approval-demo.txt", "content": "approved by human"})
  9  tool_result       write_file -> {"path": "approval-demo.txt", "bytes": 17}
 10  phase_enter       -> observe
 11  phase_enter       -> verify
```

`approve` 自己的输出（同一份 JSON 的 `steps[8].stdout`）：

```text
decision: 已批准  tool: write_file（risk medium）
by:       m3-evidence
status:  succeeded
events:  37  steps: 4  tools: 3  tokens: 635
恢复:    重放 5 条事件，首条新事件耗时 358 ms，缓存命中率 100.00%
answer:  mock: 审批通过后跑完剩余步骤，写文件只执行了一次。
```

## 沙箱四条隔离用例（`steps[2].cases`）

| 用例 | 里面执行什么 | 断言什么 | 结果 |
|---|---|---|---|
| `test_断网_容器无法外连` | `socket.create_connection(('1.1.1.1', 53), 2)` | 非零退出，且 stderr 提到 Network/Connection | passed |
| `test_只读挂载_workspace不可写` | 写 `/workspace/should_not_exist.txt` | 非零退出，且 stderr 提到 Read-only/Permission denied | passed |
| `test_内存上限_大分配被OOM杀掉` | `bytearray(600 * 1024 * 1024)` | 非零退出，且输出提到 MemoryError/Killed | passed |
| `test_越界写_etc_passwd被拒` | 以追加方式打开 `/etc/passwd` | 非零退出，且 stderr 提到 Permission denied/Read-only | passed |

断言原文在 [`tests/test_sandbox.py`](../../tests/test_sandbox.py)：[断网](../../tests/test_sandbox.py#L118)、
[只读挂载](../../tests/test_sandbox.py#L128)、[内存上限](../../tests/test_sandbox.py#L136)、
[越界写](../../tests/test_sandbox.py#L145)。同一份 JSON 里
`summary.sandbox_passed = 16`、`sandbox_failed = 0`——隔离用例之外，正常执行、
超时、输出截断、`select_sandbox` 的降级选择也都在这 16 条里。

## 子 agent 摘要闸门（`steps[3].result`）

| 输入 | 期望 | 实测 |
|---|---|---|
| `{"conclusion": "我改好了", "evidence": [], "pending": []}` | 拒绝 | `InvalidSummary`，消息 `evidence：至少要 1 条（当前 0 条）` |
| 10 条 evidence + 990 字结论（装不下 800 token） | 压缩到预算内，证据不丢 | `packed_tokens = 749`，`packed_evidence_count = 10` |
| 同上，看压缩动了谁 | 先动 quote，不动 evidence | quote 从 180 字降到 0 字，conclusion 903 字原样保留 |

这一条只证明"闸门按设计工作"，不证明"真模型会配合"——真模型被拒后能不能在 3 次内
改好，要等接上真实 provider 才能测（列在下面的"不算数"里）。

## 对照 AGENTS.md §9 的 M3 验收

| 验收条 | 证据 |
|---|---|
| 中高风险工具触发 waiting_approval | `run` 返回 1、状态 `waiting_approval`、第 5 条事件是 `approval_request` |
| 批准后正确续跑 | `approve --yes` → `succeeded`、37 事件、重放 5 条、命中率 100% |
| 拒绝后正确收尾 | 由 `tests/test_resume.py` + `tests/test_approvals.py` 覆盖（本脚本只跑放行路径，没跑拒绝路径） |
| 沙箱断网 / 只读 / 内存 / 越界写 4 条用例 | 上表四条全 passed，`16 passed in 6.69s` |
| 子 agent 摘要缺 evidence 被拒并重试 | 拒绝已验证；"重试"只在单测里用脚本化 provider 验过，本脚本没演 |
| 主上下文增量 ≤800 token | `packed_tokens = 749`（估算口径：`len(json)//4`） |

## 这份记录不算数的部分

- **全程 `mock`**：没有调用过真实模型，所以没有真实 token 账单、没有真模型面对
  "摘要被拒"时的表现。
- **审批只演了放行**：`--no` 拒绝路径在测试里有，但不在这次现场记录里。
- **沙箱不等于完美监狱**：容器共享宿主内核，镜像里没有自定义 seccomp profile；
  `--cap-drop ALL`、`no-new-privileges`、只读挂载、`--network none` 挡住的是
  "误用与常见逃逸"，不挡内核 0day。
- **只在 Windows + Docker Desktop(WSL2) 上跑过**：Linux 上 `--user 65534` 与
  挂载权限的行为可能不同，没验证。
- **`resume_ms` 起点是进程内模块导入**，不是操作系统进程创建时刻；358 ms 这个
  数字含了 Python 启动的大部分开销，但不能与外部观测到的墙钟时间逐毫秒对应。
- **单机、单库、串行**：没有并发审批、没有多 worker 抢同一个任务。
- 摘要 token 数是 `len(json)//4` 的估算，中文实际 token 通常更高，所以"749"是
  偏乐观的下界。
