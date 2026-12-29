"""Run the recovery demo on a disposable local database and a fresh receipt ledger."""

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def docker(*args: str) -> str:
    return subprocess.check_output(["docker", *args], text=True).strip()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--no-deduplication", action="store_true")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("repeat must be positive")
    out = ROOT / "runs" / f"demo-{uuid.uuid4().hex}"
    out.mkdir(parents=True)
    env = dict(os.environ, PYTHONUTF8="1", HARNESS_PROVIDER="mock")
    password = uuid.uuid4().hex
    print(f"Local evidence: {out}", flush=True)
    container = docker(
        "run",
        "--rm",
        "-d",
        "-e",
        f"POSTGRES_PASSWORD={password}",
        "-p",
        "127.0.0.1::5432",
        "postgres:16.4-alpine",
    )
    try:
        port = docker("port", container, "5432/tcp").rsplit(":", 1)[1]
        env["DATABASE_URL"] = f"postgresql://postgres:{password}@127.0.0.1:{port}/postgres"
        for _ in range(90):
            if (
                subprocess.run(
                    [
                        "docker",
                        "exec",
                        container,
                        "pg_isready",
                        "-q",
                        "-h",
                        "127.0.0.1",
                        "-U",
                        "postgres",
                    ]
                ).returncode
                == 0
            ):
                break
            time.sleep(1)
        else:
            raise RuntimeError("PostgreSQL startup timed out")

        def run(*command: str) -> None:
            with (out / "events.log").open("ab") as events:
                subprocess.run(
                    [sys.executable, *command], cwd=ROOT, env=env, stderr=events, check=True
                )

        run("-m", "harness.db", "migrate")
        print("1. 同一文件先读 A，再改成 B。删除文件后，从历史重建两次结果。", flush=True)
        with (out / "reads.json").open("wb") as target, (out / "events.log").open("ab") as logs:
            subprocess.run(
                [sys.executable, "-m", "scripts.read_freshness"],
                cwd=ROOT,
                env=env,
                stdout=target,
                stderr=logs,
                check=True,
            )
        reads = json.loads((out / "reads.json").read_text(encoding="utf-8"))
        print(f"读取与重放 {len(reads)} 轮，首轮结果 {reads[0]['values']}。", flush=True)
        print("2. 批准模拟写入，在三个不同位置强制终止进程。核对后让两个进程竞争恢复。", flush=True)
        options = ["--no-deduplication"] if args.no_deduplication else []
        with subprocess.Popen(
            [
                sys.executable,
                "-m",
                "scripts.receipt_service",
                "--ledger",
                str(out / "ledger.db"),
                *options,
            ],
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            text=True,
        ) as service:
            try:
                assert service.stdout is not None
                url = service.stdout.readline().strip()
                if not url.startswith("http://127.0.0.1:"):
                    raise RuntimeError("Receipt service failed to start")
                report = out / "report.json"
                run(
                    "-m",
                    "scripts.recovery_matrix",
                    "--repeat",
                    str(args.repeat),
                    "--receipt-url",
                    url,
                    "--out",
                    str(report),
                )
                data = json.loads(report.read_text(encoding="utf-8"))
                print("3. 核对独立 SQLite 账本。每次实验预期只有一次业务写入。")
                labels = {
                    "intent": "只登记意图，确认旧进程退出且尚未发送，授权重试",
                    "external_receipt": "外部已写，查到回执后补记结果",
                    "effect_saved": "本地已有结果，补齐事件",
                }
                for key, summary in data["summary"].items():
                    cases = [c for c in data["cases"] if c["window"] == key]
                    print(
                        f"{labels[key]} | 通过 {summary['completed']}/{summary['n']} | "
                        f"请求 {sum(c['business_request_count'] for c in cases)} | "
                        f"生效 {sum(c['business_applied_count'] for c in cases)}"
                    )
                print(f"原始报告、日志和账本保存在 {out}")
            finally:
                service.terminate()
    finally:
        docker("stop", "-t", "3", container)


if __name__ == "__main__":
    main()
