"""Terminal Bench Trace Grader: deterministic CLI agent trajectory evaluator."""
from .core import (
    AssertionKind,
    AssertionOutcome,
    AssertionSpec,
    GradeReport,
    StepTrace,
    TaskRubric,
    TraceGrader,
    TraceValidationError,
    Trajectory,
    grade_trace_dict,
)

__version__ = "0.1.0"
__all__ = [
    "AssertionKind",
    "AssertionOutcome",
    "AssertionSpec",
    "GradeReport",
    "StepTrace",
    "TaskRubric",
    "TraceGrader",
    "TraceValidationError",
    "Trajectory",
    "grade_trace_dict",
]
