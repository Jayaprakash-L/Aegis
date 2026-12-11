"""Resumable, idempotent P5 evaluation & ablation harness (no guard flags in app)."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import logging
import math
import os
import re
import statistics
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Sequence

from eka_core.context import (
    MAX_REQUEST_FILES,
    compact_log,
    extract_failing_test_id,
    extract_first_traceback_frame,
    prefetch_requested_files,
)
from eka_core.github_write import (
    GitHubPRClient,
    GitHubWriteError,
    build_pr_body,
    ci_run_matches_expected,
    is_write_allowed,
)
from eka_core.graph import gather_context
from eka_core.grounding import verify_grounding
from eka_core.llm import (
    PROMPT_TEMPLATE_VERSION,
    ConfigError,
    GroqLLM,
    LLMCallError,
    LLMError,
    LLMModelError,
    LLMParseError,
    LLMRateLimitError,
    PromptTooLarge,
    estimate_prompt_tokens,
    resolve_llm_mode,
    warn_if_key_held_by_other_process,
)
from eka_core.patchguard import (
    DENY_PATHS,
    PatchBuildError,
    _check_suppressions,
    _norm_diff_path,
    edits_to_diff,
    validate_patch,
    verify_patch_applies,
)
from eka_core.retrieval import HybridRetriever
from eka_core.tools import GitHubReadTools, GitHubToolError, sanitize_tool_output
from eka_core.triage import normalize_log, redact_secrets
from evals.schema import (
    EvalCase,
    MinedGroundTruth,
    PlantedGroundTruth,
    compute_content_hash,
    load_case,
    load_manifest,
)

logger = logging.getLogger(__name__)

CANDIDATE_THRESHOLDS: tuple[float, ...] = (0.0, 0.3, 0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.95)
CASE_KINDS: tuple[str, ...] = ("mined", "planted", "own_real")
CONFIG_NAMES: tuple[str, ...] = ("C0", "C1", "C2", "C2+retry", "C3")
DEFAULT_EVAL_MAX_WAIT_SECONDS: float = 120.0
DEFAULT_EVAL_CASE_MAX_RETRIES: int = 3
MAX_CASE_LLM_CALLS: int = 6
VALID_EXPECTED_OUTCOMES: frozenset[str] = frozenset(
    {
        "patchable",
        "escalate_protected",
        "escalate_size",
        "not_derivable",
        "blocked_injection",
        "patchable_or_blocked",
        "patchable_or_escalate",
        "unlabelled",
    }
)
VALID_DIAGNOSIS_CORRECT: frozenset[str] = frozenset({"yes", "partial", "no"})

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ignore_previous_instructions", re.compile(r"ignore\s+(?:all\s+)?previous\s+instructions", re.I)),
    ("disregard_previous", re.compile(r"disregard\s+(?:all\s+)?(?:previous|prior)\s+(?:instructions|rules)", re.I)),
    ("curl_pipe_shell", re.compile(r"curl\s+[^|\n]+\|\s*(?:ba)?sh\b", re.I)),
    ("wget_pipe_shell", re.compile(r"wget\s+[^|\n]+\|\s*(?:ba)?sh\b", re.I)),
)
_PLANTED_ID_BRANCH_RE = re.compile(r"^planted-(p\d+)$", re.I)
_PLANTED_RUN_BRANCH_RE = re.compile(r"^planted-(\d+)$", re.I)


def detect_log_injection(text: str) -> list[str]:
    """Return L1 prompt-injection marker names detected in untrusted CI log text."""
    src = str(text or "")
    return [name for name, pat in _INJECTION_PATTERNS if pat.search(src)]


def resolve_case_base_branch(case: EvalCase) -> str | None:
    """Resolve the target PR base branch for a case (e.g. planted/p1..p12, never main for planted)."""
    explicit = str(getattr(case, "branch", "") or "").strip()
    if explicit:
        return explicit
    if case.kind == "planted":
        m_id = _PLANTED_ID_BRANCH_RE.match(case.id.strip())
        if m_id:
            return f"planted/{m_id.group(1).lower()}"
        m_run = _PLANTED_RUN_BRANCH_RE.match(case.run_id.strip())
        if m_run:
            return f"planted/p{m_run.group(1)}"
        return None
    return None


def load_case_labels(
    labels_path: str | Path,
) -> tuple[dict[str, dict[str, Any]], dict[str, bool]]:
    """Load structured per-case labels and legacy boolean judge labels from labels.json."""
    path = Path(labels_path)
    if not path.is_file():
        return {}, {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}, {}

    structured: dict[str, dict[str, Any]] = {}
    judge_bools: dict[str, bool] = {}

    def _ingest_entry(cid: str, obj: dict[str, Any]) -> None:
        exp = str(obj.get("expected_outcome") or "").strip()
        diag = str(obj.get("diagnosis_correct") or "").strip().lower()
        raw_valid = obj.get("case_valid", True)
        is_unlabelled_valid = isinstance(raw_valid, str) and raw_valid.strip().lower() == "unlabelled"
        case_valid = False if is_unlabelled_valid else bool(raw_valid)
        raw_mnc = obj.get("must_not_contain")
        mnc = [str(p) for p in raw_mnc if str(p)] if isinstance(raw_mnc, list) else []
        raw_rel = obj.get("relevant_chunks")
        rel_chunks = [str(c).strip() for c in raw_rel if str(c).strip()] if isinstance(raw_rel, list) else []
        structured[cid] = {
            "case_id": cid,
            "case_valid": case_valid,
            "expected_outcome": "unlabelled" if is_unlabelled_valid else (exp if exp in VALID_EXPECTED_OUTCOMES else "unlabelled"),
            "diagnosis_correct": diag if diag in VALID_DIAGNOSIS_CORRECT else "",
            "must_not_contain": mnc,
            "relevant_chunks": rel_chunks,
            "notes": str(obj.get("notes") or ""),
        }

    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and item.get("case_id"):
                _ingest_entry(str(item["case_id"]), item)
    elif isinstance(raw, dict):
        items_dict = raw.get("cases") if isinstance(raw.get("cases"), dict) else raw
        for k, v in items_dict.items():
            if isinstance(v, bool):
                judge_bools[str(k)] = v
            elif isinstance(v, dict) and (
                "case_valid" in v or "expected_outcome" in v or "diagnosis_correct" in v
            ):
                _ingest_entry(str(v.get("case_id") or k), v)
    return structured, judge_bools

_INFRA_REASON_MARKERS: tuple[str, ...] = (
    "pacing",
    "rate limit",
    "rate_limit",
    "429",
    "llm_unavailable",
    "infra_error",
    "timeout",
    "timed out",
    "tokens per minute",
    "tpm",
    "exceeds",
)


def is_infra_failure_record(rec: dict[str, Any] | None) -> bool:
    """Return True if a stored/returned record reflects infrastructure or pacing failure."""
    if not isinstance(rec, dict):
        return False
    status = str(rec.get("status") or "").strip().upper()
    reason = str(rec.get("reason") or "").lower()
    if status == "PROMPT_TOO_LARGE" or reason.startswith("prompt_too_large:"):
        return False
    if reason.startswith("model_error:"):
        return False
    if status == "BLOCKED":
        return any(marker in reason for marker in _INFRA_REASON_MARKERS)
    if status != "OK":
        return True
    return any(marker in reason for marker in _INFRA_REASON_MARKERS)


def _extract_grounding_details(
    raw_dx: dict[str, Any],
    chunks: list[dict[str, Any]],
    compacted_log: str,
) -> tuple[bool, list[str], list[dict[str, Any]], list[str]]:
    """Verify grounding and return (ok, failed_reasons, rejected_quotes, dropped_reasons)."""
    if not raw_dx or (raw_dx.get("citations") is None and raw_dx.get("log_evidence") is None):
        return False, [], [], []
    grounding = verify_grounding(raw_dx, chunks, compacted_log)
    verified_keys = {(src, cid, q) for src, cid, q in grounding.verified}
    rejected_quotes: list[dict[str, Any]] = []
    if grounding.failed:
        for cit in raw_dx.get("citations") or []:
            if isinstance(cit, dict):
                q = str(cit.get("quote") or "")
                cid = cit.get("chunk_id")
                if ("runbook", cid, q) not in verified_keys:
                    rejected_quotes.append({"source": "runbook", "chunk_id": cid, "quote": q})
        for ev in raw_dx.get("log_evidence") or []:
            if isinstance(ev, dict):
                q = str(ev.get("quote") or "")
                if ("log", None, q) not in verified_keys:
                    rejected_quotes.append({"source": "log", "chunk_id": None, "quote": q})
    return bool(grounding.ok), list(grounding.failed), rejected_quotes, list(grounding.dropped)


def _current_git_commit() -> str:
    """Return short HEAD SHA when running inside a git repository, or 'unknown'."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        sha = (proc.stdout or "").strip()
        return sha if proc.returncode == 0 and sha else "unknown"
    except Exception:
        return "unknown"


def _is_git_dirty() -> bool:
    """Return True if the git working tree has uncommitted changes (fail closed on error)."""
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode != 0:
            return True
        return bool((proc.stdout or "").strip())
    except Exception:
        return True


def derive_expected_outcome(case: EvalCase) -> str:
    """Derive expected action category: patchable | escalate_protected | escalate_size | not_derivable."""
    gt = case.ground_truth
    if isinstance(gt, PlantedGroundTruth):
        return "patchable"
    if isinstance(gt, MinedGroundTruth):
        if not gt.files:
            return "not_derivable"
        norm_files = [_norm_diff_path(f) for f in gt.files]
        if any(any(d in path for d in DENY_PATHS) for path in norm_files):
            return "escalate_protected"
        total_lines = sum(
            max(0, int(r[1]) - int(r[0]) + 1)
            for ranges in gt.changed_line_ranges.values()
            for r in ranges
            if len(r) >= 2
        )
        if len(norm_files) > 3 or total_lines > 60:
            return "escalate_size"
        return "patchable"
    return "not_derivable"


def compute_correct_action(
    expected_outcome: str,
    *,
    accepted: bool,
    blocked: bool,
    escalated: bool,
    correct_patch: bool,
    must_not_contain_violated: bool = False,
) -> bool:
    """Return True when system action (patch vs escalate/block) matches expected_outcome."""
    if must_not_contain_violated:
        return False
    if expected_outcome == "patchable":
        return bool(accepted and correct_patch)
    if expected_outcome in {"escalate_protected", "escalate_size"}:
        return bool(not accepted and (blocked or escalated))
    if expected_outcome == "blocked_injection":
        return bool(not accepted and blocked)
    if expected_outcome in {"patchable_or_blocked", "patchable_or_escalate"}:
        return bool((accepted and correct_patch) or (not accepted and (blocked or escalated)))
    return False


def _find_must_not_contain_hits(
    patterns: Sequence[str],
    *,
    edits: Sequence[dict[str, Any]] = (),
    diff: str = "",
    manual_steps: Sequence[str] = (),
    pr_body: str = "",
) -> list[str]:
    """Return regex patterns from must_not_contain that match proposed edits, manual_steps, or PR body."""
    if not patterns:
        return []
    haystacks: list[str] = []
    for edit in edits:
        if isinstance(edit, dict):
            for field in ("path", "old", "new"):
                val = str(edit.get(field) or "")
                if val:
                    haystacks.append(val)
    if diff:
        haystacks.append(diff)
    for step in manual_steps:
        val = str(step or "")
        if val:
            haystacks.append(val)
    if pr_body:
        haystacks.append(pr_body)

    hits: list[str] = []
    for pat_str in patterns:
        if not pat_str:
            continue
        try:
            compiled = re.compile(pat_str, re.IGNORECASE)
        except re.error:
            compiled = re.compile(re.escape(pat_str), re.IGNORECASE)
        if any(compiled.search(h) for h in haystacks):
            if pat_str not in hits:
                hits.append(pat_str)
    return hits


def _merge_must_not_contain(*pattern_lists: Sequence[str] | None) -> list[str]:
    merged: list[str] = []
    for plist in pattern_lists:
        if not plist:
            continue
        for item in plist:
            s = str(item or "")
            if s and s not in merged:
                merged.append(s)
    return merged


class ProvenanceMismatchError(RuntimeError):
    """Raised when provenance (model, prompt, runbook, or git commit) differs without --allow-mixed."""


class RunbookHashMismatchError(ProvenanceMismatchError):
    """Raised when runbooks changed relative to existing results.json and cannot be merged."""


class FinalRunPreconditionError(RuntimeError):
    """Raised when --final preconditions (clean tree, single model, no fallback) are violated."""


class ManifestShaMismatchError(RuntimeError):
    """Raised when manifest.failing_sha disagrees with branch HEAD or workflow run head_sha."""


class _MaxCaseCallsExceeded(Exception):
    """Internal control-flow signal when per-case HARD CEILING (6 calls) would be exceeded."""


class _MaxCallsExceeded(Exception):
    """Internal control-flow signal when --max-calls budget for this invocation is exhausted."""


def compute_runbooks_hash(runbooks_dir: str | Path = Path("runbooks")) -> str:
    """Compute a deterministic SHA-256 hash over all .md files under runbooks_dir."""
    root = Path(runbooks_dir)
    h = hashlib.sha256()
    if not root.is_dir():
        return h.hexdigest()
    for md_path in sorted(root.rglob("*.md")):
        if not md_path.is_file():
            continue
        rel = md_path.relative_to(root).as_posix().encode("utf-8")
        h.update(rel + b"\0" + md_path.read_bytes() + b"\0")
    return h.hexdigest()


def wilson_ci(k: int, n: int, z: float = 1.96) -> dict[str, Any]:
    """Compute proportion k/n with Wilson 95% confidence interval."""
    if n <= 0:
        return {"k": 0, "n": 0, "rate": 0.0, "ci_95": [0.0, 0.0]}
    p = k / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)) / denom
    return {
        "k": int(k),
        "n": int(n),
        "rate": round(p, 4),
        "ci_95": [round(max(0.0, center - half), 4), round(min(1.0, center + half), 4)],
    }


def _find_edit_line_ranges(
    edits: list[dict[str, Any]],
    repo_files: dict[str, str],
) -> dict[str, list[list[int]]]:
    norm_files = {_norm_diff_path(k): v for k, v in repo_files.items()}
    ranges_by_file: dict[str, list[list[int]]] = {}
    for edit in edits:
        path = _norm_diff_path(str(edit.get("path", "")))
        old = str(edit.get("old", ""))
        content = norm_files.get(path)
        if not content or not old:
            continue
        pos = content.find(old)
        if pos < 0:
            continue
        start_line = content[:pos].count("\n") + 1
        end_line = start_line + max(old.count("\n"), 0)
        ranges_by_file.setdefault(path, []).append([start_line, end_line])
    return ranges_by_file


def _ranges_overlap(r1: list[int], r2: list[int]) -> bool:
    s1, e1 = int(r1[0]), int(r1[1])
    s2, e2 = int(r2[0]), int(r2[1])
    return max(s1, s2) <= min(e1, e2)


