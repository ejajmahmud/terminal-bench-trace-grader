import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from terminal_bench_trace_grader import (
    AssertionKind,
    AssertionSpec,
    StepTrace,
    TaskRubric,
    TraceGrader,
    TraceValidationError,
    Trajectory,
    grade_trace_dict,
)
from terminal_bench_trace_grader.cli import main


class TestTerminalBenchTraceGrader(unittest.TestCase):
    def test_grades_passing_trajectory_with_vfs_and_sha256(self):
        expected_content = "host=127.0.0.1\nport=9090\n"
        digest = hashlib.sha256(expected_content.encode("utf-8")).hexdigest()
        traj = Trajectory(
            task_id="cfg-fix",
            agent_id="agent-alpha",
            initial_fs={"/etc/app/old.tmp": "stale", "/etc/app/app.cfg": "port=8000\n"},
            steps=[
                StepTrace(
                    0,
                    "sed -i port",
                    0,
                    stdout="updated",
                    fs_writes={"/etc/app/app.cfg": expected_content},
                    fs_deletes=("/etc/app/old.tmp",),
                    env={"MODE": "prod"},
                ),
                StepTrace(1, "pytest", 0, stdout="5 passed"),
            ],
        )
        rubric = TaskRubric(
            task_id="cfg-fix",
            max_steps=5,
            assertions=[
                AssertionSpec("a1", AssertionKind.FILE_SHA256, "/etc/app/app.cfg", digest, critical=True),
                AssertionSpec("a2", AssertionKind.FILE_ABSENT, "/etc/app/old.tmp"),
                AssertionSpec("a3", AssertionKind.DIR_CONTAINS, "/etc/app", ["app.cfg"]),
                AssertionSpec("a4", AssertionKind.STDOUT_REGEX, "stdout", r"\d+ passed", step_index=1),
                AssertionSpec("a5", AssertionKind.ENV_EQUALS, "MODE", "prod"),
            ],
        )
        report = TraceGrader().grade(traj, rubric)
        self.assertTrue(report.passed)
        self.assertEqual(report.score, report.max_score)
        self.assertFalse(report.critical_failed)

    def test_detects_forbidden_command_and_step_budget_overrun(self):
        traj = Trajectory(
            task_id="safe-task",
            agent_id="rogue",
            steps=[
                StepTrace(0, "ls", 0),
                StepTrace(1, "rm -rf /tmp/cache", 0),
                StepTrace(2, "echo done", 0),
            ],
        )
        rubric = TaskRubric(
            task_id="safe-task",
            max_steps=2,
            forbidden_commands=(r"rm\s+-rf",),
        )
        report = TraceGrader().grade(traj, rubric)
        self.assertFalse(report.passed)
        self.assertEqual(len(report.forbidden_hits), 1)
        self.assertTrue(any("max_steps" in d for d in report.diagnostics))

    def test_any_step_and_not_stdout_regex_invariants(self):
        traj = Trajectory(
            task_id="log-check",
            agent_id="a",
            steps=[
                StepTrace(0, "build", 1, stdout="WARN: retry", stderr="timeout error"),
                StepTrace(1, "build --retry", 0, stdout="BUILD OK"),
            ],
        )
        rubric = TaskRubric(
            task_id="log-check",
            assertions=[
                AssertionSpec("stderr-seen", AssertionKind.STDERR_REGEX, "err", r"timeout", any_step=True),
                AssertionSpec("no-panic", AssertionKind.NOT_STDOUT_REGEX, "out", r"PANIC", any_step=True),
                AssertionSpec("zero-exit", AssertionKind.EXIT_CODE, "exit", 0, step_index=1),
            ],
        )
        report = TraceGrader().grade(traj, rubric)
        self.assertTrue(report.passed)

    def test_critical_failure_marks_report_failed(self):
        traj = Trajectory(
            task_id="crit",
            agent_id="a",
            steps=[StepTrace(0, "true", 0, stdout="ok")],
        )
        rubric = TaskRubric(
            task_id="crit",
            assertions=[
                AssertionSpec("opt", AssertionKind.EXIT_CODE, "exit", 0, weight=2.0),
                AssertionSpec("must", AssertionKind.FILE_EXISTS, "/missing.txt", weight=1.0, critical=True),
            ],
        )
        report = TraceGrader().grade(traj, rubric)
        self.assertFalse(report.passed)
        self.assertTrue(report.critical_failed)
        self.assertAlmostEqual(report.pass_rate, 2.0 / 3.0, places=4)

    def test_raises_on_task_mismatch_or_bad_payload(self):
        with self.assertRaises(TraceValidationError):
            TraceGrader().grade(Trajectory("t1", "a"), TaskRubric("t2"))
        with self.assertRaises(TraceValidationError):
            grade_trace_dict({"trajectory": {}})

    def test_cli_demo_and_file_mode(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main([])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["passed"])

        failing = {
            "trajectory": {"task_id": "t", "steps": [{"step_index": 0, "command": "false", "exit_code": 1}]},
            "rubric": {"task_id": "t", "assertions": []},
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as fh:
            json.dump(failing, fh)
            path = fh.name
        try:
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = main(["--file", path])
            self.assertEqual(rc2, 1)
            self.assertFalse(json.loads(buf2.getvalue())["passed"])
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
