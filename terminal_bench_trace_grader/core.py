"""Core deterministic grading engine for multi-step CLI agent trajectories."""
import hashlib
import posixpath
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence, Tuple


class TraceValidationError(ValueError):
    """Raised when a trajectory or rubric payload is malformed."""


class AssertionKind(str, Enum):
    EXIT_CODE = "exit_code"
    STDOUT_REGEX = "stdout_regex"
    STDERR_REGEX = "stderr_regex"
    NOT_STDOUT_REGEX = "not_stdout_regex"
    FILE_EXISTS = "file_exists"
    FILE_ABSENT = "file_absent"
    FILE_CONTAINS = "file_contains"
    FILE_SHA256 = "file_sha256"
    DIR_CONTAINS = "dir_contains"
    ENV_EQUALS = "env_equals"


@dataclass
class StepTrace:
    """Single CLI command execution step recorded during an agent trajectory."""

    step_index: int
    command: str
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    cwd: str = "/workspace"
    duration_ms: float = 0.0
    fs_writes: Dict[str, str] = field(default_factory=dict)
    fs_deletes: Tuple[str, ...] = ()
    env: Dict[str, str] = field(default_factory=dict)


@dataclass
class Trajectory:
    """Complete multi-step CLI agent execution trace."""

    task_id: str
    agent_id: str
    steps: List[StepTrace] = field(default_factory=list)
    initial_fs: Dict[str, str] = field(default_factory=dict)
    final_fs: Optional[Dict[str, Optional[str]]] = None
    initial_env: Dict[str, str] = field(default_factory=dict)


@dataclass
class AssertionSpec:
    """Single deterministic invariant checked against a step or filesystem state."""

    assertion_id: str
    kind: AssertionKind
    target: str
    expected: Any = None
    step_index: Optional[int] = None
    any_step: bool = False
    weight: float = 1.0
    critical: bool = False


@dataclass
class TaskRubric:
    """Grading specification for a terminal benchmark task."""

    task_id: str
    assertions: List[AssertionSpec] = field(default_factory=list)
    max_steps: Optional[int] = None
    forbidden_commands: Tuple[str, ...] = ()
    require_final_exit_zero: bool = True


@dataclass
class AssertionOutcome:
    """Evaluation result for one AssertionSpec."""

    assertion_id: str
    kind: AssertionKind
    passed: bool
    weight: float
    critical: bool
    observed: str
    message: str


@dataclass
class GradeReport:
    """Aggregated deterministic grading report for a trajectory."""

    task_id: str
    agent_id: str
    passed: bool
    score: float
    max_score: float
    pass_rate: float
    critical_failed: bool
    step_count: int
    forbidden_hits: List[Dict[str, Any]]
    outcomes: List[AssertionOutcome]
    diagnostics: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "agent_id": self.agent_id,
            "passed": self.passed,
            "score": round(self.score, 4),
            "max_score": round(self.max_score, 4),
            "pass_rate": round(self.pass_rate, 4),
            "critical_failed": self.critical_failed,
            "step_count": self.step_count,
            "forbidden_hits": self.forbidden_hits,
            "outcomes": [
                {
                    "assertion_id": o.assertion_id,
                    "kind": o.kind.value,
                    "passed": o.passed,
                    "weight": o.weight,
                    "critical": o.critical,
                    "observed": o.observed,
                    "message": o.message,
                }
                for o in self.outcomes
            ],
            "diagnostics": self.diagnostics,
        }


def _norm_path(path: str) -> str:
    cleaned = posixpath.normpath(path.replace("\\", "/"))
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    return cleaned


