"""LangGraph run state schema."""
import operator
from typing import Annotated, TypedDict


class RunState(TypedDict, total=False):
    run_id: str
    tenant: str
    step: str
    raw_log: str
    log: str
    injection: list
    chunks: list
    top_score: float
    notes: list
    diagnosis: dict
    feedback: str
    grounding: dict
    patch_ok: bool
    decision: str
    reason: str
    status: str
    approval: dict
    pr: dict
    ci: dict
    diag_attempts: int
    ci_attempts: int
    trace: Annotated[list, operator.add]  # every node appends -> streamed to the UI
