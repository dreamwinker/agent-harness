"""Recompute the published v2 comparisons without a database or provider key."""

import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "docs/benchmarks/raw/v2"


def read(name):
    return json.loads((ROOT / f"{name}.json").read_text(encoding="utf-8"))


def check(condition, label):
    if not condition:
        raise ValueError(f"evidence mismatch: {label}")


def verify():
    reference = read("live-v1")
    for version in (1, 2):
        reads = read(f"read-v{version}")
        expected = ["A", "A" if version == 1 else "B"]
        check(
            len(reads) == 10
            and all(
                r["values"] == expected and r["status"] == "succeeded" and r["replay_requests"] == 0
                for r in reads
            ),
            "freshness",
        )
        report = read(f"live-v{version}")
        check(
            report["provenance"]["task_set_sha256"] == reference["provenance"]["task_set_sha256"],
            "suite",
        )
        runs = report["runs"]
        check(len(runs) == len({r["spec_id"] for r in runs}) == 24, "tasks")
        check(all(r["success"] and "read_file" in r["called_tools"] for r in runs), "tool use")
        passed = sum(r["quality_pass"] for r in runs)
        check(passed == (21 if version == 1 else 22), "rubric")
        print(f"v{version}: {len(reads)} x {expected}, read_file 24/24, keyword checks {passed}/24")

    for file, n in [("matrix", 10), ("matrix-no-dedup", 1)]:
        report = read(file)
        cases = report["cases"]
        decisions = {"intent": "retry", "external_receipt": "applied", "effect_saved": None}
        check(report["deduplicate"] == (n == 10), file)
        check(Counter(c["window"] for c in cases) == dict.fromkeys(decisions, n), file)
        check(len({c["operation_id"] for c in cases}) == len(cases), "operation ids")
        for c in cases:
            w = c["window"]
            check(
                c["recovery_status_before_decision"]
                == (None if w == "effect_saved" else "waiting_reconciliation"),
                w,
            )
            check(
                c["decision"] == decisions[w] and c["receipt_found_at_crash"] == (w != "intent"), w
            )
            check(c["task_status"] == "succeeded" and c["model_request_events"] == 2, w)
            check(
                c["business_request_count"]
                == c["business_applied_count"]
                == c["effect_rows"]
                == c["tool_result_events"]
                == 1
                and c["pending_effects"] == 0,
                w,
            )
            workers = c["resume_pair"]
            check(
                len(workers) == 2
                and sum(x["status"] == "succeeded" and x["return_code"] == 0 for x in workers) == 1,
                w,
            )
            check(
                sum("TaskConflict" in (x["error"] or "") and x["return_code"] != 0 for x in workers)
                == 1,
                w,
            )
        print(f"{file}: {len(cases)} verified, one external write per operation")


if __name__ == "__main__":
    verify()
