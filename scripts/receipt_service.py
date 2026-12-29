"""独立模拟业务服务。使用持久化 SQLite 账本记录每次请求与实际生效。"""

from __future__ import annotations

import argparse
import json
import sqlite3
import uuid
from contextlib import closing
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.error import HTTPError
from urllib.parse import quote, unquote
from urllib.request import Request, urlopen


class ReceiptClient:
    def __init__(self, base_url: str, timeout: float = 15) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, route: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        request = Request(
            self.base_url + route, data=body, headers={"Content-Type": "application/json"}
        )
        with urlopen(request, timeout=self.timeout) as response:
            return cast(dict[str, Any], json.load(response))

    def write(self, operation_id: str, args: dict[str, Any]) -> dict[str, Any]:
        return self._request("/write", {"operation_id": operation_id, "args": args})

    def lookup(self, operation_id: str) -> dict[str, Any] | None:
        try:
            return self._request("/receipt/" + quote(operation_id, safe=""))
        except HTTPError as exc:
            if exc.code != HTTPStatus.NOT_FOUND:
                raise
            exc.close()
            return None

    def stats(self) -> dict[str, Any]:
        return self._request("/stats")


class Ledger:
    def __init__(self, path: Path, *, deduplicate: bool) -> None:
        self.path = path
        self.deduplicate = deduplicate
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("pragma journal_mode = wal")
            conn.executescript(
                """
                create table if not exists requests (
                    seq integer primary key, operation_id text not null,
                    args text not null, outcome text not null, receipt_id text
                );
                create table if not exists receipts (
                    seq integer primary key, operation_id text not null,
                    args text not null, receipt_id text not null unique
                );
                create index if not exists receipts_operation on receipts(operation_id, seq);
                """
            )

    def write(self, operation_id: str, args: dict[str, Any]) -> dict[str, Any] | None:
        encoded = json.dumps(args, sort_keys=True, separators=(",", ":"))
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("begin immediate")
            row = conn.execute(
                "select args, receipt_id from receipts where operation_id = ? order by seq limit 1",
                (operation_id,),
            ).fetchone()
            if self.deduplicate and row is not None:
                old_args, receipt_id = row
                outcome = "reused" if old_args == encoded else "conflict"
            else:
                receipt_id = str(uuid.uuid4())
                conn.execute(
                    "insert into receipts (operation_id, args, receipt_id) values (?, ?, ?)",
                    (operation_id, encoded, receipt_id),
                )
                outcome = "applied"
            conn.execute(
                """
                insert into requests (operation_id, args, outcome, receipt_id)
                values (?, ?, ?, ?)
                """,
                (operation_id, encoded, outcome, None if outcome == "conflict" else receipt_id),
            )
        if outcome == "conflict":
            return None
        return self._receipt(operation_id, encoded, receipt_id)

    def lookup(self, operation_id: str) -> dict[str, Any] | None:
        with closing(sqlite3.connect(self.path)) as conn:
            row = conn.execute(
                """
                select args, receipt_id from receipts where operation_id = ?
                order by seq desc limit 1
                """,
                (operation_id,),
            ).fetchone()
        return None if row is None else self._receipt(operation_id, *row)

    def stats(self) -> dict[str, Any]:
        with closing(sqlite3.connect(self.path)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("begin")
            requests = conn.execute(
                "select seq, operation_id, outcome, receipt_id from requests order by seq"
            ).fetchall()
            receipts = conn.execute(
                "select operation_id, args, receipt_id from receipts order by seq"
            ).fetchall()
        return {
            "requests": len(requests),
            "applied": len(receipts),
            "request_log": [dict(row) for row in requests],
            "operations": [self._receipt(*tuple(row)) for row in receipts],
        }

    @staticmethod
    def _receipt(operation_id: str, args: str, receipt_id: str) -> dict[str, Any]:
        return {
            "operation_id": operation_id,
            "receipt_id": receipt_id,
            "result": {"ok": True, "args": json.loads(args)},
        }


def _handler(ledger: Ledger) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            if self.path != "/write":
                self._json(HTTPStatus.NOT_FOUND, {})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 1024 * 1024:
                    raise ValueError("invalid request size")
                data = json.loads(self.rfile.read(size))
                operation_id, args = data["operation_id"], data["args"]
                if (
                    not isinstance(operation_id, str)
                    or not operation_id
                    or not isinstance(args, dict)
                ):
                    raise ValueError("invalid operation")
            except (KeyError, TypeError, ValueError):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid write request"})
                return
            receipt = ledger.write(operation_id, args)
            if receipt is None:
                self._json(
                    HTTPStatus.CONFLICT, {"error": "operation_id already has different args"}
                )
            else:
                self._json(HTTPStatus.OK, receipt)

        def do_GET(self) -> None:
            if self.path == "/stats":
                self._json(HTTPStatus.OK, ledger.stats())
                return
            if self.path.startswith("/receipt/"):
                receipt = ledger.lookup(unquote(self.path.removeprefix("/receipt/")))
                if receipt is not None:
                    self._json(HTTPStatus.OK, receipt)
                    return
            self._json(HTTPStatus.NOT_FOUND, {})

        def log_message(self, format: str, *args: Any) -> None:
            pass

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-deduplication", action="store_true")
    args = parser.parse_args()
    ledger = Ledger(args.ledger, deduplicate=not args.no_deduplication)
    with ThreadingHTTPServer(("127.0.0.1", args.port), _handler(ledger)) as server:
        print(f"http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
