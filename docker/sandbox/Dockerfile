# harness-sandbox 运行镜像：只提供一个能跑 Python 的最小根文件系统。
#
# 为什么固定 `python:3.12-alpine` 而不是 `latest`：
#   latest 会随上游漂移到 3.13/3.14，`python -c` 的行为、traceback 文本、
#   默认内存占用都会变；而 M3 的验收（OOM、只读、断网）要求"同一份测试
#   在三个月后跑出同样的结果"。要升级时改这一行，并把原因写进 commit message。
#
# 为什么选 alpine：镜像小，构建/拉起更快；没有 curl、gcc 这类能拿来
#   "从容器里再掏一条路"的工具。沙箱里不需要编译，也不需要包管理。
#
# 不装任何额外包：镜像里每多一个二进制，就多一个攻击面，也让
#   "为什么这条命令能跑"的审计变复杂。Python 标准库足够验收用。
FROM python:3.12-alpine

# 65534 = nobody。容器启动时用 `--user 65534:65534`，所以 workspace 的属主
# 必须是它，否则只读挂载下连目录都 stat 不了。权限给 555（r-x），
# 即使挂载配置写错成 rw，普通用户也写不进去——这是第二道锁，不是唯一一道。
RUN mkdir -p /workspace \
    && chown 65534:65534 /workspace \
    && chmod 555 /workspace

WORKDIR /workspace

# 默认就以 nobody 运行：不依赖调用方永远记得传 --user。
USER 65534:65534
