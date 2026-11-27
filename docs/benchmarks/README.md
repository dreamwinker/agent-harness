# M1 证据目录

这个目录里的每个数字都要满足一条规矩：**能从仓库里重跑出来**。
README 或简历里写"35 条事件""115 个测试通过"，就必须能在这里找到对应的
命令、提交号和原始输出。

## 文件约定

| 路径 | 内容 |
|---|---|
| `raw/<sha>-<utc>.json` | `scripts/m1_evidence.py` 的原始输出：每条命令的 stdout/stderr/耗时、环境版本、从 `inspect --json` 提取的汇总 |
| `m1-run.md` | 人读的验收记录，所有数字引用上面的 raw 文件 |

## 重新生成

```bash
pip install -e ".[dev]"
docker compose up -d db                     # 等 healthy
python scripts/m1_evidence.py
```

脚本任何一步返回非零就直接退出并打印失败步骤——不允许"跑挂了还写文档"。

## 为什么不手写数字

手写时人会顺手把耗时写小、把事件数写圆。让脚本产生数字、让文档引用脚本，
是唯一能让"这个项目真的跑过"经得起追问的做法。