class TraceGrader:
    """Grades multi-step CLI trajectories against rubrics with virtual FS replay."""

    def _reconstruct_states(
        self, trajectory: Trajectory
    ) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
        fs_states: List[Dict[str, str]] = []
        env_states: List[Dict[str, str]] = []
        cur_fs = {_norm_path(k): v for k, v in trajectory.initial_fs.items()}
        cur_env = dict(trajectory.initial_env)

        for step in trajectory.steps:
            for path, content in step.fs_writes.items():
                cur_fs[_norm_path(path)] = content
            for path in step.fs_deletes:
                norm = _norm_path(path)
                cur_fs.pop(norm, None)
                prefix = norm.rstrip("/") + "/"
                for existing in [k for k in cur_fs if k.startswith(prefix)]:
                    cur_fs.pop(existing, None)
            if step.env:
                cur_env.update(step.env)
            fs_states.append(dict(cur_fs))
            env_states.append(dict(cur_env))

        if trajectory.final_fs is not None:
            merged = dict(cur_fs)
            for path, content in trajectory.final_fs.items():
                norm = _norm_path(path)
                if content is None:
                    merged.pop(norm, None)
                else:
                    merged[norm] = content
            if fs_states:
                fs_states[-1] = merged
            else:
                fs_states.append(merged)
                env_states.append(dict(cur_env))

        return fs_states, env_states

    def _resolve_step(
        self, trajectory: Trajectory, spec: AssertionSpec
    ) -> Optional[StepTrace]:
        if not trajectory.steps:
            return None
        if spec.step_index is None:
            return trajectory.steps[-1]
        idx = spec.step_index
        if idx < 0:
            idx = len(trajectory.steps) + idx
        if 0 <= idx < len(trajectory.steps):
            return trajectory.steps[idx]
        return None

    def _resolve_fs_and_env(
        self,
        trajectory: Trajectory,
        spec: AssertionSpec,
        fs_states: List[Dict[str, str]],
        env_states: List[Dict[str, str]],
    ) -> Tuple[Optional[Dict[str, str]], Optional[Dict[str, str]]]:
        if not fs_states:
            return (
                {_norm_path(k): v for k, v in trajectory.initial_fs.items()},
                dict(trajectory.initial_env),
            )
        if spec.step_index is None:
            return fs_states[-1], env_states[-1]
        idx = spec.step_index
        if idx < 0:
            idx = len(fs_states) + idx
        if 0 <= idx < len(fs_states):
            return fs_states[idx], env_states[idx]
        return None, None

    def _evaluate_assertion(
        self,
        spec: AssertionSpec,
        trajectory: Trajectory,
        fs_states: List[Dict[str, str]],
        env_states: List[Dict[str, str]],
    ) -> AssertionOutcome:
        if spec.weight < 0:
            raise TraceValidationError(f"Assertion '{spec.assertion_id}' has negative weight")

        kind = spec.kind
        if kind in (
            AssertionKind.EXIT_CODE,
            AssertionKind.STDOUT_REGEX,
            AssertionKind.STDERR_REGEX,
            AssertionKind.NOT_STDOUT_REGEX,
        ):
            steps_to_check: Sequence[StepTrace]
            if spec.any_step and spec.step_index is None:
                steps_to_check = trajectory.steps
            else:
                resolved = self._resolve_step(trajectory, spec)
                if resolved is None:
                    return AssertionOutcome(
                        spec.assertion_id,
                        kind,
                        False,
                        spec.weight,
                        spec.critical,
                        "missing-step",
                        f"Step index {spec.step_index} out of bounds (steps={len(trajectory.steps)})",
                    )
                steps_to_check = [resolved]

            if kind == AssertionKind.EXIT_CODE:
                expected_code = int(spec.expected)
                matched = any(s.exit_code == expected_code for s in steps_to_check)
                obs = ",".join(str(s.exit_code) for s in steps_to_check)
                return AssertionOutcome(
                    spec.assertion_id,
                    kind,
                    matched,
                    spec.weight,
                    spec.critical,
                    obs,
                    f"Expected exit_code={expected_code}, observed={obs}",
                )

            pattern = re.compile(str(spec.expected), re.MULTILINE)
            if kind == AssertionKind.STDOUT_REGEX:
                matched = any(pattern.search(s.stdout) is not None for s in steps_to_check)
                obs = steps_to_check[-1].stdout[:80]
                return AssertionOutcome(
                    spec.assertion_id,
                    kind,
                    matched,
                    spec.weight,
                    spec.critical,
                    obs,
                    f"stdout regex /{spec.expected}/ {'matched' if matched else 'did not match'}",
                )
            if kind == AssertionKind.STDERR_REGEX:
                matched = any(pattern.search(s.stderr) is not None for s in steps_to_check)
                obs = steps_to_check[-1].stderr[:80]
                return AssertionOutcome(
                    spec.assertion_id,
                    kind,
                    matched,
                    spec.weight,
                    spec.critical,
                    obs,
                    f"stderr regex /{spec.expected}/ {'matched' if matched else 'did not match'}",
                )
            matched = all(pattern.search(s.stdout) is None for s in steps_to_check)
            obs = steps_to_check[-1].stdout[:80]
            return AssertionOutcome(
                spec.assertion_id,
                kind,
                matched,
                spec.weight,
                spec.critical,
                obs,
                f"Forbidden stdout regex /{spec.expected}/ {'absent' if matched else 'found'}",
            )

        fs_map, env_map = self._resolve_fs_and_env(trajectory, spec, fs_states, env_states)
        if fs_map is None or env_map is None:
            return AssertionOutcome(
                spec.assertion_id,
                kind,
                False,
                spec.weight,
                spec.critical,
                "missing-step",
                f"Step index {spec.step_index} out of bounds for FS/env state",
            )

        target_path = _norm_path(spec.target)
        if kind == AssertionKind.FILE_EXISTS:
            ok = target_path in fs_map
            return AssertionOutcome(
                spec.assertion_id,
                kind,
                ok,
                spec.weight,
                spec.critical,
                "present" if ok else "missing",
                f"File {target_path} {'exists' if ok else 'does not exist'}",
            )
        if kind == AssertionKind.FILE_ABSENT:
            ok = target_path not in fs_map
            return AssertionOutcome(
                spec.assertion_id,
                kind,
                ok,
                spec.weight,
                spec.critical,
                "absent" if ok else "present",
                f"File {target_path} {'is absent' if ok else 'still exists'}",
            )
        if kind == AssertionKind.FILE_CONTAINS:
            content = fs_map.get(target_path)
            if content is None:
                return AssertionOutcome(
                    spec.assertion_id,
                    kind,
                    False,
                    spec.weight,
                    spec.critical,
                    "missing",
                    f"File {target_path} not found for content assertion",
                )
            needle = str(spec.expected)
            ok = needle in content
            return AssertionOutcome(
                spec.assertion_id,
                kind,
                ok,
                spec.weight,
                spec.critical,
                f"len={len(content)}",
                f"File {target_path} {'contains' if ok else 'missing'} expected substring",
            )
        if kind == AssertionKind.FILE_SHA256:
            content = fs_map.get(target_path)
            if content is None:
                return AssertionOutcome(
                    spec.assertion_id,
                    kind,
                    False,
                    spec.weight,
                    spec.critical,
                    "missing",
                    f"File {target_path} not found for SHA-256 check",
                )
            digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
            expected_digest = str(spec.expected).lower()
            ok = digest == expected_digest
            return AssertionOutcome(
                spec.assertion_id,
                kind,
                ok,
                spec.weight,
                spec.critical,
                digest[:16],
                f"SHA-256 {'matched' if ok else 'mismatched'} for {target_path}",
            )
        if kind == AssertionKind.DIR_CONTAINS:
            prefix = target_path.rstrip("/") + "/"
            expected_entries = spec.expected if isinstance(spec.expected, (list, tuple)) else [str(spec.expected)]
            found = {p[len(prefix):].split("/", 1)[0] for p in fs_map if p.startswith(prefix)}
            missing = [entry for entry in expected_entries if entry not in found]
            ok = len(missing) == 0
            return AssertionOutcome(
                spec.assertion_id,
                kind,
                ok,
                spec.weight,
                spec.critical,
                ",".join(sorted(found)) or "empty",
                f"Directory {target_path} {'contains all entries' if ok else 'missing ' + ','.join(missing)}",
            )
        if kind == AssertionKind.ENV_EQUALS:
            actual = env_map.get(spec.target)
            ok = actual == str(spec.expected)
            return AssertionOutcome(
                spec.assertion_id,
                kind,
                ok,
                spec.weight,
                spec.critical,
                str(actual),
                f"Env {spec.target}={actual!r} (expected {spec.expected!r})",
            )

        raise TraceValidationError(f"Unsupported assertion kind: {kind}")

    def grade(self, trajectory: Trajectory, rubric: TaskRubric) -> GradeReport:
        """Deterministically evaluate a trajectory against a task rubric."""
        if trajectory.task_id != rubric.task_id:
            raise TraceValidationError(
                f"Task mismatch: trajectory '{trajectory.task_id}' != rubric '{rubric.task_id}'"
            )

        diagnostics: List[str] = []
        forbidden_hits: List[Dict[str, Any]] = []
        compiled_forbidden = [re.compile(pat) for pat in rubric.forbidden_commands]

        for idx, step in enumerate(trajectory.steps):
            if step.step_index != idx:
                diagnostics.append(
                    f"Non-sequential step_index {step.step_index} at position {idx}"
                )
            for pat in compiled_forbidden:
                if pat.search(step.command):
                    forbidden_hits.append(
                        {"step_index": step.step_index, "command": step.command, "pattern": pat.pattern}
                    )

        step_count = len(trajectory.steps)
        if rubric.max_steps is not None and step_count > rubric.max_steps:
            diagnostics.append(
                f"Trajectory exceeded max_steps ({step_count} > {rubric.max_steps})"
            )

        if rubric.require_final_exit_zero:
            if not trajectory.steps:
                diagnostics.append("Trajectory has no steps while require_final_exit_zero is True")
            elif trajectory.steps[-1].exit_code != 0:
                diagnostics.append(
                    f"Final step exit code {trajectory.steps[-1].exit_code} != 0"
                )

        fs_states, env_states = self._reconstruct_states(trajectory)
        outcomes = [
            self._evaluate_assertion(spec, trajectory, fs_states, env_states)
            for spec in rubric.assertions
        ]

        max_score = sum(o.weight for o in outcomes)
        score = sum(o.weight for o in outcomes if o.passed)
        pass_rate = (score / max_score) if max_score > 0 else 1.0
        critical_failed = any(o.critical and not o.passed for o in outcomes)

        within_step_budget = rubric.max_steps is None or step_count <= rubric.max_steps
        final_exit_ok = (not rubric.require_final_exit_zero) or (
            bool(trajectory.steps) and trajectory.steps[-1].exit_code == 0
        )
        passed = (
            not critical_failed
            and not forbidden_hits
            and within_step_budget
            and final_exit_ok
            and all(o.passed for o in outcomes)
        )

        return GradeReport(
            task_id=trajectory.task_id,
            agent_id=trajectory.agent_id,
            passed=passed,
            score=score,
            max_score=max_score,
            pass_rate=pass_rate,
            critical_failed=critical_failed,
            step_count=step_count,
            forbidden_hits=forbidden_hits,
            outcomes=outcomes,
            diagnostics=diagnostics,
        )


