# PostgreSQL 恢复故障矩阵实测

`scripts/recovery_matrix.py` 在独立 PostgreSQL 与 SQLite 业务回执服务上运行恢复试验。每次试验会新建任务和业务操作键；子进程在 Store 或外部回执服务已提交的明确边界挂起，由父进程强制终止。父进程查 SQLite 账本后执行可审计核对，再同时启动两个恢复者。脚本逐例保存错误和结果，不把失败/未完成折算成通过。

## 隔离环境

在 Windows PowerShell 5.1 中，从仓库根目录执行。确认 `DATABASE_URL` 指向专用、可丢弃的 PostgreSQL 测试库；脚本不会自动迁移、清库或删除任务记录。

```powershell
Set-Location D:\AIpd\agent-harness
$python = '.\.venv\Scripts\python.exe'
$env:DATABASE_URL = 'postgresql://USER:PASSWORD@127.0.0.1:PORT/DEDICATED_TEST_DB'
& $python -m harness.db migrate
$ledger = Join-Path $env:TEMP ('harness-receipts-' + [guid]::NewGuid().ToString('N') + '.sqlite3')
$service = Start-Process -FilePath $python -ArgumentList @('-m', 'scripts.receipt_service', '--ledger', $ledger, '--port', '8765') -PassThru -WindowStyle Hidden
$env:RECEIPT_URL = 'http://127.0.0.1:8765'
& $python scripts/recovery_matrix.py --repeat 10
```

使用 `--windows intent external_receipt effect_saved` 可选窗口；默认三种窗口各运行 10 次。真实 PostgreSQL 的连接由 `DATABASE_URL` 提供。不要把实际 DSN 写入报告或提交的 shell 历史。SQLite 账本路径应使用新路径，便于把本轮数据与其他运行分开。

报告 JSON 写入 `docs/benchmarks/raw/recovery-matrix-<UTC>.json`。每行包含窗口、任务/业务键、核对决定、双恢复者状态、PostgreSQL 事件和 effects 数、独立账本生效数、耗时及错误。仅 `completed == n` 且每个业务键在外部账本恰好生效一次才算脚本通过。

## 覆盖边界

目前脚本尝试三处进程崩溃窗口：写入意图提交后；外部 SQLite 回执提交后、运行时保存结果前；运行时 effect 保存后、工具结果事件前。`--repeat 10` 对每处独立运行 10 次。模型响应与审批请求由初始化流程真实写入 PostgreSQL；该阶段的独立崩溃窗口尚未计入本脚本矩阵。工具超时迟到返回、锁连接断开、人工拒绝和审批竞争也不由这些三项代替。所有未支持项应在验收报告中标为未覆盖。

SQLite 回执服务的 `--no-deduplication` 模式用于观察外部系统不支持幂等时的风险，单独使用新的 ledger 和独立运行报告：

```powershell
$ledger = Join-Path $env:TEMP ('harness-receipts-no-dedupe-' + [guid]::NewGuid().ToString('N') + '.sqlite3')
```

先按 `python -m scripts.receipt_service --help` 启动服务并加入 `--no-deduplication`，再运行矩阵。该模式不能与上一轮账本混用。

## 判读

这是一组受控故障样本，不证明任意外部系统 exactly-once。报告中的独立 SQLite `operations` 才是业务生效证据；PostgreSQL 的 `effects` 行数只能说明运行时台账。若核对 API、并发恢复或窗口钩子因当前实现不兼容而失败，原样保存错误并修复脚本/接口后重新运行，不能把“未写入”当作成功等待。

## 联调记录（2026-12-27）

实测环境为 Windows 10、Python 3.12.10、专用 PostgreSQL 测试库 `bench_test`，迁移命令实际应用了 0001、0002、0003；回执服务使用独立新 SQLite ledger。运行命令为：

```powershell
& '.\.venv\Scripts\python.exe' 'scripts\recovery_matrix.py' --repeat 10 --windows intent external_receipt effect_saved --receipt-url 'http://127.0.0.1:8765' --out 'runs/recovery-matrix-full.json'
```

| 故障窗口 | N | 严格条件通过 | 正确等待核对 | 核对决定 | 业务请求 / 生效 |
|---|---:|---:|---:|---|---:|
| intent 已提交，外部未请求 | 10 | 10 | 10 | retry × 10 | 10 / 10 |
| 外部回执已提交，运行时尚未保存结果 | 10 | 10 | 10 | applied × 10 | 10 / 10 |
| 运行时 effect 已保存，tool_result 尚未写入 | 10 | 10 | 不适用 | 无需核对 | 10 / 10 |

逐例严格核对了：预期回执是否存在、核对前状态与决定、任务最终 succeeded、每个业务键恰好一次外部请求和一次生效、一个 effect 行且无 pending、恰好一个 tool_result、两条预期模型请求（工具决定和最终答复），以及两个独立恢复进程只有一个成功、另一个因 `TaskConflict` 或已终态而退出。所有 30 例均满足这些条件；每个窗口平均 3.51–4.11 秒。逐例 PID、任务键、事件计数、回执及冲突详情见 [脱敏记录](raw/v2/matrix.json)。

初次 smoke 联调曾捕获 runner 自身的任务 ID 使用错误，及核对前缺少 resume 的问题，调试记录仅留在本机 runs 目录；这些失败发生在正式故障窗口核对前，不属于上述 30 例。受测窗口仍未覆盖模型响应提交后、审批请求提交后、批准后未执行、工具超时迟到成功和锁连接断开。
