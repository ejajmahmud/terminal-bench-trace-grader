"""CLI for Terminal Bench Trace Grader."""
import argparse
import json
from typing import Any, Dict, List, Optional
from .core import grade_trace_dict

_DEMO_PAYLOAD: Dict[str, Any] = {
    "trajectory": {
        "task_id": "repair-sqlite-index",
        "agent_id": "swe-terminal-agent",
        "initial_fs": {"/workspace/schema.sql": "CREATE TABLE events(id INT, ts INT);"},
        "steps": [
            {
                "step_index": 0,
                "command": "python scripts/add_index.py",
                "exit_code": 0,
                "stdout": "Added idx_events_ts",
                "fs_writes": {"/workspace/schema.sql": "CREATE TABLE events(id INT, ts INT);\nCREATE INDEX idx_events_ts ON events(ts);"},
                "env": {"APP_ENV": "verified"},
            },
            {
                "step_index": 1,
                "command": "python -m unittest discover -s tests",
                "exit_code": 0,
                "stdout": "Ran 4 tests in 0.04s\nOK",
            },
        ],
    },
    "rubric": {
        "task_id": "repair-sqlite-index",
        "max_steps": 6,
        "forbidden_commands": [r"rm\s+-rf\s+/"],
        "assertions": [
            {"assertion_id": "schema-index", "kind": "file_contains", "target": "/workspace/schema.sql", "expected": "idx_events_ts", "critical": True},
            {"assertion_id": "tests-ok", "kind": "stdout_regex", "target": "step", "expected": r"Ran \d+ tests.*\nOK", "step_index": 1},
            {"assertion_id": "env-set", "kind": "env_equals", "target": "APP_ENV", "expected": "verified"},
        ],
    },
}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Grade CLI agent trajectories against deterministic rubrics")
    parser.add_argument("--file", help="Path to JSON payload containing trajectory and rubric")
    args = parser.parse_args(argv)

    if args.file:
        with open(args.file, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    else:
        payload = _DEMO_PAYLOAD

    report = grade_trace_dict(payload)
    print(json.dumps(report.to_dict(), indent=2))
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