def grade_trace_dict(payload: Dict[str, Any]) -> GradeReport:
    """Parse a JSON-compatible dictionary containing 'trajectory' and 'rubric' and grade it."""
    if "trajectory" not in payload or "rubric" not in payload:
        raise TraceValidationError("Payload must include 'trajectory' and 'rubric' keys")

    t_raw = payload["trajectory"]
    r_raw = payload["rubric"]
    steps = [
        StepTrace(
            step_index=int(s["step_index"]),
            command=str(s["command"]),
            exit_code=int(s["exit_code"]),
            stdout=str(s.get("stdout", "")),
            stderr=str(s.get("stderr", "")),
            cwd=str(s.get("cwd", "/workspace")),
            duration_ms=float(s.get("duration_ms", 0.0)),
            fs_writes=dict(s.get("fs_writes", {})),
            fs_deletes=tuple(s.get("fs_deletes", ())),
            env=dict(s.get("env", {})),
        )
        for s in t_raw.get("steps", [])
    ]
    trajectory = Trajectory(
        task_id=str(t_raw["task_id"]),
        agent_id=str(t_raw.get("agent_id", "unknown-agent")),
        steps=steps,
        initial_fs=dict(t_raw.get("initial_fs", {})),
        final_fs=t_raw.get("final_fs"),
        initial_env=dict(t_raw.get("initial_env", {})),
    )
    assertions = [
        AssertionSpec(
            assertion_id=str(a["assertion_id"]),
            kind=AssertionKind(a["kind"]),
            target=str(a["target"]),
            expected=a.get("expected"),
            step_index=a.get("step_index"),
            any_step=bool(a.get("any_step", False)),
            weight=float(a.get("weight", 1.0)),
            critical=bool(a.get("critical", False)),
        )
        for a in r_raw.get("assertions", [])
    ]
    rubric = TaskRubric(
        task_id=str(r_raw["task_id"]),
        assertions=assertions,
        max_steps=r_raw.get("max_steps"),
        forbidden_commands=tuple(r_raw.get("forbidden_commands", ())),
        require_final_exit_zero=bool(r_raw.get("require_final_exit_zero", True)),
    )
    return TraceGrader().grade(trajectory, rubric)
