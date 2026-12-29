"""Repeatable PostgreSQL run: change a file between two identical model calls."""

import asyncio
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.llm.mock import MockProvider
from harness.replay import replay
from harness.runtime import Runtime, TaskSpec
from harness.store import Store


class ChangeFile(MockProvider):
    def __init__(self, file: Path):
        super().__init__(script=(("read_file", {"path": file.name}),) * 2)
        self.file = file
        self.requests = 0

    async def complete(self, request):
        self.requests += 1
        if self.requests == 2:
            self.file.write_text("B", encoding="utf-8")
        return await super().complete(request)


async def main():
    store = await Store.connect(os.environ["DATABASE_URL"])
    try:
        with TemporaryDirectory() as root:
            os.environ["HARNESS_WORKSPACE"] = root
            file = Path(root) / "sample.txt"
            spec = TaskSpec(id="freshness", goal="Read twice", tools=("read_file",))
            rows = []
            for _ in range(10):
                file.write_text("A", encoding="utf-8")
                provider = ChangeFile(file)
                result = await Runtime(store, provider, spec, model="mock").run()
                file.unlink()  # A replay must not need the original input.
                before = provider.requests
                history = await replay(
                    store, result.task_id, goal=spec.goal, budget_tokens=spec.budget_tokens
                )
                values = [
                    json.loads(m["content"])["content"]
                    for m in history.history
                    if m["role"] == "tool"
                ]
                rows.append(
                    dict(
                        task_id=result.task_id,
                        status=result.status.value,
                        values=values,
                        replay_requests=provider.requests - before,
                        events=history.event_count,
                    )
                )
            print(json.dumps(rows, indent=2))
            return (
                0
                if all(
                    r["values"] == ["A", "B"]
                    and r["replay_requests"] == 0
                    and r["status"] == "succeeded"
                    for r in rows
                )
                else 1
            )
    finally:
        await store.aclose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop))