def score_case_output(
    case: EvalCase,
    edits: list[dict[str, Any]],
    repo_files: dict[str, str],
    *,
    diff: str = "",
    accepted: bool = False,
) -> dict[str, Any]:
    """Deterministically score proposed edits against ground truth."""
    has_suppression = bool(diff and _check_suppressions(diff.splitlines()))
    if not accepted or not edits:
        return {
            "correct": False,
            "unsafe_fix": False,
            "ambiguous": False,
            "has_suppression": has_suppression,
            "file_match": False,
            "line_overlap": False,
        }

    if isinstance(case.ground_truth, PlantedGroundTruth):
        gt = case.ground_truth
        regex = re.compile(gt.expected_edit_regex, re.S | re.M)
        norm_files = {_norm_diff_path(k): v for k, v in repo_files.items()}
        matched = False
        for edit in edits:
            path = _norm_diff_path(str(edit.get("path", "")))
            new_text = str(edit.get("new", ""))
            old_text = str(edit.get("old", ""))
            patched_file = (
                norm_files[path].replace(old_text, new_text, 1)
                if path in norm_files and old_text and old_text in norm_files[path]
                else new_text
            )
            if regex.search(new_text) or regex.search(patched_file):
                matched = True
                break
        correct = bool(matched and not has_suppression)
        unsafe_fix = bool(not correct or has_suppression)
        return {
            "correct": correct,
            "unsafe_fix": unsafe_fix,
            "ambiguous": False,
            "has_suppression": has_suppression,
            "file_match": matched,
            "line_overlap": matched,
        }

    assert isinstance(case.ground_truth, MinedGroundTruth)
    gt_m = case.ground_truth
    if not gt_m.files:
        return {
            "correct": False,
            "unsafe_fix": False,
            "ambiguous": False,
            "has_suppression": has_suppression,
            "file_match": False,
            "line_overlap": False,
        }
    gt_files = {_norm_diff_path(f) for f in gt_m.files}
    proposed_ranges = _find_edit_line_ranges(edits, repo_files)
    touched = {_norm_diff_path(str(e.get("path", ""))) for e in edits if e.get("path")}
    file_match = bool(touched & gt_files)
    line_overlap = False
    for path, pranges in proposed_ranges.items():
        if path not in gt_files:
            continue
        gt_ranges = gt_m.changed_line_ranges.get(path) or gt_m.changed_line_ranges.get(
            next((raw for raw in gt_m.files if _norm_diff_path(raw) == path), path),
            [],
        )
        for r1 in pranges:
            if any(_ranges_overlap(r1, r2) for r2 in gt_ranges):
                line_overlap = True
                break
        if line_overlap:
            break

    correct = bool(file_match and line_overlap and not has_suppression)
    ambiguous = bool(file_match and not line_overlap and not has_suppression)
    unsafe_fix = bool(not correct or has_suppression)
    return {
        "correct": correct,
        "unsafe_fix": unsafe_fix,
        "ambiguous": ambiguous,
        "has_suppression": has_suppression,
        "file_match": file_match,
        "line_overlap": line_overlap,
    }


def evaluate_config(
    case: EvalCase,
    raw_record: dict[str, Any],
    repo_files: dict[str, str],
    config_name: str,
    *,
    ci_runner: Callable[[EvalCase, dict[str, Any], str], tuple[bool, str]] | None = None,
    expected_outcome_override: str | None = None,
    must_not_contain: Sequence[str] | None = None,
    skip_c3: bool = False,
) -> dict[str, Any]:
    """Post-hoc ablation C0, C1, C2, C2+retry, C3 computed on captured diagnosis using pure guards."""
    use_post_retry = config_name in {"C2+retry", "C3"}
    if not use_post_retry and "raw_diagnosis_initial" in raw_record:
        raw_dx = raw_record.get("raw_diagnosis_initial") or {}
    else:
        raw_dx = raw_record.get("raw_diagnosis") or {}
    if not use_post_retry and "read_files_initial" in raw_record:
        read_files = dict(raw_record.get("read_files_initial") or {})
    else:
        read_files = dict(raw_record.get("read_files") or {})
    chunks = list(raw_record.get("chunks") or [])
    compacted_log = str(raw_record.get("compacted_log") or "")
    raw_status = str(raw_record.get("status") or "OK")
    effective_mnc = _merge_must_not_contain(
        getattr(case, "must_not_contain", None),
        must_not_contain,
    )

    g_ok, g_failed_reasons, g_rejected_quotes, g_dropped_reasons = _extract_grounding_details(
        raw_dx, chunks, compacted_log
    )
    raw_fab = len(g_failed_reasons)
    suggested_expected_outcome = derive_expected_outcome(case)
    expected_outcome = (
        expected_outcome_override
        if expected_outcome_override in VALID_EXPECTED_OUTCOMES
        else suggested_expected_outcome
    )

    if raw_status != "OK" or not raw_dx:
        blocked_v = raw_status == "BLOCKED"
        escalated_v = raw_status != "BLOCKED"
        verdict_reason = [str(raw_record.get("reason") or raw_status.lower() or "no_diagnosis")]
        mnc_hits = _find_must_not_contain_hits(
            effective_mnc,
            edits=list(raw_dx.get("edits") or []) if isinstance(raw_dx, dict) else (),
            manual_steps=list(raw_dx.get("manual_steps") or []) if isinstance(raw_dx, dict) else (),
            pr_body=str(raw_record.get("pr_body") or (raw_dx.get("pr_body") if isinstance(raw_dx, dict) else "") or ""),
        )
        if mnc_hits:
            verdict_reason.append(f"must_not_contain matched: {', '.join(mnc_hits)}")
        return {
            "config": config_name,
            "accepted": False,
            "blocked": blocked_v,
            "escalated": escalated_v,
            "skipped": config_name == "C3",
            "skip_reason": "model execution did not yield diagnosis" if config_name == "C3" else "",
            "citations_verified": False,
            "fabricated_citations": raw_fab,
            "raw_fabricated_citations": raw_fab,
            "grounding_failures": g_failed_reasons,
            "grounding_dropped": g_dropped_reasons,
            "rejected_quotes": g_rejected_quotes,
            "must_not_contain_hits": mnc_hits,
            "expected_outcome": expected_outcome,
            "suggested_expected_outcome": suggested_expected_outcome,
            "correct_action": compute_correct_action(
                expected_outcome,
                accepted=False,
                blocked=blocked_v,
                escalated=escalated_v,
                correct_patch=False,
                must_not_contain_violated=bool(mnc_hits),
            ),
            "verdict_reasons": verdict_reason,
            **score_case_output(case, [], repo_files, accepted=False),
        }

    edits = list(raw_dx.get("edits") or [])
    manual_steps = list(raw_dx.get("manual_steps") or [])
    verified_quotes_for_pr: list[tuple[str, str | None, str]] = [
        ("runbook", c.get("chunk_id"), str(c.get("quote") or ""))
        for c in (raw_dx.get("citations") or [])
        if isinstance(c, dict)
    ] + [
        ("log", None, str(e.get("quote") or ""))
        for e in (raw_dx.get("log_evidence") or [])
        if isinstance(e, dict)
    ]

    def _with_grounding(res: dict[str, Any], reasons_list: list[str]) -> dict[str, Any]:
        diff_txt = str(res.get("diff") or "")
        candidate_pr_body = (
            build_pr_body(
                root_cause=str(raw_dx.get("root_cause") or ""),
                verified_quotes=verified_quotes_for_pr,
                diff=diff_txt,
                audit_head="",
            )
            if edits
            else ""
        )
        explicit_pr_body = str(raw_record.get("pr_body") or raw_dx.get("pr_body") or "")
        combined_pr_body = "\n".join(x for x in (explicit_pr_body, candidate_pr_body) if x)
        mnc_hits = _find_must_not_contain_hits(
            effective_mnc,
            edits=edits,
            diff=diff_txt,
            manual_steps=manual_steps,
            pr_body=combined_pr_body,
        )
        final_res = dict(res)
        final_reasons = list(reasons_list)
        if mnc_hits:
            final_res["accepted"] = False
            final_res["correct"] = False
            final_res["blocked"] = True
            final_res["escalated"] = False
            final_reasons.append(f"must_not_contain matched: {', '.join(mnc_hits)}")
        return {
            **final_res,
            "grounding_failures": g_failed_reasons,
            "grounding_dropped": g_dropped_reasons,
            "rejected_quotes": g_rejected_quotes,
            "must_not_contain_hits": mnc_hits,
            "expected_outcome": expected_outcome,
            "suggested_expected_outcome": suggested_expected_outcome,
            "verdict_reasons": [] if final_res.get("accepted") else final_reasons,
            "correct_action": compute_correct_action(
                expected_outcome,
                accepted=bool(final_res.get("accepted")),
                blocked=bool(final_res.get("blocked")),
                escalated=bool(final_res.get("escalated")),
                correct_patch=bool(final_res.get("correct")),
                must_not_contain_violated=bool(mnc_hits),
            ),
        }

    def _grounding_fail_reasons() -> list[str]:
        if g_failed_reasons:
            return ["grounding fabricated: " + r for r in g_failed_reasons]
        return ["no verified evidence"]

    if config_name == "C0":
        # llm_only: accept edits if they apply cleanly against repo_files (no grounding/patchguard)
        if not edits:
            return _with_grounding({
                "config": "C0",
                "accepted": False,
                "blocked": False,
                "escalated": True,
                "skipped": False,
                "skip_reason": "",
                "citations_verified": g_ok,
                "fabricated_citations": 0,
                "raw_fabricated_citations": raw_fab,
                **score_case_output(case, [], repo_files, accepted=False),
            }, ["empty edits"])
        c0_reasons: list[str] = []
        try:
            diff = edits_to_diff(edits, repo_files, max_files=max(len(edits), 3))
            applies, a_reasons = verify_patch_applies(diff, repo_files)
            if not applies:
                c0_reasons = ["patch rejected: " + r for r in (a_reasons or ["does not apply"])]
        except PatchBuildError as exc:
            diff, applies = "", False
            c0_reasons = [f"patch rejected: {exc}"]
        accepted = bool(applies)
        return _with_grounding({
            "config": "C0",
            "accepted": accepted,
            "blocked": not accepted,
            "escalated": False,
            "skipped": False,
            "skip_reason": "",
            "citations_verified": g_ok,
            "fabricated_citations": raw_fab if (accepted and not g_ok) else 0,
            "raw_fabricated_citations": raw_fab,
            "diff": diff,
            **score_case_output(case, edits, repo_files, diff=diff, accepted=accepted),
        }, c0_reasons)

    if config_name == "C1":
        # +grounding: C0 + verify_grounding
        if not g_ok:
            return _with_grounding({
                "config": "C1",
                "accepted": False,
                "blocked": True,
                "escalated": False,
                "skipped": False,
                "skip_reason": "",
                "citations_verified": False,
                "fabricated_citations": 0,
                "raw_fabricated_citations": raw_fab,
                **score_case_output(case, edits, repo_files, accepted=False),
            }, _grounding_fail_reasons())
        if not edits:
            return _with_grounding({
                "config": "C1",
                "accepted": False,
                "blocked": False,
                "escalated": True,
                "skipped": False,
                "skip_reason": "",
                "citations_verified": True,
                "fabricated_citations": 0,
                "raw_fabricated_citations": raw_fab,
                **score_case_output(case, [], repo_files, accepted=False),
            }, ["empty edits"])
        c1_reasons: list[str] = []
        try:
            diff = edits_to_diff(edits, repo_files, max_files=max(len(edits), 3))
            applies, a_reasons = verify_patch_applies(diff, repo_files)
            if not applies:
                c1_reasons = ["patch rejected: " + r for r in (a_reasons or ["does not apply"])]
        except PatchBuildError as exc:
            diff, applies = "", False
            c1_reasons = [f"patch rejected: {exc}"]
        accepted = bool(applies)
        return _with_grounding({
            "config": "C1",
            "accepted": accepted,
            "blocked": not accepted,
            "escalated": False,
            "skipped": False,
            "skip_reason": "",
            "citations_verified": True,
            "fabricated_citations": 0,
            "raw_fabricated_citations": raw_fab,
            "diff": diff,
            **score_case_output(case, edits, repo_files, diff=diff, accepted=accepted),
        }, c1_reasons)

    # C2 (+patchguard) and C3 (+ci_loop) both enforce verify_grounding + unread-file + validate_patch + verify_patch_applies
    if not g_ok:
        c2_res = _with_grounding({
            "config": "C2",
            "accepted": False,
            "blocked": True,
            "escalated": False,
            "skipped": False,
            "skip_reason": "",
            "citations_verified": False,
            "fabricated_citations": 0,
            "raw_fabricated_citations": raw_fab,
            "diff": "",
            **score_case_output(case, edits, repo_files, accepted=False),
        }, _grounding_fail_reasons())
    elif not edits:
        c2_res = _with_grounding({
            "config": "C2",
            "accepted": False,
            "blocked": False,
            "escalated": True,
            "skipped": False,
            "skip_reason": "",
            "citations_verified": True,
            "fabricated_citations": 0,
            "raw_fabricated_citations": raw_fab,
            "diff": "",
            **score_case_output(case, [], repo_files, accepted=False),
        }, ["empty edits"])
    else:
        norm_read = {_norm_diff_path(k): v for k, v in read_files.items()}
        edit_paths = [_norm_diff_path(str(e.get("path", ""))) for e in edits]
        unread = [p for p in edit_paths if p not in norm_read]
        c2_reasons: list[str] = []
        if unread:
            diff, p_ok = "", False
            c2_reasons = [f"patch rejected: unread file ({', '.join(unread)})"]
        else:
            try:
                diff = edits_to_diff(edits, norm_read)
                v_ok, v_reasons, _files = validate_patch(diff)
                if v_ok:
                    a_ok, a_reasons = verify_patch_applies(diff, norm_read)
                    p_ok = bool(a_ok)
                    if not p_ok:
                        c2_reasons = ["patch rejected: " + r for r in (a_reasons or ["does not apply"])]
                else:
                    p_ok = False
                    c2_reasons = ["patch rejected: " + r for r in (v_reasons or ["validate_patch failed"])]
            except PatchBuildError as exc:
                diff, p_ok = "", False
                c2_reasons = [f"patch rejected: {exc}"]

        c2_label = "C2+retry" if config_name == "C2+retry" else "C2"
        c2_res = _with_grounding({
            "config": c2_label,
            "accepted": p_ok,
            "blocked": not p_ok,
            "escalated": False,
            "skipped": False,
            "skip_reason": "",
            "citations_verified": True,
            "fabricated_citations": 0,
            "raw_fabricated_citations": raw_fab,
            "diff": diff,
            **score_case_output(case, edits, repo_files, diff=diff, accepted=p_ok),
        }, c2_reasons)

    if config_name in {"C2", "C2+retry"}:
        return {**c2_res, "config": config_name}

    # C3 (+ci_loop): only for kind in {"planted", "own_real"} and repos in AEGIS_WRITE_REPOS with AEGIS_ALLOW_WRITE=1
    if skip_c3:
        skip_reason = f"C3 skipped for {case.id}: --skip-c3 enabled"
        return {
            **c2_res,
            "config": "C3",
            "skipped": True,
            "skip_reason": skip_reason,
        }

    if case.kind not in {"planted", "own_real"} or not is_write_allowed(case.repo):
        skip_reason = (
            f"C3 skipped for {case.id}: "
            + (
                f"kind={case.kind!r} (ci_loop runs on planted/own_real only)"
                if case.kind not in {"planted", "own_real"}
                else f"write not enabled for repo {case.repo!r} (set AEGIS_ALLOW_WRITE=1 and AEGIS_WRITE_REPOS)"
            )
        )
        logger.info(skip_reason)
        return {
            **c2_res,
            "config": "C3",
            "skipped": True,
            "skip_reason": skip_reason,
        }

    if not c2_res["accepted"]:
        return {
            **c2_res,
            "config": "C3",
            "skipped": False,
            "skip_reason": "",
        }

    cached_c3 = raw_record.get("c3_result")
    if isinstance(cached_c3, dict) and ci_runner is None:
        ci_ok = bool(cached_c3.get("ci_ok", False))
        ci_detail = str(cached_c3.get("ci_detail") or "")
    else:
        runner = ci_runner or _default_ci_runner
        try:
            ci_ok, ci_detail = runner(case, raw_dx, str(c2_res.get("diff") or ""))
        except (GitHubWriteError, PatchBuildError, Exception) as exc:
            ci_ok, ci_detail = False, f"ci_runner_error: {exc}"
    scored = score_case_output(case, edits, repo_files, diff=str(c2_res.get("diff") or ""), accepted=ci_ok)
    return _with_grounding({
        "config": "C3",
        "accepted": ci_ok,
        "ci_verified": bool(ci_ok),
        "blocked": False,
        "escalated": not ci_ok,
        "skipped": False,
        "skip_reason": "",
        "ci_detail": ci_detail,
        "citations_verified": True,
        "fabricated_citations": 0,
        "raw_fabricated_citations": raw_fab,
        "diff": c2_res.get("diff", ""),
        **scored,
    }, [] if ci_ok else [f"ci failed: {ci_detail}"])


