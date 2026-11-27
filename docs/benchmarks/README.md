# 验收证据目录

这个目录里的每个数字都要满足一条规矩：**能从仓库里重跑出来**。
README 或简历里写"35 条事件""230 个测试通过"，就必须能在这里找到对应的
命令、提交号和原始输出。

## 文件约定

| 路径 | 内容 |
|---|---|
| `raw/<sha>-<utc>.json` | `scripts/m{1,2,3}_evidence.py` 的原始输出：每条命令的 stdout/stderr/耗时、环境版本、从 `inspect --json` 提取的汇总 |
| `raw/m4-<sha>-<utc>.json` | `scripts/m4_evidence.py`：六步（migrate/pytest/eval/faults/prefix/langgraph）合并成一份，含真模型调用的全部原始数字 |
| `m1-run.md` / `m2-run.md` / `m3-run.md` | 人读的验收记录，所有数字引用上面的 raw 文件 |
| `m4-run.md` / `m4-prefix-cache.md` | M4 评测与 Prefix Cache 对比记录；真模型数字额外标注模型名与日期 |

## 重新生成

```bash
pip install -e ".[dev]"
docker compose down -v && docker compose up -d db   # 空库 + 等 docker compose ps 显示 healthy
python scripts/m1_evidence.py                       # 全绿才落盘，任一步失败则退出码 1
python scripts/m2_evidence.py
python scripts/m3_evidence.py
python scripts/m4_evidence.py --repeat 3 --fault-cases 20   # 需要 DEEPSEEK_API_KEY，约 8 分钟
```

五份脚本各自对应一个里程碑；m1 还会跑一遍 `pytest --cov=harness --cov-branch` 取覆盖率。
**换里程碑重新生成前必须 `down -v`**，否则 migrate 那一步不是"空库首次应用"，
这份证据的语义就和文档对不上了。

两条刻意的规矩：

1. **只有全绿的运行才写进 `raw/`**。这个目录是"可引用的证据"，不是排查日志；
   失败时脚本打印失败步骤的 stderr 尾部并以 1 退出，修完重跑。
2. **覆盖率是第二遍 pytest 量出来的**（约 10 秒），数字和代码在同一次运行里对齐；
   不引用"上次大概 90%"这种说法。

## 为什么不手写数字

手写时人会顺手把耗时写小、把事件数写圆。让脚本产生数字、让文档引用脚本，
是唯一能让"这个项目真的跑过"经得起追问的做法。