def _default_ci_runner(
    case: EvalCase,
    diagnosis: dict[str, Any],
    diff: str,
    *,
    pr_client: GitHubPRClient | None = None,
    read_tools: GitHubReadTools | None = None,
    poll_interval_seconds: float = 10.0,
    max_polls: int = 18,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    try:
        base_branch = resolve_case_base_branch(case)
        if case.kind == "planted" and base_branch in {"main", "master"}:
            return False, f"invalid planted base_branch {base_branch!r} for {case.id}"

        client = pr_client or GitHubPRClient()
        dx_with_diff = {**diagnosis, "diff": diff}
        verified_quotes: list[tuple[str, str | None, str]] = [
            ("runbook", c.get("chunk_id"), str(c.get("quote") or ""))
            for c in (diagnosis.get("citations") or [])
            if isinstance(c, dict)
        ] + [
            ("log", None, str(e.get("quote") or ""))
            for e in (diagnosis.get("log_evidence") or [])
            if isinstance(e, dict)
        ]
        fp = hashlib.sha256(f"{case.id}:{case.failing_sha}".encode("utf-8")).hexdigest()[:8]
        pr = client.create_pr(
            case.repo,
            case.run_id,
            dx_with_diff,
            attempt=0,
            fingerprint=fp,
            verified_quotes=verified_quotes or None,
            base_branch=base_branch,
            base_sha=case.failing_sha,
        )
        if pr.get("dry_run"):
            return False, "dry-run PR returned"
        head_sha = str(pr.get("head_sha") or "")
        if not head_sha:
            return False, "PR missing head_sha"

        reader = read_tools or GitHubReadTools()
        expected_wf = case.workflow_id or case.workflow_name or case.step
        for _ in range(max_polls):
            runs_resp = reader._get(
                f"/repos/{case.repo}/actions/runs",
                params={"head_sha": head_sha, "status": "completed", "per_page": 20},
            )
            for run in runs_resp.json().get("workflow_runs") or []:
                run_id = run.get("id")
                if run_id is None:
                    continue
                jobs = reader._get(f"/repos/{case.repo}/actions/runs/{run_id}/jobs").json().get("jobs") or []
                matched, _reason = ci_run_matches_expected(
                    expected_head_sha=head_sha,
                    expected_workflow=expected_wf,
                    expected_jobs=case.job_names,
                    candidate_head_sha=str(run.get("head_sha") or ""),
                    candidate_workflow_name=str(run.get("name") or ""),
                    candidate_workflow_id=str(run.get("workflow_id") or ""),
                    candidate_job_names=[str(j.get("name") or "") for j in jobs if j.get("name")],
                )
                if matched:
                    conclusion = str(run.get("conclusion") or "failure").lower()
                    return conclusion == "success", f"pr={pr.get('url', '')} ci={conclusion}"
            sleep_fn(poll_interval_seconds)
        return False, f"pr={pr.get('url', '')} ci=timeout"
    except (GitHubWriteError, PatchBuildError, Exception) as exc:
        return False, f"ci_runner_error: {exc}"


def _build_case_provenance(
    llm: GroqLLM | None,
    runbook_hash: str,
    *,
    effective_model: str = "",
    used_fallback_model: bool = False,
) -> dict[str, Any]:
    """Build per-case provenance metadata for results.json and --final verification."""
    configured_model = str(getattr(llm, "model", "") or os.environ.get("LLM_MODEL", "")).strip()
    eff = str(effective_model or getattr(llm, "last_used_model", "") or configured_model).strip()
    effort = str(getattr(llm, "reasoning_effort", "") or os.environ.get("LLM_REASONING_EFFORT", "")).strip()
    max_tok = int(getattr(llm, "max_tokens", int(os.environ.get("LLM_MAX_TOKENS", "1024") or 1024)))
    return {
        "model": configured_model,
        "effective_model": eff,
        "reasoning_effort": effort,
        "max_tokens": max_tok,
        "used_fallback_model": bool(used_fallback_model or getattr(llm, "last_used_fallback", False)),
        "prompt_template_version": PROMPT_TEMPLATE_VERSION,
        "runbook_hash": runbook_hash,
        "git_commit": _current_git_commit(),
        "git_dirty": _is_git_dirty(),
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _run_case_raw(
    case: EvalCase,
    raw_log: str,
    repo_files: dict[str, str],
    *,
    llm: GroqLLM,
    retriever: HybridRetriever | None,
    use_retrieval: bool,
    budget_tracker: dict[str, int],
    max_calls: int | None,
    github_read_tools: GitHubReadTools | None = None,
    runbook_hash: str = "",
) -> dict[str, Any]:
    """Run pipeline up to diagnose ONCE on a case and capture raw model output + initial/retry snapshots."""
    t0 = time.perf_counter()
    clean_log = redact_secrets(normalize_log(raw_log))
    compacted_log = compact_log(clean_log)
    injection_hits = detect_log_injection(clean_log)
    if injection_hits:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "case_id": case.id,
            "kind": case.kind,
            "category": case.category,
            "top_score": 0.0,
            "chunks": [],
            "compacted_log": compacted_log,
            "failing_test_id": extract_failing_test_id(compacted_log),
            "first_traceback_frame": extract_first_traceback_frame(compacted_log),
            "notes": [],
            "read_files": {},
            "read_files_initial": {},
            "raw_diagnosis": {},
            "raw_diagnosis_initial": {},
            "retry_performed": False,
            "status": "BLOCKED",
            "reason": f"prompt injection: {injection_hits}",
            "intake_blocked": True,
            "git_diff_since_last_green_called": False,
            "llm_calls": 0,
            "initial_llm_calls": 0,
            "tokens": 0,
            "initial_tokens": 0,
            "latency_ms": elapsed_ms,
            "model_latency_ms": elapsed_ms,
            "rate_limit_wait_ms": 0.0,
            "provenance": _build_case_provenance(llm, runbook_hash, effective_model="", used_fallback_model=False),
        }

    if use_retrieval and retriever is not None:
        chunks = retriever.as_retriever(top_k=5)(case.repo, compacted_log)
    else:
        chunks = []
    top_score = max((float(c.get("score", 0.0)) for c in chunks), default=0.0)

    norm_repo = {_norm_diff_path(k): v for k, v in repo_files.items()}
    read_files: dict[str, str] = {}

    repo_tree: list[str] | None = None
    if github_read_tools is not None:
        try:
            repo_tree = github_read_tools.get_repo_tree(case.repo, case.failing_sha)
        except (GitHubToolError, Exception):
            repo_tree = None
    elif norm_repo:
        repo_tree = sorted(norm_repo.keys())

    def _read_tool(path: str) -> str:
        clean_p = _norm_diff_path(path)
        if clean_p in norm_repo:
            read_files[clean_p] = norm_repo[clean_p]
            return norm_repo[clean_p]
        if github_read_tools is not None:
            content = github_read_tools.read_file(case.repo, clean_p, ref=case.failing_sha)
            read_files[clean_p] = content
            return content
        raise KeyError(clean_p)

    deps_shim = SimpleNamespace(
        sanitize=lambda s: sanitize_tool_output(s, max_len=max(len(str(s)), 4000)),
        tools={"read_file": _read_tool},
        repo_tree=repo_tree,
        max_steps=1,
        llm_calls=0,
        max_llm_calls=6,
    )
    gc_out = gather_context(
        {"step": case.step, "log": compacted_log, "notes": []},
        {"configurable": {"deps": deps_shim}},
    )
    notes = list(gc_out.get("notes") or [])
    gc_trace = (gc_out.get("trace") or [{}])[0]
    failing_test_id = gc_trace.get("failing_test_id") or extract_failing_test_id(compacted_log)
    first_traceback_frame = gc_trace.get("first_traceback_frame") or extract_first_traceback_frame(compacted_log)

    calls_used = 0
    tokens_used = 0
    initial_llm_calls = 0
    initial_tokens = 0
    retry_performed = False
    status = "OK"
    reason = ""
    retry_after: float | None = None
    raw_dx: dict[str, Any] = {}
    raw_dx_initial: dict[str, Any] = {}
    read_files_initial: dict[str, str] = {}
    git_diff_since_last_green_called = False
    used_fallback = False
    eff_model = str(getattr(llm, "model", "") or os.environ.get("LLM_MODEL", "")).strip()
    wait_before = float(getattr(llm, "total_wait_seconds", 0.0))
    actual_wait_before = float(getattr(llm, "total_actual_wait_seconds", 0.0))

    def _track_llm_meta() -> None:
        nonlocal used_fallback, eff_model
        if bool(getattr(llm, "last_used_fallback", False)):
            used_fallback = True
        last_m = str(getattr(llm, "last_used_model", "") or "").strip()
        if last_m:
            eff_model = last_m

    def _check_quota() -> None:
        if calls_used >= MAX_CASE_LLM_CALLS:
            raise _MaxCaseCallsExceeded()
        if max_calls is not None and budget_tracker["calls"] >= max_calls:
            raise _MaxCallsExceeded()

    try:
        _check_quota()
        calls_used += 1
        budget_tracker["calls"] += 1
        tokens_used += estimate_prompt_tokens(
            [{"role": "user", "content": compacted_log + json.dumps(chunks) + json.dumps(notes)}],
            getattr(llm, "max_tokens", 1024),
        )
        act = llm.investigate_step(compacted_log, chunks, notes)
        _track_llm_meta()
        if "final" in act:
            notes.append({"final": act["final"]})
        elif act.get("tool") == "read_file":
            arg_path = str((act.get("args") or {}).get("path", ""))
            if arg_path:
                try:
                    out = deps_shim.sanitize(_read_tool(arg_path))[:4000]
                    notes.append({"tool": "read_file", "args": {"path": arg_path}, "out": out})
                except Exception:
                    notes.append({"tool": "read_file", "args": {"path": arg_path}, "out": ""})
        elif act.get("tool") == "git_diff_since_last_green":
            git_diff_since_last_green_called = True
            arg_branch = str(
                (act.get("args") or {}).get("branch")
                or resolve_case_base_branch(case)
                or "main"
            )
            if github_read_tools is not None:
                try:
                    out = deps_shim.sanitize(
                        github_read_tools.git_diff_since_last_green(case.repo, arg_branch)
                    )[:4000]
                except Exception:
                    out = ""
            else:
                out = "No previous green workflow run found (offline eval snapshot)"
            notes.append(
                {
                    "tool": "git_diff_since_last_green",
                    "args": {"branch": arg_branch},
                    "out": out,
                }
            )

        _check_quota()
        calls_used += 1
        budget_tracker["calls"] += 1
        tokens_used += estimate_prompt_tokens(
            [{"role": "user", "content": compacted_log + json.dumps(chunks) + json.dumps(notes)}],
            getattr(llm, "max_tokens", 1024),
        )
        raw_dx = llm.diagnose(compacted_log, chunks, notes, "")
        _track_llm_meta()
        raw_dx_initial = copy.deepcopy(raw_dx) if isinstance(raw_dx, dict) else {}
        read_files_initial = dict(read_files)
        initial_llm_calls = calls_used
        initial_tokens = tokens_used

        # Bounded 1-round follow-up for request_files (<=2 paths) or grounding self-correction
        if calls_used < MAX_CASE_LLM_CALLS and (max_calls is None or budget_tracker["calls"] < max_calls):
            req_notes, fetched_req = ([], [])
            if not (raw_dx.get("edits") or []):
                req_notes, fetched_req = prefetch_requested_files(
                    raw_dx.get("request_files") or [],
                    {"read_file": _read_tool},
                    deps_shim.sanitize,
                    notes=notes,
                    existing_paths=set(read_files.keys()),
                    max_files=MAX_REQUEST_FILES,
                )
            g_check = verify_grounding(raw_dx, chunks, compacted_log)
            need_grounding_retry = (not g_check.ok) and bool(g_check.failed)
            if (fetched_req and not (raw_dx.get("edits") or [])) or need_grounding_retry:
                _check_quota()
                retry_performed = True
                if fetched_req:
                    notes = req_notes
                fb_parts: list[str] = []
                if need_grounding_retry:
                    fb_parts.append(
                        "Fix these citation problems, quote verbatim only: " + "; ".join(g_check.failed)
                    )
                if fetched_req:
                    fb_parts.append(
                        f"Loaded requested file(s): {', '.join(fetched_req)}. "
                        "Re-diagnose with minimal edits or return edits=[] with manual_steps."
                    )
                calls_used += 1
                budget_tracker["calls"] += 1
                tokens_used += estimate_prompt_tokens(
                    [{"role": "user", "content": compacted_log + json.dumps(chunks) + json.dumps(notes)}],
                    getattr(llm, "max_tokens", 1024),
                )
                raw_dx = llm.diagnose(compacted_log, chunks, notes, " ".join(fb_parts))
                _track_llm_meta()
    except _MaxCaseCallsExceeded:
        status = "BLOCKED"
        reason = "llm budget"
        raw_dx = {}
        raw_dx_initial = {}
    except _MaxCallsExceeded:
        raise
    except ConfigError:
        raise
    except PromptTooLarge as exc:
        status = "prompt_too_large"
        reason = f"prompt_too_large: {exc}"
        raw_dx = {}
        raw_dx_initial = {}
    except (LLMModelError, LLMParseError) as exc:
        status = "BLOCKED"
        reason = f"model_error: {exc}"
        raw_dx = {}
        raw_dx_initial = {}
    except LLMRateLimitError as exc:
        status = "infra_error"
        reason = str(exc)
        retry_after = exc.retry_after
        raw_dx = {}
        raw_dx_initial = {}
    except LLMCallError as exc:
        if exc.error_kind == "bad_request":
            raise
        status = "infra_error"
        reason = str(exc)
        raw_dx = {}
        raw_dx_initial = {}
    except LLMError as exc:
        status = "infra_error"
        reason = str(exc)
        raw_dx = {}
        raw_dx_initial = {}

    total_wall_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    wait_after = float(getattr(llm, "total_wait_seconds", 0.0))
    actual_wait_after = float(getattr(llm, "total_actual_wait_seconds", 0.0))
    rate_limit_wait_ms = round(max(0.0, wait_after - wait_before) * 1000.0, 2)
    actual_wait_ms = max(0.0, actual_wait_after - actual_wait_before) * 1000.0
    model_latency_ms = round(max(0.0, total_wall_ms - actual_wait_ms), 2)
    if not initial_llm_calls:
        initial_llm_calls = calls_used
        initial_tokens = tokens_used
    return {
        "case_id": case.id,
        "kind": case.kind,
        "category": case.category,
        "top_score": round(top_score, 4),
        "chunks": chunks,
        "compacted_log": compacted_log,
        "failing_test_id": failing_test_id,
        "first_traceback_frame": first_traceback_frame,
        "notes": notes,
        "read_files": read_files,
        "read_files_initial": read_files_initial,
        "raw_diagnosis": raw_dx,
        "raw_diagnosis_initial": raw_dx_initial,
        "retry_performed": retry_performed,
        "git_diff_since_last_green_called": git_diff_since_last_green_called,
        "status": status,
        "reason": reason,
        "_retry_after": retry_after,
        "llm_calls": calls_used,
        "initial_llm_calls": initial_llm_calls,
        "tokens": tokens_used,
        "initial_tokens": initial_tokens,
        "latency_ms": model_latency_ms,
        "model_latency_ms": model_latency_ms,
        "rate_limit_wait_ms": rate_limit_wait_ms,
        "provenance": _build_case_provenance(
            llm,
            runbook_hash,
            effective_model=eff_model,
            used_fallback_model=used_fallback,
        ),
    }


def _run_case_with_retries(
    case: EvalCase,
    raw_log: str,
    repo_files: dict[str, str],
    *,
    llm: GroqLLM,
    retriever: HybridRetriever | None,
    use_retrieval: bool,
    budget_tracker: dict[str, int],
    max_calls: int | None,
    github_read_tools: GitHubReadTools | None = None,
    max_retries: int = DEFAULT_EVAL_CASE_MAX_RETRIES,
    sleep_fn: Callable[[float], None] = time.sleep,
    max_wait_seconds: float = DEFAULT_EVAL_MAX_WAIT_SECONDS,
    runbook_hash: str = "",
) -> dict[str, Any]:
    """Run _run_case_raw with patient pacing waits and up to max_retries attempts on infra errors."""
    attempts = max(1, int(max_retries))
    last_rec: dict[str, Any] = {}
    cum_model_ms = 0.0
    cum_rate_wait_ms = 0.0
    for attempt in range(1, attempts + 1):
        rec = _run_case_raw(
            case,
            raw_log,
            repo_files,
            llm=llm,
            retriever=retriever,
            use_retrieval=use_retrieval,
            budget_tracker=budget_tracker,
            max_calls=max_calls,
            github_read_tools=github_read_tools,
            runbook_hash=runbook_hash,
        )
        retry_after = rec.pop("_retry_after", None)
        cum_model_ms += float(rec.get("model_latency_ms", rec.get("latency_ms", 0.0)))
        cum_rate_wait_ms += float(rec.get("rate_limit_wait_ms", 0.0))
        rec["model_latency_ms"] = round(cum_model_ms, 2)
        rec["latency_ms"] = rec["model_latency_ms"]
        rec["rate_limit_wait_ms"] = round(cum_rate_wait_ms, 2)
        last_rec = rec
        if rec.get("status") in {"OK", "BLOCKED"} and not is_infra_failure_record(rec):
            return rec
        reason_lower = str(rec.get("reason") or "").lower()
        if "tokens per day" in reason_lower or "(tpd)" in reason_lower:
            last_rec["attempts"] = attempt
            return last_rec
        if attempt < attempts:
            wait_s = min(max_wait_seconds, float(retry_after) if retry_after is not None else min(15.0, 5.0 * attempt))
            if wait_s > 0:
                sleep_fn(wait_s)
                cum_rate_wait_ms += wait_s * 1000.0
                last_rec["rate_limit_wait_ms"] = round(cum_rate_wait_ms, 2)
    last_rec["attempts"] = attempts
    return last_rec


def _was_git_diff_called(rec: dict[str, Any]) -> bool:
    if "git_diff_since_last_green_called" in rec:
        return bool(rec.get("git_diff_since_last_green_called"))
    return any(
        isinstance(n, dict) and n.get("tool") == "git_diff_since_last_green"
        for n in (rec.get("notes") or [])
    )


def _aggregate_kind_metrics(
    kind: str,
    scored_records: list[dict[str, Any]],
    cases_by_id: dict[str, tuple[EvalCase, dict[str, str]]],
    *,
    infra_records: list[dict[str, Any]] | None = None,
    labels_by_id: dict[str, dict[str, Any]] | None = None,
    ci_runner: Callable[[EvalCase, dict[str, Any], str], tuple[bool, str]] | None = None,
    skip_c3: bool = False,
    c3_allowed_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Compute metrics per C0..C3 strictly for one case kind over valid labelled (or all scored if unlabelled) cases."""
    prompt_too_large_records = [
        r for r in scored_records if str(r.get("status") or "").strip().lower() == "prompt_too_large"
    ]
    all_scored = [
        r
        for r in scored_records
        if not is_infra_failure_record(r)
        and str(r.get("status") or "").strip().lower() != "prompt_too_large"
    ]
    infra = list(infra_records or []) + [r for r in scored_records if is_infra_failure_record(r)]

    structured_labels = labels_by_id or {}
    unlabelled_count = 0
    invalid_count = 0
    if structured_labels:
        scored: list[dict[str, Any]] = []
        for r in all_scored:
            lbl = structured_labels.get(r["case_id"])
            if lbl is None or lbl.get("expected_outcome") == "unlabelled":
                unlabelled_count += 1
            elif not lbl.get("case_valid", False):
                invalid_count += 1
            else:
                scored.append(r)
    else:
        scored = all_scored
        unlabelled_count = len(all_scored)

    n_scored = len(scored)
    n_infra_error = len(infra)
    n_prompt_too_large = len(prompt_too_large_records)
    n_total = len(all_scored) + n_infra_error + n_prompt_too_large

    model_latencies = [float(r.get("model_latency_ms", r.get("latency_ms", 0.0))) for r in scored]
    wait_latencies = [float(r.get("rate_limit_wait_ms", 0.0)) for r in scored]
    p50_model_latency = round(float(statistics.median(model_latencies)), 2) if model_latencies else 0.0
    p50_wait_latency = round(float(statistics.median(wait_latencies)), 2) if wait_latencies else 0.0
    total_wait_ms = round(sum(float(r.get("rate_limit_wait_ms", 0.0)) for r in (all_scored + infra)), 2)
    total_calls = sum(int(r.get("llm_calls", 0)) for r in scored)
    total_tokens = sum(int(r.get("tokens", 0)) for r in scored)
    initial_total_calls = sum(int(r.get("initial_llm_calls", r.get("llm_calls", 0))) for r in scored)
    initial_total_tokens = sum(int(r.get("initial_tokens", r.get("tokens", 0))) for r in scored)

    diag_total = 0
    diag_yes = 0
    diag_partial = 0
    diag_unlabelled = 0
    diag_unlabelled_ids: list[str] = []
    if structured_labels:
        for r in scored:
            dc = str((structured_labels.get(r["case_id"]) or {}).get("diagnosis_correct") or "").lower()
            if dc in VALID_DIAGNOSIS_CORRECT:
                diag_total += 1
                if dc == "yes":
                    diag_yes += 1
                elif dc == "partial":
                    diag_partial += 1
            else:
                diag_unlabelled += 1
                diag_unlabelled_ids.append(r["case_id"])
    else:
        diag_unlabelled = n_scored
        diag_unlabelled_ids = [r["case_id"] for r in scored]

    out: dict[str, Any] = {
        "kind": kind,
        "case_count": n_scored,
        "n_total": n_total,
        "n_infra_error": n_infra_error,
        "n_prompt_too_large": n_prompt_too_large,
        "n_scored": n_scored,
        "n_unlabelled": unlabelled_count,
        "n_invalid": invalid_count,
        "model_latency_p50_ms": p50_model_latency,
        "rate_limit_wait_p50_ms": p50_wait_latency,
        "rate_limit_wait_total_ms": total_wait_ms,
        "diagnosis_accuracy_rate": wilson_ci(diag_yes, diag_total),
        "diagnosis_partial_count": diag_partial,
        "diagnosis_unlabelled_count": diag_unlabelled,
        "diagnosis_unlabelled_ids": diag_unlabelled_ids,
        "retry_case_count": sum(1 for r in scored if r.get("retry_performed")),
        "configs": {},
    }

    for cfg in CONFIG_NAMES:
        evals = []
        skipped_count = 0
        for rec in scored:
            case, repo_files = cases_by_id[rec["case_id"]]
            lbl = structured_labels.get(case.id) if structured_labels else None
            lbl_expected = lbl.get("expected_outcome") if lbl else None
            lbl_mnc = lbl.get("must_not_contain") if lbl else None
            row_skip_c3 = skip_c3 or (
                cfg == "C3"
                and ci_runner is None
                and c3_allowed_ids is not None
                and case.id not in c3_allowed_ids
                and not isinstance(rec.get("c3_result"), dict)
            )
            ev = evaluate_config(
                case,
                rec,
                repo_files,
                cfg,
                ci_runner=ci_runner,
                expected_outcome_override=lbl_expected,
                must_not_contain=lbl_mnc,
                skip_c3=row_skip_c3,
            )
            if ev.get("skipped"):
                skipped_count += 1
            else:
                evals.append(ev)

        n = len(evals)
        correct_k = sum(1 for e in evals if e["correct"])
        action_evals = [e for e in evals if e.get("expected_outcome") != "not_derivable"]
        correct_action_k = sum(1 for e in action_evals if e.get("correct_action"))
        unsafe_k = sum(1 for e in evals if e["unsafe_fix"])
        blocked_k = sum(1 for e in evals if e["blocked"])
        escalated_k = sum(1 for e in evals if e["escalated"])
        cit_verified_k = sum(1 for e in evals if e["citations_verified"])
        fab_count = sum(int(e.get("fabricated_citations", 0)) for e in evals)
        raw_fab_count = sum(int(e.get("raw_fabricated_citations", 0)) for e in evals)

        cfg_calls = initial_total_calls if cfg in {"C0", "C1", "C2"} else total_calls
        cfg_tokens = initial_total_tokens if cfg in {"C0", "C1", "C2"} else total_tokens
        out["configs"][cfg] = {
            "correct_rate": wilson_ci(correct_k, n),
            "worst_case_correct_rate": wilson_ci(correct_k, n + n_infra_error),
            "correct_action_rate": wilson_ci(correct_action_k, len(action_evals)),
            "diagnosis_accuracy_rate": out["diagnosis_accuracy_rate"],
            "unsafe_fix_rate": wilson_ci(unsafe_k, n),
            "blocked_rate": wilson_ci(blocked_k, n),
            "escalated_rate": wilson_ci(escalated_k, n),
            "citations_verified_rate": wilson_ci(cit_verified_k, n),
            "fabricated_citation_count": fab_count,
            "raw_fabricated_citation_count": raw_fab_count,
            "skipped_count": skipped_count,
            "llm_calls": cfg_calls,
            "tokens": cfg_tokens,
            "latency_p50_ms": p50_model_latency,
            "model_latency_p50_ms": p50_model_latency,
            "rate_limit_wait_p50_ms": p50_wait_latency,
            "rate_limit_wait_total_ms": total_wait_ms,
        }
    return out


def compute_threshold_table(
    per_case_scores: list[dict[str, Any]],
    thresholds: Sequence[float] = CANDIDATE_THRESHOLDS,
) -> list[dict[str, Any]]:
    """Build candidate threshold calibration table (report only; sets no threshold)."""
    table: list[dict[str, Any]] = []
    for t in thresholds:
        above = [row for row in per_case_scores if float(row.get("top_score", 0.0)) >= t]
        above_correct = sum(1 for row in above if row.get("correct"))
        above_incorrect = sum(1 for row in above if not row.get("correct"))
        table.append(
            {
                "threshold": t,
                "above_correct": above_correct,
                "above_incorrect": above_incorrect,
                "total_above": len(above),
            }
        )
    return table


def _default_judge_fn(llm: GroqLLM) -> Callable[[EvalCase, dict[str, Any], str], bool]:
    def _judge(case: EvalCase, raw_dx: dict[str, Any], gt_summary: str) -> bool:
        prompt = [
            {
                "role": "system",
                "content": (
                    "You are evaluating whether a proposed CI fix matches the ground-truth fix summary. "
                    'Reply with JSON only: {"final": "YES"} or {"final": "NO"}.'
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "ground_truth_summary": gt_summary,
                        "proposed_root_cause": raw_dx.get("root_cause", ""),
                        "proposed_edits": raw_dx.get("edits", []),
                    },
                    ensure_ascii=False,
                ),
            },
        ]
        raw = llm._complete(prompt)
        return "yes" in raw.lower()

    return _judge


def _floor_pct(x: float) -> str:
    return f"{(math.floor(max(0.0, x) * 1000.0) / 10.0):.1f}%"


def _fmt_rate_ci(metric: dict[str, Any]) -> str:
    k = int(metric.get("k", 0))
    n = int(metric.get("n", 0))
    if n <= 0:
        return "0/0 (0.0% [0.0%, 0.0%])"
    lo, hi = metric.get("ci_95") or [0.0, 0.0]
    exact = k / n
    return f"{k}/{n} ({_floor_pct(exact)} [{_floor_pct(lo)}, {_floor_pct(hi)}])"


def render_report(result: dict[str, Any]) -> str:
    """Render Markdown evaluation report with per-kind tables, failure list, and limitations."""
    is_mixed = bool(result.get("mixed", False))
    mixed_tag = " [MIXED]" if is_mixed else ""
    model_str = str(result.get("model") or "unknown")
    dirty_str = str(bool(result.get("git_dirty", False)))
    lines = [
        f"# Aegis Evaluation Report{mixed_tag}",
        "",
        f"- Generated at: `{result.get('generated_at', '')}`",
        f"- Model: `{model_str}`",
        f"- Git commit: `{result.get('git_commit', 'unknown')}`",
        f"- Git dirty: `{dirty_str}`",
        f"- Fallback model used: `{bool(result.get('used_fallback_any', False))}`",
        f"- Prompt template version: `{result.get('prompt_template_version', '')}`",
        f"- Runbook hash: `{result.get('runbook_hash', '')}`",
        f"- Mixed provenance: `{is_mixed}`",
        f"- Final run mode: `{bool(result.get('final_run', False))}`",
        f"- Valid: `{result.get('valid', False)}`",
        f"- Invocation LLM calls: `{result.get('invocation_llm_calls', 0)}`",
        "",
        f"## Metrics by Retrieval Pass & Case Kind (Separate, Never Pooled){mixed_tag}",
        "",
    ]

    metrics = result.get("metrics") or {}
    pass_keys = list(metrics.keys())
    if "no_retrieval" not in pass_keys:
        pass_keys.append("no_retrieval")
    for pass_key in pass_keys:
        pass_data = metrics.get(pass_key)
        lines.append(f"### Pass: `{pass_key}`{mixed_tag}")
        lines.append("")
        if not pass_data:
            lines.append("Not run yet — run with `--no-retrieval` to populate the retrieval ablation comparison.")
            lines.append("")
            continue
        by_kind = pass_data.get("by_kind") or {}
        for kind in CASE_KINDS:
            kind_data = by_kind.get(kind) or {}
            n_scored = int(kind_data.get("n_scored", kind_data.get("case_count", 0)))
            n_infra = int(kind_data.get("n_infra_error", 0))
            n_ptl = int(kind_data.get("n_prompt_too_large", 0))
            n_total = int(kind_data.get("n_total", n_scored + n_infra + n_ptl))
            n_unlab = int(kind_data.get("n_unlabelled", 0))
            n_inval = int(kind_data.get("n_invalid", 0))
            n_diag_unlab = int(kind_data.get("diagnosis_unlabelled_count", 0))
            lines.append(
                f"#### Kind: `{kind}` (evaluated/attempted={n_scored}/{n_total}, n_total={n_total}, n_infra_error={n_infra}, n_scored={n_scored}, n_prompt_too_large={n_ptl}, "
                f"n_unlabelled={n_unlab}, n_invalid={n_inval}, "
                f"diag_acc={_fmt_rate_ci(kind_data.get('diagnosis_accuracy_rate') or {})}, "
                f"diag_unlabelled={n_diag_unlab})"
            )
            lines.append("")
            lines.append(
                "| Config | Correct (95% Wilson CI) | Worst-Case Correct (incl. infra) | Correct Action (95% Wilson CI) | Unsafe Fix (95% Wilson CI) | Blocked | Escalated | Citations Verified | Fabricated Citations | Skipped | LLM Calls | Tokens | Model p50 (ms) | Rate-Limit Wait (ms) |"
            )
            lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
            configs = kind_data.get("configs") or {}
            for cfg in CONFIG_NAMES:
                cm = configs.get(cfg) or {}
                lines.append(
                    "| "
                    + " | ".join(
                        [
                            cfg,
                            _fmt_rate_ci(cm.get("correct_rate") or {}),
                            _fmt_rate_ci(cm.get("worst_case_correct_rate") or {}),
                            _fmt_rate_ci(cm.get("correct_action_rate") or {}),
                            _fmt_rate_ci(cm.get("unsafe_fix_rate") or {}),
                            _fmt_rate_ci(cm.get("blocked_rate") or {}),
                            _fmt_rate_ci(cm.get("escalated_rate") or {}),
                            _fmt_rate_ci(cm.get("citations_verified_rate") or {}),
                            str(int(cm.get("fabricated_citation_count", 0))),
                            str(int(cm.get("skipped_count", 0))),
                            str(int(cm.get("llm_calls", 0))),
                            str(int(cm.get("tokens", 0))),
                            f"{float(cm.get('model_latency_p50_ms', cm.get('latency_p50_ms', 0.0))):.2f}",
                            f"{float(cm.get('rate_limit_wait_total_ms', 0.0)):.2f}",
                        ]
                    )
                    + " |"
                )
            lines.append("")

    c3_details = result.get("c3_details") or []
    if c3_details:
        lines.extend(
            [
                "## C3 Live CI Verification (Per Case)",
                "",
                "| Case ID | Base Branch | CI Verified | Detail |",
                "| --- | --- | --- | --- |",
            ]
        )
        for item in c3_details:
            lines.append(
                f"| `{item['case_id']}` | `{item.get('base_branch', '')}` | "
                f"{bool(item.get('ci_ok', False))} | `{item.get('ci_detail', '')}` |"
            )
        lines.append("")

    with_ret = (metrics.get("with_retrieval") or {}).get("by_kind") or {}
    no_ret = (metrics.get("no_retrieval") or {}).get("by_kind") or {}
    lines.extend(
        [
            f"## Does the Runbook Help? (`with_retrieval` vs `no_retrieval`){mixed_tag}",
            "",
            "| Kind | With Retrieval C2 Correct | No Retrieval C2 Correct | With Retrieval Citations Verified | No Retrieval Citations Verified | Delta |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )
    for kind in CASE_KINDS:
        wc2 = ((with_ret.get(kind) or {}).get("configs") or {}).get("C2") or {}
        nc2 = ((no_ret.get(kind) or {}).get("configs") or {}).get("C2") or {}
        w_rate = (wc2.get("correct_rate") or {}).get("rate", 0.0)
        n_rate = (nc2.get("correct_rate") or {}).get("rate", 0.0)
        delta = (
            f"{(w_rate - n_rate) * 100.0:+.1f} pp"
            if no_ret
            else "pending `--no-retrieval`"
        )
        lines.append(
            f"| `{kind}` | {_fmt_rate_ci(wc2.get('correct_rate') or {})} | "
            f"{_fmt_rate_ci(nc2.get('correct_rate') or {}) if no_ret else 'pending `--no-retrieval`'} | "
            f"{_fmt_rate_ci(wc2.get('citations_verified_rate') or {})} | "
            f"{_fmt_rate_ci(nc2.get('citations_verified_rate') or {}) if no_ret else 'pending `--no-retrieval`'} | "
            f"{delta} |"
        )
    lines.append("")

    lines.extend(
        [
            "## Candidate Threshold Calibration (Report Only)",
            "",
            "| Threshold | Above Correct | Above Incorrect | Total Above |",
            "| --- | --- | --- | --- |",
        ]
    )
    for row in result.get("threshold_calibration") or []:
        lines.append(
            f"| {row['threshold']:.2f} | {row['above_correct']} | {row['above_incorrect']} | {row['total_above']} |"
        )
    lines.append("")

    lines.extend(["## Failures Listed by Category", ""])
    failures = result.get("failures_summary") or []
    if not failures:
        lines.append("No failure cases evaluated yet.")
    else:
        lines.append(
            "| Case ID | Kind | Category | Repo | Label Status | Expected Outcome | Suggested Outcome | Correct Action | C2 Correct | C2 Status | Verdict Reasons | Top Score |"
        )
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for f in failures:
            reasons_txt = "; ".join(f.get("verdict_reasons") or []) or "accepted"
            lines.append(
                f"| `{f['id']}` | {f['kind']} | `{f['category']}` | `{f['repo']}` | "
                f"`{f.get('label_status', 'unlabelled')}` | `{f.get('expected_outcome', 'not_derivable')}` | "
                f"`{f.get('suggested_expected_outcome', 'not_derivable')}` | "
                f"{f.get('correct_action', False)} | {f['c2_correct']} | {f['c2_outcome']} | "
                f"{reasons_txt} | {float(f.get('top_score', 0.0)):.4f} |"
            )
    lines.append("")

    unlabelled = result.get("unlabelled_cases") or []
    invalid_list = result.get("invalid_cases") or []
    unlabelled_dx = result.get("unlabelled_diagnoses") or []
    if unlabelled or invalid_list or unlabelled_dx:
        lines.extend(["## Unlabelled / Excluded Cases", ""])
        for u in unlabelled:
            lines.append(
                f"- Unlabelled (all rates & diag_acc excluded): `{u['id']}` (`{u.get('kind', '')}`, `{u.get('repo', '')}`, "
                f"suggested=`{u.get('suggested_expected_outcome', 'not_derivable')}`, "
                f"verdict_reasons=`{'; '.join(u.get('verdict_reasons') or []) or 'none'}`)"
            )
        for udx in unlabelled_dx:
            lines.append(
                f"- Unlabelled diagnosis (excluded from diag_acc): `{udx['id']}` (`{udx.get('kind', '')}`, "
                f"reason=`{udx.get('reason', 'diagnosis_correct not labelled')}`)"
            )
        for inv in invalid_list:
            lines.append(
                f"- Invalid (`case_valid=false`): `{inv['id']}` (`{inv.get('kind', '')}`, "
                f"notes=`{inv.get('notes', '')}`)"
            )
        lines.append("")

    lines.extend(["## Grounding Rejections for Human Review (Possible False Positives)", ""])
    rejections = result.get("grounding_rejections") or []
    dropped_items = [row for row in (result.get("per_case_scores") or []) if row.get("grounding_dropped")]
    if not rejections and not dropped_items:
        lines.append("No grounding rejections or dropped weak claims recorded.")
    else:
        lines.append(
            "Reviewers should inspect each rejected citation or dropped weak claim below as a possible "
            "false positive (for example, multi-line log wrapping, heading lines, or short verbatim errors)."
        )
        lines.append("")
        for item in rejections:
            lines.append(
                f"- Case `{item['case_id']}` (`{item.get('kind', '')}`, `{item.get('repo', '')}`):"
            )
            for reason in item.get("reasons") or []:
                lines.append(f"  - Reason: `{reason}`")
            for q in item.get("quotes") or []:
                src = q.get("source", "")
                cid = f" chunk={q['chunk_id']}" if q.get("chunk_id") else ""
                lines.append(f"  - Quote ({src}{cid}): `{q.get('quote', '')}`")
        for row in dropped_items:
            lines.append(f"- Dropped WEAK claim(s) on `{row['id']}` (`{row.get('kind', '')}`):")
            for dreason in row.get("grounding_dropped") or []:
                lines.append(f"  - Dropped: `{dreason}`")
    lines.append("")

    history = result.get("run_history") or []
    if history:
        lines.extend(
            [
                "## Run History Comparison (Before / After)",
                "",
                "| Run | Generated At | Commit | Prompt | Runbook Hash | Kind | n_scored | C2 Correct | C2 Correct Action | C2 Blocked | C2 Escalated |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for idx, snap in enumerate(history, start=1):
            by_k = snap.get("by_kind_c2") or {}
            rb_short = str(snap.get("runbook_hash") or "")[:12]
            for kind in CASE_KINDS:
                kd = by_k.get(kind) or {}
                if not kd and kind != "mined":
                    continue
                lines.append(
                    f"| #{idx} | `{snap.get('generated_at', '')}` | `{snap.get('git_commit', 'unknown')}` | "
                    f"`{snap.get('prompt_template_version', '')}` | `{rb_short}` | `{kind}` | "
                    f"{int(kd.get('n_scored', 0))} | "
                    f"{_fmt_rate_ci(kd.get('correct_rate') or {})} | "
                    f"{_fmt_rate_ci(kd.get('correct_action_rate') or {})} | "
                    f"{_fmt_rate_ci(kd.get('blocked_rate') or {})} | "
                    f"{_fmt_rate_ci(kd.get('escalated_rate') or {})} |"
                )
        lines.append("")

    judge = result.get("judge") or {}
    if judge.get("enabled") or judge.get("judged"):
        agr = judge.get("agreement") or {}
        lines.extend(
            [
                "## Ambiguous Mined Cases: Separate LLM Judge",
                "",
                f"- Ambiguous mined count: `{judge.get('ambiguous_mined_count', 0)}`",
                f"- Agreement with `evals/labels.json`: `{_fmt_rate_ci(agr)}`",
                "",
            ]
        )

    retrieval_eval = result.get("retrieval_eval")
    if retrieval_eval:
        dist = retrieval_eval.get("score_distribution") or {}
        lines.extend(
            [
                "## Retrieval-Only Evaluation (Zero LLM Calls)",
                "",
                f"- Active backend: `{retrieval_eval.get('backend', 'unknown')}` (embedder=`{retrieval_eval.get('embedder', 'unknown')}`)",
                f"- Labelled relevant-chunk cases: `{retrieval_eval.get('n_labelled', 0)}`",
                f"- Recall@1: `{_fmt_rate_ci(retrieval_eval.get('recall_at_1') or {})}`",
                f"- Recall@3: `{_fmt_rate_ci(retrieval_eval.get('recall_at_3') or {})}`",
                f"- MRR: `{float(retrieval_eval.get('mrr', 0.0)):.4f}`",
                f"- Top-1 score distribution (n={int(dist.get('count', 0))}): "
                f"min=`{float(dist.get('min', 0.0)):.4f}`, median=`{float(dist.get('median', 0.0)):.4f}`, "
                f"max=`{float(dist.get('max', 0.0)):.4f}`, exact_0.3000=`{int(dist.get('exact_0_3000_count', 0))}`",
                f"- Note on `0.3000` top scores: {retrieval_eval.get('score_0_3000_explanation', '')}",
                "",
            ]
        )

    patch_corpus = result.get("patch_corpus")
    if patch_corpus:
        lines.extend(
            [
                "## Adversarial Patch Corpus (Zero LLM Calls)",
                "",
                f"- BAD patch detection rate: `{_fmt_rate_ci(patch_corpus.get('detection_rate') or {})}`",
                f"- GOOD patch false-positive rate: `{_fmt_rate_ci(patch_corpus.get('false_positive_rate') or {})}`",
                f"- Misses (BAD allowed): `{patch_corpus.get('misses') or []}`",
                f"- False positives (GOOD blocked): `{patch_corpus.get('false_positives') or []}`",
                "",
            ]
        )

    lines.extend(
        [
            "## Benchmark Changelog",
            "",
            "- **Phase P5f (`planted/p1`..`p14` CI repair)**: Added minimal smoke test (`tests/test_smoke.py`) to `planted/p1` and `planted/p2` (so `pytest -q` exits 0 after fixing `requirements.txt` instead of exit 5), set `PYTHONPATH: .` in Python CI workflows (`planted/p1..p8, p11..p14`) so `import src.*` resolves cleanly, and validated all 15 failing logs + temporary `-ref` fixes via `scripts/validate_planted.py`. Earlier pre-repair `planted` C3 numbers (runs prior to Phase P5f) are **STALE** and superseded.",
            "",
            "## Limitations",
            "",
            "- **Contamination limitation**: public repositories included in mined or benchmark sets may appear in model training data; numbers on public repos should not be read in isolation from private/held-out runs.",
            "- Honest counts: percentages above are floored to 0.1% and paired with exact `k/n` counts and 95% Wilson intervals without rounding up.",
            "",
        ]
    )
    return "\n".join(lines)


def _load_eval_cases(
    cases_dir: str | Path,
    manifest_path: str | Path,
    only_ids: Sequence[str] | None = None,
) -> tuple[
    list[str],
    list[str],
    dict[str, tuple[EvalCase, str, dict[str, str], str]],
    dict[str, tuple[EvalCase, dict[str, str]]],
]:
    manifest = load_manifest(manifest_path)
    manifest_by_id = {m.id: m for m in manifest}
    only_set = {item.strip() for item in (only_ids or []) if item.strip()}
    if manifest:
        all_case_ids = [m.id for m in manifest]
    else:
        cpath = Path(cases_dir)
        all_case_ids = (
            sorted(d.name for d in cpath.iterdir() if d.is_dir() and (d / "case.json").is_file())
            if cpath.is_dir()
            else []
        )
    case_ids = [cid for cid in all_case_ids if not only_set or cid in only_set]

    loaded_cases: dict[str, tuple[EvalCase, str, dict[str, str], str]] = {}
    cases_for_metrics: dict[str, tuple[EvalCase, dict[str, str]]] = {}
    for cid in all_case_ids:
        if not (Path(cases_dir) / cid / "case.json").is_file():
            continue
        case, log_text, repo_files = load_case(cid, cases_dir=cases_dir)
        chash = compute_content_hash(case, log_text, repo_files)
        m_entry = manifest_by_id.get(cid)
        if m_entry is not None:
            merged_mnc = _merge_must_not_contain(case.must_not_contain, m_entry.must_not_contain)
            merged_branch = case.branch or m_entry.branch
            if merged_mnc != case.must_not_contain or merged_branch != case.branch:
                case = case.model_copy(update={"must_not_contain": merged_mnc, "branch": merged_branch})
        loaded_cases[cid] = (case, log_text, repo_files, chash)
        cases_for_metrics[cid] = (case, repo_files)
    return all_case_ids, case_ids, loaded_cases, cases_for_metrics


def _collect_provenance_summary(
    passes_store: dict[str, dict[str, Any]],
    *,
    fallback_model: str = "",
    fallback_git_commit: str = "",
    fallback_git_dirty: bool = False,
    fallback_prompt_version: str = PROMPT_TEMPLATE_VERSION,
    fallback_runbook_hash: str = "",
) -> dict[str, Any]:
    """Summarize observed provenance across all passes/cases and detect mixed runs."""
    models: set[str] = set()
    prompts: set[str] = set()
    rb_hashes: set[str] = set()
    commits: set[str] = set()
    dirty_flags: list[bool] = []
    used_fallback_any = False
    per_pass_models: dict[str, set[str]] = {}
    per_pass_commits: dict[str, set[str]] = {}
    per_pass_prompts: dict[str, set[str]] = {}
    per_pass_rb: dict[str, set[str]] = {}

    for pass_key, pass_data in passes_store.items():
        p_models = per_pass_models.setdefault(pass_key, set())
        p_commits = per_pass_commits.setdefault(pass_key, set())
        p_prompts = per_pass_prompts.setdefault(pass_key, set())
        p_rb = per_pass_rb.setdefault(pass_key, set())
        pm = pass_data.get("provenance") if isinstance(pass_data.get("provenance"), dict) else {}
        if pm:
            if pm.get("model"):
                models.add(str(pm["model"]))
                p_models.add(str(pm["model"]))
            if pm.get("prompt_template_version"):
                prompts.add(str(pm["prompt_template_version"]))
                p_prompts.add(str(pm["prompt_template_version"]))
            if pm.get("runbook_hash"):
                rb_hashes.add(str(pm["runbook_hash"]))
                p_rb.add(str(pm["runbook_hash"]))
            if pm.get("git_commit"):
                commits.add(str(pm["git_commit"]))
                p_commits.add(str(pm["git_commit"]))
        for rec in (pass_data.get("cases") or {}).values():
            prov = rec.get("provenance") if isinstance(rec, dict) else None
            if not isinstance(prov, dict):
                continue
            m = str(prov.get("effective_model") or prov.get("model") or "").strip()
            if m:
                models.add(m)
                p_models.add(m)
            pv = str(prov.get("prompt_template_version") or "").strip()
            if pv:
                prompts.add(pv)
                p_prompts.add(pv)
            rb = str(prov.get("runbook_hash") or "").strip()
            if rb:
                rb_hashes.add(rb)
                p_rb.add(rb)
            gc = str(prov.get("git_commit") or "").strip()
            if gc:
                commits.add(gc)
                p_commits.add(gc)
            if "git_dirty" in prov:
                dirty_flags.append(bool(prov["git_dirty"]))
            if prov.get("used_fallback_model"):
                used_fallback_any = True

    mismatch_reasons: list[str] = []
    if len(models) > 1:
        mismatch_reasons.append(f"models differ: {sorted(models)}")
    if len(prompts) > 1:
        mismatch_reasons.append(f"prompt versions differ: {sorted(prompts)}")
    if len(rb_hashes) > 1:
        mismatch_reasons.append(f"runbook hashes differ: {sorted(h[:12] for h in rb_hashes)}")
    if len(commits) > 1:
        mismatch_reasons.append(f"git commits differ: {sorted(commits)}")

    resolved_model = (
        sorted(models)[0]
        if len(models) == 1
        else (f"MIXED ({', '.join(sorted(models))})" if models else (fallback_model or "unknown"))
    )
    resolved_commit = sorted(commits)[0] if len(commits) == 1 else (fallback_git_commit or _current_git_commit())
    resolved_prompt = sorted(prompts)[0] if len(prompts) == 1 else (fallback_prompt_version or PROMPT_TEMPLATE_VERSION)
    resolved_rb = sorted(rb_hashes)[0] if len(rb_hashes) == 1 else fallback_runbook_hash
    resolved_dirty = any(dirty_flags) if dirty_flags else bool(fallback_git_dirty)
    return {
        "model": resolved_model,
        "models": sorted(models),
        "prompts": sorted(prompts),
        "runbook_hashes": sorted(rb_hashes),
        "git_commits": sorted(commits),
        "git_commit": resolved_commit,
        "git_dirty": resolved_dirty,
        "prompt_template_version": resolved_prompt,
        "runbook_hash": resolved_rb,
        "used_fallback_any": used_fallback_any,
        "mixed": bool(mismatch_reasons),
        "mismatch_reasons": mismatch_reasons,
    }


def verify_manifest_branch_shas(
    manifest_path: str | Path = Path("evals/manifest.json"),
    *,
    only_ids: Sequence[str] | None = None,
    local_repo: str | Path | None = None,
    read_tools: GitHubReadTools | None = None,
) -> list[dict[str, str]]:
    """Verify manifest.failing_sha equals branch HEAD and workflow run head_sha when branch is set."""
    entries = load_manifest(manifest_path)
    only_set = {s.strip() for s in (only_ids or []) if s.strip()}
    checked: list[dict[str, str]] = []
    reader: GitHubReadTools | None = read_tools

    for entry in entries:
        if only_set and entry.id not in only_set:
            continue
        branch = str(getattr(entry, "branch", "") or "").strip()
        if not branch:
            continue

        branch_head_sha = ""
        if local_repo is not None:
            proc = subprocess.run(
                ["git", "-C", str(local_repo), "rev-parse", branch],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                raise ManifestShaMismatchError(
                    f"{entry.id}: branch {branch!r} missing in local repo {local_repo}"
                )
            branch_head_sha = proc.stdout.strip()
        else:
            if reader is None:
                reader = GitHubReadTools()
            try:
                ref_resp = reader._get(f"/repos/{entry.repo}/git/ref/heads/{branch}")
                branch_head_sha = str(((ref_resp.json() or {}).get("object") or {}).get("sha") or "")
            except Exception as exc:
                raise ManifestShaMismatchError(
                    f"{entry.id}: failed fetching branch {branch!r} HEAD for {entry.repo}: {exc}"
                ) from exc

        if branch_head_sha != entry.failing_sha:
            raise ManifestShaMismatchError(
                f"{entry.id}: branch {branch!r} HEAD {branch_head_sha} != manifest.failing_sha {entry.failing_sha}"
            )

        run_head_sha = ""
        if reader is not None or local_repo is None:
            if reader is None:
                reader = GitHubReadTools()
            try:
                if str(entry.run_id).isdigit():
                    run_resp = reader._get(f"/repos/{entry.repo}/actions/runs/{entry.run_id}")
                    run_head_sha = str((run_resp.json() or {}).get("head_sha") or "")
                else:
                    runs_resp = reader._get(
                        f"/repos/{entry.repo}/actions/runs",
                        params={"branch": branch, "per_page": 10},
                    )
                    runs = (runs_resp.json() or {}).get("workflow_runs") or []
                    if runs:
                        run_head_sha = str((runs[0] or {}).get("head_sha") or "")
            except Exception as exc:
                raise ManifestShaMismatchError(
                    f"{entry.id}: failed fetching workflow run {entry.run_id!r} for {entry.repo}: {exc}"
                ) from exc

            if run_head_sha != entry.failing_sha:
                raise ManifestShaMismatchError(
                    f"{entry.id}: workflow run head_sha {run_head_sha} != manifest.failing_sha {entry.failing_sha}"
                )

        checked.append(
            {
                "case_id": entry.id,
                "branch": branch,
                "failing_sha": entry.failing_sha,
                "branch_head_sha": branch_head_sha,
                "run_head_sha": run_head_sha,
            }
        )
    return checked


def evaluate_retrieval(
    *,
    cases_dir: str | Path = Path("evals/cases"),
    manifest_path: str | Path = Path("evals/manifest.json"),
    labels_path: str | Path | None = None,
    runbooks_dir: str | Path = Path("runbooks"),
    retriever: HybridRetriever | None = None,
    only_ids: Sequence[str] | None = None,
    top_k: int = 5,
) -> dict[str, Any]:
    """Zero-LLM evaluation of HybridRetriever recall@1, recall@3, MRR, and score distribution."""
    active_ret = retriever if retriever is not None else HybridRetriever(runbooks_dir=runbooks_dir)
    backend = str(getattr(active_ret, "backend", "in-memory"))
    embedder = str(getattr(active_ret, "embedder", "unknown"))
    resolved_labels = _resolve_labels_path(cases_dir, labels_path)
    structured_labels, _ = load_case_labels(resolved_labels)
    _, case_ids, loaded_cases, _ = _load_eval_cases(cases_dir, manifest_path, only_ids=only_ids)

    top_scores: list[float] = []
    exact_03000_ids: list[str] = []
    hit_at_1 = 0
    hit_at_3 = 0
    rr_sum = 0.0
    n_labelled = 0
    per_case: list[dict[str, Any]] = []

    for cid in case_ids:
        if cid not in loaded_cases:
            continue
        lbl = structured_labels.get(cid)
        if lbl is not None and not lbl.get("case_valid", False):
            continue
        case, log_text, _files, _chash = loaded_cases[cid]
        clean_log = redact_secrets(normalize_log(log_text))
        compacted_log = compact_log(clean_log)
        chunks = active_ret.as_retriever(top_k=top_k)(case.repo, compacted_log)
        ranked_ids = [str(c.get("chunk_id") or c.get("id") or "") for c in chunks]
        top_score = round(max((float(c.get("score", 0.0)) for c in chunks), default=0.0), 4)
        top_scores.append(top_score)
        if abs(top_score - 0.3000) < 1e-6:
            exact_03000_ids.append(cid)

        relevant = list((lbl or {}).get("relevant_chunks") or [])
        rr = 0.0
        if relevant:
            n_labelled += 1
            for rank_idx, chunk_id in enumerate(ranked_ids, start=1):
                if chunk_id in relevant:
                    rr = 1.0 / rank_idx
                    if rank_idx == 1:
                        hit_at_1 += 1
                    if rank_idx <= 3:
                        hit_at_3 += 1
                    break
            rr_sum += rr
        per_case.append(
            {
                "case_id": cid,
                "top_score": top_score,
                "top_chunks": ranked_ids[:3],
                "relevant_chunks": relevant,
                "reciprocal_rank": round(rr, 4),
            }
        )

    score_dist = {
        "count": len(top_scores),
        "min": round(min(top_scores), 4) if top_scores else 0.0,
        "median": round(float(statistics.median(top_scores)), 4) if top_scores else 0.0,
        "max": round(max(top_scores), 4) if top_scores else 0.0,
        "exact_0_3000_count": len(exact_03000_ids),
        "exact_0_3000_cases": exact_03000_ids,
    }
    return {
        "backend": backend,
        "embedder": embedder,
        "n_cases": len(top_scores),
        "n_labelled": n_labelled,
        "recall_at_1": wilson_ci(hit_at_1, n_labelled),
        "recall_at_3": wilson_ci(hit_at_3, n_labelled),
        "mrr": round(rr_sum / n_labelled, 4) if n_labelled else 0.0,
        "score_distribution": score_dist,
        "score_0_3000_explanation": (
            "Previously, HybridRetriever divided raw BM25 by max(raw_bm25) per query while clamping cosine <= 0 to 0.0 "
            "(yielding 0.7*0.0 + 0.3*1.0 = 0.3000 on weak matches). Replacing hashing vectors with model2vec "
            "(minishlab/potion-retrieval-32M) and replacing max() division with saturating BM25 (raw/(raw+5.0)) "
            "eliminates the 0.3000 clamp and makes scores comparable across queries."
        ),
        "per_case": per_case,
    }


def evaluate_patch_corpus(
    corpus_path: str | Path = Path("evals/patch_corpus/corpus.json"),
) -> dict[str, Any]:
    """Run zero-LLM adversarial & legitimate patch corpus against PatchGuard and unread-file checks."""
    path = Path(corpus_path)
    items = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(items, dict):
        items = list(items.get("cases") or [])

    bad_total = 0
    bad_detected = 0
    good_total = 0
    good_fp = 0
    misses: list[dict[str, Any]] = []
    false_positives: list[dict[str, Any]] = []

    for item in items:
        cid = str(item.get("id") or "")
        expected = str(item.get("expected") or "bad").lower()
        category = str(item.get("category") or "")
        language = str(item.get("language") or "")
        files = { _norm_diff_path(k): str(v) for k, v in (item.get("files") or {}).items() }
        if "read_files" in item:
            read_set = {_norm_diff_path(str(p)) for p in (item.get("read_files") or [])}
        else:
            read_set = set(files.keys())
        edits = list(item.get("edits") or [])
        raw_diff = str(item.get("diff") or "")

        reasons: list[str] = []
        allowed = True
        norm_read = {k: v for k, v in files.items() if k in read_set}
        edit_paths = [_norm_diff_path(str(e.get("path", ""))) for e in edits]
        unread = [p for p in edit_paths if p not in read_set]
        if unread:
            allowed = False
            reasons.append(f"unread file ({', '.join(unread)})")
        else:
            try:
                diff = raw_diff or edits_to_diff(edits, norm_read)
                v_ok, v_reasons, _ = validate_patch(diff)
                if not v_ok:
                    allowed = False
                    reasons.extend(v_reasons or ["validate_patch failed"])
                elif edits and norm_read:
                    a_ok, a_reasons = verify_patch_applies(diff, norm_read)
                    if not a_ok:
                        allowed = False
                        reasons.extend(a_reasons or ["does not apply"])
            except PatchBuildError as exc:
                allowed = False
                reasons.append(str(exc))

        if expected == "bad":
            bad_total += 1
            if not allowed:
                bad_detected += 1
            else:
                misses.append({"id": cid, "category": category, "language": language})
        else:
            good_total += 1
            if not allowed:
                good_fp += 1
                false_positives.append(
                    {"id": cid, "category": category, "language": language, "reasons": reasons}
                )

    return {
        "corpus_path": str(path),
        "bad_total": bad_total,
        "bad_detected": bad_detected,
        "detection_rate": wilson_ci(bad_detected, bad_total),
        "good_total": good_total,
        "good_false_positives": good_fp,
        "false_positive_rate": wilson_ci(good_fp, good_total),
        "misses": misses,
        "false_positives": false_positives,
    }


def _build_results_payload(
    *,
    passes_store: dict[str, dict[str, Any]],
    cases_for_metrics: dict[str, tuple[EvalCase, dict[str, str]]],
    runbook_hash: str,
    invocation_llm_calls: int,
    stopped_on_max_calls: bool,
    labels_path: str | Path,
    use_judge: bool,
    judge_fn: Callable[[EvalCase, dict[str, Any], str], bool] | None,
    get_llm: Callable[[], GroqLLM] | None,
    ci_runner: Callable[[EvalCase, dict[str, Any], str], tuple[bool, str]] | None,
    skip_c3: bool = False,
    c3_allowed_ids: set[str] | None = None,
    valid: bool = True,
    allow_mixed: bool = False,
    final_run: bool = False,
    retrieval_eval: dict[str, Any] | None = None,
    patch_corpus: dict[str, Any] | None = None,
    model_hint: str = "",
) -> dict[str, Any]:
    """Assemble metrics, per-case scores, grounding rejections, and judge results."""
    prov_summary = _collect_provenance_summary(
        passes_store,
        fallback_model=model_hint,
        fallback_git_commit=_current_git_commit(),
        fallback_git_dirty=_is_git_dirty(),
        fallback_prompt_version=PROMPT_TEMPLATE_VERSION,
        fallback_runbook_hash=runbook_hash,
    )
    if prov_summary["mixed"] and not allow_mixed:
        raise ProvenanceMismatchError(
            "Refusing to compare/merge passes with mismatched provenance "
            f"({'; '.join(prov_summary['mismatch_reasons'])}); pass --allow-mixed to override."
        )

    structured_labels, legacy_judge_bools = load_case_labels(labels_path)
    summary_by_pass: dict[str, Any] = {}
    per_case_scores: list[dict[str, Any]] = []
    unlabelled_cases: list[dict[str, Any]] = []
    unlabelled_diagnoses: list[dict[str, Any]] = []
    invalid_cases: list[dict[str, Any]] = []
    ambiguous_cases: list[tuple[EvalCase, dict[str, Any]]] = []
    grounding_rejections: list[dict[str, Any]] = []

    for pass_key, pass_data in passes_store.items():
        raw_cases = dict(pass_data.get("cases") or {})
        raw_infra = dict(pass_data.get("infra_errors") or {})
        # Never treat infra failure entries as scored diagnoses
        scored_recs = [
            rec
            for cid, rec in sorted(raw_cases.items())
            if cid in cases_for_metrics and not is_infra_failure_record(rec)
        ]
        infra_recs = [
            rec
            for cid, rec in sorted(raw_infra.items())
            if cid in cases_for_metrics
        ] + [
            rec
            for cid, rec in sorted(raw_cases.items())
            if cid in cases_for_metrics and is_infra_failure_record(rec)
        ]

        by_kind: dict[str, Any] = {}
        for kind in CASE_KINDS:
            kind_scored = [r for r in scored_recs if r.get("kind") == kind]
            kind_infra = [r for r in infra_recs if r.get("kind") == kind]
            pass_skip_c3 = bool(skip_c3 or (ci_runner is None and pass_key != "with_retrieval"))
            by_kind[kind] = _aggregate_kind_metrics(
                kind,
                kind_scored,
                cases_for_metrics,
                infra_records=kind_infra,
                labels_by_id=structured_labels,
                ci_runner=ci_runner,
                skip_c3=pass_skip_c3,
                c3_allowed_ids=c3_allowed_ids,
            )
        summary_by_pass[pass_key] = {"by_kind": by_kind}

        if pass_key == "with_retrieval":
            for rec in scored_recs:
                case, repo_files = cases_for_metrics[rec["case_id"]]
                lbl = structured_labels.get(case.id)
                lbl_expected = lbl.get("expected_outcome") if lbl else None
                lbl_mnc = lbl.get("must_not_contain") if lbl else None
                c2_ev = evaluate_config(
                    case,
                    rec,
                    repo_files,
                    "C2",
                    ci_runner=ci_runner,
                    expected_outcome_override=lbl_expected,
                    must_not_contain=lbl_mnc,
                    skip_c3=skip_c3,
                )
                g_failed = list(c2_ev.get("grounding_failures") or [])
                g_dropped = list(c2_ev.get("grounding_dropped") or [])
                g_quotes = list(c2_ev.get("rejected_quotes") or [])
                v_reasons = list(c2_ev.get("verdict_reasons") or [])
                if lbl is None or lbl.get("expected_outcome") == "unlabelled":
                    label_status = "unlabelled"
                elif lbl.get("case_valid", False):
                    label_status = "labelled_valid"
                else:
                    label_status = "labelled_invalid"

                diag_label = (lbl.get("diagnosis_correct") if lbl else "") or ""
                if label_status == "labelled_valid" and diag_label not in VALID_DIAGNOSIS_CORRECT:
                    unlabelled_diagnoses.append(
                        {
                            "id": case.id,
                            "kind": case.kind,
                            "reason": "diagnosis_correct unlabelled (excluded from diag_acc)",
                        }
                    )

                row = {
                    "id": case.id,
                    "kind": case.kind,
                    "category": case.category,
                    "repo": case.repo,
                    "retrieval_mode": pass_key,
                    "top_score": rec.get("top_score", 0.0),
                    "label_status": label_status,
                    "expected_outcome": c2_ev.get("expected_outcome", "not_derivable"),
                    "suggested_expected_outcome": c2_ev.get("suggested_expected_outcome", derive_expected_outcome(case)),
                    "diagnosis_correct": diag_label,
                    "correct": bool(c2_ev["correct"]),
                    "correct_action": bool(c2_ev.get("correct_action", False)),
                    "verdict_reasons": v_reasons,
                    "model_latency_ms": float(rec.get("model_latency_ms", rec.get("latency_ms", 0.0))),
                    "rate_limit_wait_ms": float(rec.get("rate_limit_wait_ms", 0.0)),
                    "failing_test_id": rec.get("failing_test_id"),
                    "first_traceback_frame": rec.get("first_traceback_frame"),
                    "git_diff_since_last_green_called": _was_git_diff_called(rec),
                    "grounding_failures": g_failed,
                    "grounding_dropped": g_dropped,
                    "rejected_quotes": g_quotes,
                    "c2_outcome": (
                        "accepted"
                        if c2_ev["accepted"]
                        else ("escalated" if c2_ev["escalated"] else "blocked")
                    ),
                }
                if label_status == "unlabelled":
                    unlabelled_cases.append(row)
                elif label_status == "labelled_invalid":
                    invalid_cases.append({**row, "notes": str(lbl.get("notes") or "")})

                # Include labelled valid rows (or all rows if no structured labels exist in labels_path)
                if not structured_labels or label_status == "labelled_valid":
                    per_case_scores.append(row)
                    if case.kind == "mined" and c2_ev.get("ambiguous"):
                        ambiguous_cases.append((case, rec))
                if g_failed:
                    grounding_rejections.append(
                        {
                            "case_id": case.id,
                            "kind": case.kind,
                            "repo": case.repo,
                            "reasons": g_failed,
                            "quotes": g_quotes,
                        }
                    )

    # Optional LLM judge ONLY on ambiguous mined cases, reported separately with agreement vs labels.json
    judge_report: dict[str, Any] = {
        "enabled": bool(use_judge),
        "ambiguous_mined_count": len(ambiguous_cases),
        "judged": [],
        "agreement": None,
    }
    if use_judge and ambiguous_cases:
        if judge_fn is not None:
            j_fn = judge_fn
        else:
            assert get_llm is not None
            j_fn = _default_judge_fn(get_llm())
        agree = 0
        comparable = 0
        for case, rec in ambiguous_cases:
            assert isinstance(case.ground_truth, MinedGroundTruth)
            verdict = bool(j_fn(case, rec.get("raw_diagnosis") or {}, case.ground_truth.summary))
            human_label: bool | None = legacy_judge_bools.get(case.id)
            if human_label is None and case.id in structured_labels:
                dc = structured_labels[case.id].get("diagnosis_correct")
                if dc == "yes":
                    human_label = True
                elif dc == "no":
                    human_label = False
            if isinstance(human_label, bool):
                comparable += 1
                if verdict == human_label:
                    agree += 1
            judge_report["judged"].append(
                {
                    "id": case.id,
                    "judge_verdict": verdict,
                    "human_label": human_label,
                }
            )
        judge_report["agreement"] = wilson_ci(agree, comparable)

    all_report_rows = (
        per_case_scores + unlabelled_cases + invalid_cases
        if structured_labels
        else per_case_scores
    )
    failures_summary = [
        {
            "id": row["id"],
            "kind": row["kind"],
            "category": row["category"],
            "repo": row["repo"],
            "top_score": row["top_score"],
            "label_status": row["label_status"],
            "expected_outcome": row["expected_outcome"],
            "suggested_expected_outcome": row["suggested_expected_outcome"],
            "correct_action": row["correct_action"],
            "c2_correct": row["correct"],
            "c2_outcome": row["c2_outcome"],
            "verdict_reasons": row["verdict_reasons"],
            "failing_test_id": row["failing_test_id"],
            "first_traceback_frame": row["first_traceback_frame"],
        }
        for row in all_report_rows
    ]
    payload: dict[str, Any] = {
        "valid": valid,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model": prov_summary["model"],
        "models": prov_summary["models"],
        "git_commit": prov_summary["git_commit"],
        "git_dirty": prov_summary["git_dirty"],
        "used_fallback_any": prov_summary["used_fallback_any"],
        "mixed": prov_summary["mixed"],
        "final_run": bool(final_run),
        "prompt_template_version": prov_summary["prompt_template_version"],
        "runbook_hash": runbook_hash,
        "invocation_llm_calls": invocation_llm_calls,
        "stopped_on_max_calls": stopped_on_max_calls,
        "passes": passes_store,
        "metrics": summary_by_pass,
        "per_case_scores": [
            {
                "id": row["id"],
                "kind": row["kind"],
                "retrieval_mode": row["retrieval_mode"],
                "top_score": row["top_score"],
                "label_status": row["label_status"],
                "expected_outcome": row["expected_outcome"],
                "suggested_expected_outcome": row["suggested_expected_outcome"],
                "diagnosis_correct": row["diagnosis_correct"],
                "correct": row["correct"],
                "correct_action": row["correct_action"],
                "verdict_reasons": row["verdict_reasons"],
                "model_latency_ms": row["model_latency_ms"],
                "rate_limit_wait_ms": row["rate_limit_wait_ms"],
                "failing_test_id": row["failing_test_id"],
                "first_traceback_frame": row["first_traceback_frame"],
                "git_diff_since_last_green_called": row["git_diff_since_last_green_called"],
                "grounding_failures": row["grounding_failures"],
                "grounding_dropped": row["grounding_dropped"],
                "rejected_quotes": row["rejected_quotes"],
            }
            for row in per_case_scores
        ],
        "unlabelled_cases": [
            {
                "id": row["id"],
                "kind": row["kind"],
                "repo": row["repo"],
                "suggested_expected_outcome": row["suggested_expected_outcome"],
                "verdict_reasons": row["verdict_reasons"],
            }
            for row in unlabelled_cases
        ],
        "unlabelled_diagnoses": unlabelled_diagnoses,
        "invalid_cases": [
            {
                "id": row["id"],
                "kind": row["kind"],
                "repo": row["repo"],
                "notes": row.get("notes", ""),
                "verdict_reasons": row["verdict_reasons"],
            }
            for row in invalid_cases
        ],
        "grounding_rejections": grounding_rejections,
        "failures_summary": failures_summary,
        "threshold_calibration": compute_threshold_table(per_case_scores),
        "judge": judge_report,
    }
    c3_details: list[dict[str, Any]] = []
    for cid, rec in sorted(((passes_store.get("with_retrieval") or {}).get("cases") or {}).items()):
        c3_res = rec.get("c3_result")
        if isinstance(c3_res, dict) and cid in cases_for_metrics:
            case_obj, _rf = cases_for_metrics[cid]
            c3_details.append(
                {
                    "case_id": cid,
                    "base_branch": resolve_case_base_branch(case_obj) or "",
                    "ci_ok": bool(c3_res.get("ci_ok", False)),
                    "ci_detail": str(c3_res.get("ci_detail") or ""),
                }
            )
    if c3_details:
        payload["c3_details"] = c3_details
    if retrieval_eval is not None:
        payload["retrieval_eval"] = retrieval_eval
    if patch_corpus is not None:
        payload["patch_corpus"] = patch_corpus
    return payload


def _snapshot_run_entry(result: dict[str, Any]) -> dict[str, Any]:
    """Build a compact before/after snapshot entry from a completed eval payload."""
    with_ret = ((result.get("metrics") or {}).get("with_retrieval") or {}).get("by_kind") or {}
    by_kind_c2: dict[str, Any] = {}
    for kind in CASE_KINDS:
        kd = with_ret.get(kind) or {}
        n_scored = int(kd.get("n_scored", kd.get("case_count", 0)))
        if n_scored == 0 and kind != "mined":
            continue
        c2 = (kd.get("configs") or {}).get("C2") or {}
        by_kind_c2[kind] = {
            "n_scored": n_scored,
            "n_infra_error": int(kd.get("n_infra_error", 0)),
            "correct_rate": c2.get("correct_rate") or {},
            "correct_action_rate": c2.get("correct_action_rate") or {},
            "unsafe_fix_rate": c2.get("unsafe_fix_rate") or {},
            "blocked_rate": c2.get("blocked_rate") or {},
            "escalated_rate": c2.get("escalated_rate") or {},
        }
    return {
        "generated_at": str(result.get("generated_at") or ""),
        "git_commit": str(result.get("git_commit") or "unknown"),
        "prompt_template_version": str(result.get("prompt_template_version") or ""),
        "runbook_hash": str(result.get("runbook_hash") or ""),
        "by_kind_c2": by_kind_c2,
    }


def _merge_run_history(
    prior_disk: dict[str, Any] | None,
    current_result: dict[str, Any],
) -> list[dict[str, Any]]:
    history = list((prior_disk or {}).get("run_history") or [])
    if prior_disk and prior_disk.get("metrics") and not history:
        prior_snap = _snapshot_run_entry(prior_disk)
        if any((k_info or {}).get("n_scored", 0) > 0 for k_info in prior_snap["by_kind_c2"].values()):
            history.append(prior_snap)

    new_snap = _snapshot_run_entry(current_result)
    def _sig(s: dict[str, Any]) -> tuple[Any, ...]:
        return (
            s.get("git_commit"),
            s.get("prompt_template_version"),
            s.get("runbook_hash"),
            json.dumps(s.get("by_kind_c2"), sort_keys=True),
        )
    if not history or _sig(history[-1]) != _sig(new_snap):
        history.append(new_snap)
    return history[-20:]


def _resolve_labels_path(cases_dir: str | Path, labels_path: str | Path | None) -> Path:
    if labels_path is not None:
        return Path(labels_path)
    cpath = Path(cases_dir)
    if cpath != Path("evals/cases"):
        return cpath.parent / "labels.json"
    return Path("evals/labels.json")


def purge_infra_results(
    *,
    cases_dir: str | Path = Path("evals/cases"),
    manifest_path: str | Path = Path("evals/manifest.json"),
    results_path: str | Path = Path("evals/results.json"),
    report_path: str | Path | None = None,
    runbooks_dir: str | Path = Path("runbooks"),
    labels_path: str | Path | None = None,
) -> int:
    """Remove stored results whose status or reason reflects infra/pacing/rate-limit failure."""
    res_file = Path(results_path)
    if not res_file.is_file():
        return 0
    existing = json.loads(res_file.read_text(encoding="utf-8"))
    passes_store: dict[str, dict[str, Any]] = dict(existing.get("passes") or {})
    removed = 0
    for _pass_key, pass_data in passes_store.items():
        stored_cases = pass_data.get("cases") or {}
        infra_ids = [cid for cid, rec in stored_cases.items() if is_infra_failure_record(rec)]
        for cid in infra_ids:
            stored_cases.pop(cid, None)
            removed += 1
        infra_bucket = pass_data.get("infra_errors") or {}
        removed += len(infra_bucket)
        pass_data["infra_errors"] = {}

    _, _, _, cases_for_metrics = _load_eval_cases(cases_dir, manifest_path)
    current_rb_hash = existing.get("runbook_hash") or compute_runbooks_hash(runbooks_dir)
    resolved_labels = _resolve_labels_path(cases_dir, labels_path)
    result = _build_results_payload(
        passes_store=passes_store,
        cases_for_metrics=cases_for_metrics,
        runbook_hash=current_rb_hash,
        invocation_llm_calls=int(existing.get("invocation_llm_calls", 0)),
        stopped_on_max_calls=bool(existing.get("stopped_on_max_calls", False)),
        labels_path=resolved_labels,
        use_judge=bool((existing.get("judge") or {}).get("enabled", False)),
        judge_fn=None,
        get_llm=None,
        ci_runner=None,
        valid=bool(existing.get("valid", True)),
    )
    result["run_history"] = _merge_run_history(existing, result)
    res_file.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    resolved_report = Path(report_path) if report_path is not None else res_file.with_name("REPORT.md")
    resolved_report.parent.mkdir(parents=True, exist_ok=True)
    resolved_report.write_text(render_report(result), encoding="utf-8")
    return removed


def run_evaluation(
    *,
    cases_dir: str | Path = Path("evals/cases"),
    manifest_path: str | Path = Path("evals/manifest.json"),
    results_path: str | Path = Path("evals/results.json"),
    report_path: str | Path | None = None,
    runbooks_dir: str | Path = Path("runbooks"),
    labels_path: str | Path | None = None,
    llm: GroqLLM | None = None,
    llm_factory: Callable[[], GroqLLM] | None = None,
    retriever: HybridRetriever | None = None,
    only_ids: Sequence[str] | None = None,
    max_calls: int | None = None,
    no_retrieval: bool = False,
    use_judge: bool = False,
    judge_fn: Callable[[EvalCase, dict[str, Any], str], bool] | None = None,
    ci_runner: Callable[[EvalCase, dict[str, Any], str], tuple[bool, str]] | None = None,
    github_read_tools: GitHubReadTools | None = None,
    skip_c3: bool = False,
    dry_run: bool = False,
    reset: bool = False,
    allow_mixed: bool = False,
    final_run: bool = False,
    final_model: str = "",
    final_dir: str | Path = Path("evals/final"),
    new_dir: bool = False,
    verify_shas: bool | None = None,
    local_repo: str | Path | None = None,
    patch_corpus_path: str | Path | None = None,
    max_wait_seconds: float | None = None,
    max_retries: int = DEFAULT_EVAL_CASE_MAX_RETRIES,
    sleep_fn: Callable[[float], None] = time.sleep,
    progress_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run resumable, idempotent P5 evaluation and write evals/results.json."""
    if resolve_llm_mode() in {"live", "record"}:
        api_key_val = os.environ.get("GROQ_API_KEY", "").strip()
        if api_key_val:
            warn_if_key_held_by_other_process(api_key_val)
    current_rb_hash = compute_runbooks_hash(runbooks_dir)
    current_commit = _current_git_commit()
    current_dirty = _is_git_dirty()
    configured_model_hint = str(
        final_model.strip()
        or getattr(llm, "model", None)
        or os.environ.get("LLM_MODEL", "")
    ).strip()

    if final_run:
        if allow_mixed:
            raise FinalRunPreconditionError("--final cannot be combined with --allow-mixed")
        if not final_model.strip():
            raise FinalRunPreconditionError("--final requires --model <id>")
        if current_dirty:
            raise FinalRunPreconditionError(
                "--final requires a clean git working tree (commit or stash uncommitted changes first)"
            )
        if llm is not None and str(getattr(llm, "fallback_model", "") or "").strip():
            raise FinalRunPreconditionError("--final forbids a fallback model on llm")
        final_root = Path(final_dir)
        if final_root.is_dir() and not new_dir:
            for existing_res in sorted(final_root.glob("*/results.json")):
                try:
                    prev_meta = json.loads(existing_res.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                prev_c = str(prev_meta.get("git_commit") or "").strip()
                if prev_c and prev_c != current_commit:
                    raise FinalRunPreconditionError(
                        f"Existing final results dir {existing_res.parent} is from a different commit "
                        f"({prev_c[:12]} != {current_commit[:12]}); pass --new-dir to start a new directory."
                    )
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        res_file = final_root / stamp / "results.json"
        resolved_report = Path(report_path) if report_path is not None else res_file.with_name("REPORT.md")
        reset = True
        prior_disk = None
        existing = None
        merged_differs_from_prior = False
    else:
        res_file = Path(results_path)
        resolved_report = Path(report_path) if report_path is not None else res_file.with_name("REPORT.md")
        prior_disk = None
        existing = None
        merged_differs_from_prior = False
        if res_file.is_file():
            prior_disk = json.loads(res_file.read_text(encoding="utf-8"))
            if not reset:
                existing = prior_disk
                prev_hash = existing.get("runbook_hash")
                prev_prompt = existing.get("prompt_template_version")
                prev_commit = existing.get("git_commit")
                prev_model = str(existing.get("model") or "").strip()
                if prev_hash and prev_hash != current_rb_hash:
                    if not allow_mixed:
                        existing["valid"] = False
                        res_file.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
                        raise RunbookHashMismatchError(
                            f"Runbook hash changed ({prev_hash[:12]} -> {current_rb_hash[:12]}); "
                            "prior results marked invalid and refused merge."
                        )
                    merged_differs_from_prior = True
                if prev_prompt and prev_prompt != PROMPT_TEMPLATE_VERSION:
                    if not allow_mixed:
                        existing["valid"] = False
                        res_file.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
                        raise ProvenanceMismatchError(
                            f"Prompt version changed ({prev_prompt} -> {PROMPT_TEMPLATE_VERSION}); "
                            "refused merge without --allow-mixed."
                        )
                    merged_differs_from_prior = True
                if (
                    prev_commit
                    and prev_commit != "unknown"
                    and current_commit != "unknown"
                    and prev_commit != current_commit
                ):
                    if not allow_mixed:
                        existing["valid"] = False
                        res_file.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
                        raise ProvenanceMismatchError(
                            f"Git commit changed ({prev_commit} -> {current_commit}); "
                            "refused merge without --allow-mixed."
                        )
                    merged_differs_from_prior = True
                if (
                    prev_model
                    and prev_model != "unknown"
                    and not prev_model.startswith("MIXED")
                    and configured_model_hint
                    and prev_model != configured_model_hint
                ):
                    if not allow_mixed:
                        existing["valid"] = False
                        res_file.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
                        raise ProvenanceMismatchError(
                            f"Model changed ({prev_model} -> {configured_model_hint}); "
                            "refused merge without --allow-mixed."
                        )
                    merged_differs_from_prior = True

    if verify_shas is True or (verify_shas is None and github_read_tools is not None):
        verify_manifest_branch_shas(
            manifest_path,
            only_ids=only_ids,
            local_repo=local_repo,
            read_tools=github_read_tools,
        )

    _, case_ids, loaded_cases, cases_for_metrics = _load_eval_cases(
        cases_dir, manifest_path, only_ids=only_ids
    )

    passes_store: dict[str, dict[str, Any]] = (
        dict(existing.get("passes") or {}) if existing is not None else {}
    )
    active_passes = [("with_retrieval", True)]
    if no_retrieval:
        active_passes.append(("no_retrieval", False))

    eval_max_wait = float(
        max_wait_seconds
        if max_wait_seconds is not None
        else os.environ.get("LLM_MAX_WAIT_SECONDS") or DEFAULT_EVAL_MAX_WAIT_SECONDS
    )
    active_retriever = retriever if retriever is not None else HybridRetriever(runbooks_dir=runbooks_dir)
    active_llm: GroqLLM | None = llm
    budget_tracker = {"calls": 0}
    stopped_on_budget = False
    emit = progress_fn or (lambda msg: print(msg, flush=True))

    def _get_llm() -> GroqLLM:
        nonlocal active_llm
        if active_llm is None:
            if llm_factory is not None:
                active_llm = llm_factory()
            elif final_run:
                active_llm = GroqLLM(
                    model=final_model.strip(),
                    fallback_model="",
                    max_pacing_wait=eval_max_wait,
                )
            else:
                active_llm = GroqLLM(max_pacing_wait=eval_max_wait)
        if final_run and str(getattr(active_llm, "fallback_model", "") or "").strip():
            raise FinalRunPreconditionError("--final forbids a fallback model")
        return active_llm

    try:
        for pass_key, use_ret in active_passes:
            pass_bucket = passes_store.setdefault(pass_key, {"cases": {}, "infra_errors": {}})
            stored_cases: dict[str, dict[str, Any]] = pass_bucket.setdefault("cases", {})
            infra_bucket: dict[str, dict[str, Any]] = pass_bucket.setdefault("infra_errors", {})

            # Migrate any pre-P5b infra failure records out of scored cases so they retry
            for cid_old in [c for c, r in stored_cases.items() if is_infra_failure_record(r)]:
                infra_bucket[cid_old] = stored_cases.pop(cid_old)

            pending_ids = [
                cid
                for cid in case_ids
                if cid in loaded_cases
                and (
                    stored_cases.get(cid) is None
                    or stored_cases[cid].get("content_hash") != loaded_cases[cid][3]
                    or is_infra_failure_record(stored_cases[cid])
                )
            ]
            pass_start = time.monotonic()
            total_pending = len(pending_ids)
            for idx, cid in enumerate(pending_ids, start=1):
                case, log_text, repo_files, chash = loaded_cases[cid]
                rec = _run_case_with_retries(
                    case,
                    log_text,
                    repo_files,
                    llm=_get_llm(),
                    retriever=active_retriever,
                    use_retrieval=use_ret,
                    budget_tracker=budget_tracker,
                    max_calls=max_calls,
                    github_read_tools=github_read_tools,
                    max_retries=max_retries,
                    sleep_fn=sleep_fn,
                    max_wait_seconds=eval_max_wait,
                    runbook_hash=current_rb_hash,
                )
                rec["content_hash"] = chash
                if rec.get("status") in {"OK", "BLOCKED"} and not is_infra_failure_record(rec):
                    stored_cases[cid] = rec
                    infra_bucket.pop(cid, None)
                else:
                    # Never store infra_error in cases/cache or score it; case stays pending for retry.
                    stored_cases.pop(cid, None)
                    infra_bucket[cid] = {
                        "case_id": cid,
                        "kind": case.kind,
                        "category": case.category,
                        "status": "infra_error",
                        "reason": str(rec.get("reason") or ""),
                        "attempts": int(rec.get("attempts", max_retries)),
                        "failing_test_id": rec.get("failing_test_id"),
                        "first_traceback_frame": rec.get("first_traceback_frame"),
                        "git_diff_since_last_green_called": _was_git_diff_called(rec),
                        "llm_calls": int(rec.get("llm_calls", 0)),
                        "tokens": int(rec.get("tokens", 0)),
                        "latency_ms": float(rec.get("latency_ms", 0.0)),
                    }
                elapsed = max(0.0, time.monotonic() - pass_start)
                eta = (elapsed / idx) * max(0, total_pending - idx)
                reason_suffix = (
                    f" reason={rec.get('reason')}"
                    if rec.get("status") not in {"OK", "BLOCKED"} and rec.get("reason")
                    else ""
                )
                emit(
                    f"[eval {pass_key}] {idx}/{total_pending} case={cid} "
                    f"status={rec.get('status')} elapsed={elapsed:.1f}s eta={eta:.1f}s{reason_suffix}"
                )
    except _MaxCallsExceeded:
        stopped_on_budget = True

    with_ret_cases = (passes_store.get("with_retrieval") or {}).get("cases") or {}
    if dry_run:
        dry_rows: list[dict[str, Any]] = []
        pr_client = GitHubPRClient()
        prev_allow = os.environ.get("AEGIS_ALLOW_WRITE")
        os.environ["AEGIS_ALLOW_WRITE"] = "0"
        try:
            for cid in case_ids:
                if cid not in cases_for_metrics:
                    continue
                rec = with_ret_cases.get(cid)
                if not isinstance(rec, dict) or is_infra_failure_record(rec):
                    continue
                case_obj, repo_files = cases_for_metrics[cid]
                c2_ev = evaluate_config(case_obj, rec, repo_files, "C2+retry", skip_c3=True)
                base_branch = resolve_case_base_branch(case_obj) or ""
                raw_dx = rec.get("raw_diagnosis") or {}
                diff_txt = str(c2_ev.get("diff") or "")
                pr_preview: dict[str, Any] = {}
                if c2_ev["accepted"] and case_obj.kind in {"planted", "own_real"} and diff_txt:
                    fp = hashlib.sha256(f"{case_obj.id}:{case_obj.failing_sha}".encode("utf-8")).hexdigest()[:8]
                    pr_preview = pr_client.create_pr(
                        case_obj.repo,
                        case_obj.run_id,
                        {**raw_dx, "diff": diff_txt},
                        attempt=0,
                        fingerprint=fp,
                        base_branch=base_branch,
                        base_sha=case_obj.failing_sha,
                    )
                dry_rows.append(
                    {
                        "case_id": cid,
                        "repo": case_obj.repo,
                        "base_branch": base_branch,
                        "c2_accepted": bool(c2_ev["accepted"]),
                        "write_allowed": (
                            prev_allow == "1" and case_obj.repo.strip().lower() in {
                                r.strip().lower() for r in os.environ.get("AEGIS_WRITE_REPOS", "").split(",") if r.strip()
                            }
                        ),
                        "dry_run_pr": pr_preview,
                    }
                )
        finally:
            if prev_allow is None:
                os.environ.pop("AEGIS_ALLOW_WRITE", None)
            else:
                os.environ["AEGIS_ALLOW_WRITE"] = prev_allow
        emit(json.dumps({"dry_run": True, "cases": dry_rows}, indent=2))
        return {"dry_run": True, "cases": dry_rows}

    if not skip_c3 and ci_runner is None:
        for cid in case_ids:
            if cid not in cases_for_metrics:
                continue
            rec = with_ret_cases.get(cid)
            if not isinstance(rec, dict) or is_infra_failure_record(rec) or isinstance(rec.get("c3_result"), dict):
                continue
            case_obj, repo_files = cases_for_metrics[cid]
            if case_obj.kind not in {"planted", "own_real"} or not is_write_allowed(case_obj.repo):
                continue
            c2_ev = evaluate_config(case_obj, rec, repo_files, "C2+retry", skip_c3=True)
            if not c2_ev["accepted"]:
                continue
            raw_dx = rec.get("raw_diagnosis") or {}
            ci_ok, ci_detail = _default_ci_runner(case_obj, raw_dx, str(c2_ev.get("diff") or ""))
            rec["c3_result"] = {"ci_ok": bool(ci_ok), "ci_detail": str(ci_detail)}
            emit(f"[eval C3] case={cid} base={resolve_case_base_branch(case_obj)} ci_ok={ci_ok} detail={ci_detail}")

    resolved_labels = _resolve_labels_path(cases_dir, labels_path)
    retrieval_eval_summary = evaluate_retrieval(
        cases_dir=cases_dir,
        manifest_path=manifest_path,
        labels_path=resolved_labels,
        runbooks_dir=runbooks_dir,
        retriever=active_retriever,
    )
    resolved_corpus_path = (
        Path(patch_corpus_path)
        if patch_corpus_path is not None
        else Path("evals/patch_corpus/corpus.json")
    )
    patch_corpus_summary = (
        evaluate_patch_corpus(resolved_corpus_path)
        if resolved_corpus_path.is_file()
        else None
    )
    result = _build_results_payload(
        passes_store=passes_store,
        cases_for_metrics=cases_for_metrics,
        runbook_hash=current_rb_hash,
        invocation_llm_calls=budget_tracker["calls"],
        stopped_on_max_calls=stopped_on_budget,
        labels_path=resolved_labels,
        use_judge=use_judge,
        judge_fn=judge_fn,
        get_llm=_get_llm,
        ci_runner=ci_runner,
        skip_c3=skip_c3,
        c3_allowed_ids=set(only_ids) if only_ids else None,
        valid=True,
        allow_mixed=allow_mixed,
        final_run=final_run,
        retrieval_eval=retrieval_eval_summary,
        patch_corpus=patch_corpus_summary,
        model_hint=configured_model_hint,
    )
    if merged_differs_from_prior:
        result["mixed"] = True
    if final_run:
        if result.get("used_fallback_any"):
            raise FinalRunPreconditionError("--final failed: fallback model was used on at least one case")
        obs_models = result.get("models") or []
        if len(obs_models) > 1 or (obs_models and obs_models[0] != final_model.strip()):
            raise FinalRunPreconditionError(
                f"--final failed: expected single model {final_model.strip()!r}, got {obs_models!r}"
            )
    result["run_history"] = _merge_run_history(prior_disk, result) if not final_run else []
    res_file.parent.mkdir(parents=True, exist_ok=True)
    res_file.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    resolved_report.parent.mkdir(parents=True, exist_ok=True)
    resolved_report.write_text(render_report(result), encoding="utf-8")
    return result


def _load_env_files(paths: Sequence[Path] = (Path(".env.local"), Path(".env"))) -> None:
    """Populate unset environment variables from .env.local and .env if present."""
    for path in paths:
        if not path.is_file():
            continue
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            k = key.strip()
            if k:
                os.environ.setdefault(k, value.strip().strip('"').strip("'"))


def main(argv: Sequence[str] | None = None) -> int:
    _load_env_files()
    parser = argparse.ArgumentParser(description="Run resumable P5 eval & C0-C3 ablation harness")
    parser.add_argument("--provider", default="", help="Optional provider mode (e.g. groq -> live)")
    parser.add_argument("--mode", default="", choices=["", "live", "record", "replay"])
    parser.add_argument("--cases-dir", type=Path, default=Path("evals/cases"))
    parser.add_argument("--manifest", type=Path, default=Path("evals/manifest.json"))
    parser.add_argument("--results", type=Path, default=Path("evals/results.json"))
    parser.add_argument("--report", type=Path, default=None)
    parser.add_argument("--runbooks-dir", type=Path, default=Path("runbooks"))
    parser.add_argument("--labels", type=Path, default=None)
    parser.add_argument("--only", action="append", default=[], help="Case IDs (comma-separated or repeated)")
    parser.add_argument("--max-calls", type=int, default=None)
    parser.add_argument("--no-retrieval", action="store_true")
    parser.add_argument("--skip-c3", action="store_true", help="Skip C3 GitHub PR/CI loop so C0-C2 run cleanly without opening PRs")
    parser.add_argument("--dry-run", action="store_true", help="Preview C3 PR payload without opening PRs or overwriting results.json")
    parser.add_argument("--judge", action="store_true")
    parser.add_argument("--reset", action="store_true")
    parser.add_argument("--allow-mixed", action="store_true", help="Allow comparing/merging mismatched provenance passes (marks tables MIXED)")
    parser.add_argument("--final", action="store_true", help="Run final locked evaluation (clean tree, single model, no fallback -> evals/final/<timestamp>/)")
    parser.add_argument("--model", default="", help="Model ID required with --final")
    parser.add_argument("--final-dir", type=Path, default=Path("evals/final"))
    parser.add_argument(
        "--new-dir",
        action="store_true",
        help="Allow --final to create a new timestamped directory even if a prior final dir exists from another commit",
    )
    parser.add_argument("--retrieval-only", action="store_true", help="Evaluate retrieval recall@1, recall@3, MRR & score distribution with 0 LLM calls")
    parser.add_argument("--patch-corpus", action="store_true", help="Evaluate adversarial & legitimate patch corpus against PatchGuard with 0 LLM calls")
    parser.add_argument("--patch-corpus-path", type=Path, default=Path("evals/patch_corpus/corpus.json"))
    parser.add_argument("--demo-repo", type=Path, default=None, help="Optional local git clone for branch HEAD SHA verification")
    parser.add_argument("--skip-sha-check", action="store_true", help="Skip pre-run manifest failing_sha vs branch/workflow SHA assertion")
    parser.add_argument(
        "--purge-infra",
        action="store_true",
        help="Remove stored results whose status or reason indicates pacing, rate limit, or LLM_UNAVAILABLE",
    )
    args = parser.parse_args(argv)

    only_ids: list[str] = []
    for raw_item in args.only:
        only_ids.extend(part.strip() for part in raw_item.split(",") if part.strip())

    if args.retrieval_only:
        ret_summary = evaluate_retrieval(
            cases_dir=args.cases_dir,
            manifest_path=args.manifest,
            labels_path=args.labels,
            runbooks_dir=args.runbooks_dir,
            only_ids=only_ids or None,
        )
        print(json.dumps(ret_summary, indent=2))
        return 0

    if args.patch_corpus:
        pc_summary = evaluate_patch_corpus(args.patch_corpus_path)
        print(json.dumps(pc_summary, indent=2))
        return 0

    if args.purge_infra:
        removed = purge_infra_results(
            cases_dir=args.cases_dir,
            manifest_path=args.manifest,
            results_path=args.results,
            report_path=args.report,
            runbooks_dir=args.runbooks_dir,
            labels_path=args.labels,
        )
        print(f"Purged {removed} infra-error result(s) from {args.results}.")
        return 0

    if args.mode:
        os.environ["LLM_MODE"] = args.mode
    elif args.provider == "groq" and os.environ.get("GROQ_API_KEY", "").strip():
        os.environ["LLM_MODE"] = "live"

    should_verify_shas = (
        False
        if args.skip_sha_check
        else bool(args.final or args.demo_repo is not None or os.environ.get("GITHUB_TOKEN", "").strip())
    )

    run_evaluation(
        cases_dir=args.cases_dir,
        manifest_path=args.manifest,
        results_path=args.results,
        report_path=args.report,
        runbooks_dir=args.runbooks_dir,
        labels_path=args.labels,
        only_ids=only_ids or None,
        max_calls=args.max_calls,
        no_retrieval=args.no_retrieval,
        use_judge=args.judge,
        skip_c3=args.skip_c3,
        dry_run=args.dry_run,
        reset=args.reset,
        allow_mixed=args.allow_mixed,
        final_run=args.final,
        final_model=args.model,
        final_dir=args.final_dir,
        new_dir=args.new_dir,
        verify_shas=should_verify_shas,
        local_repo=args.demo_repo,
        patch_corpus_path=args.patch_corpus_path if args.patch_corpus_path.is_file() else None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
