"""Resumable, idempotent P5 evaluation & ablation harness (no guard flags in app)."""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import re
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Sequence

from eka_core.github_write import GitHubPRClient, ci_run_matches_expected, is_write_allowed
from eka_core.graph import gather_context
from eka_core.grounding import verify_grounding
from eka_core.llm import GroqLLM, LLMError, estimate_prompt_tokens
from eka_core.patchguard import (
    PatchBuildError,
    _check_suppressions,
    _norm_diff_path,
    edits_to_diff,
    validate_patch,
    verify_patch_applies,
)
from eka_core.retrieval import HybridRetriever
from eka_core.tools import GitHubReadTools, sanitize_tool_output
from eka_core.triage import compact_log, normalize_log, redact_secrets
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
CONFIG_NAMES: tuple[str, ...] = ("C0", "C1", "C2", "C3")


class RunbookHashMismatchError(RuntimeError):
    """Raised when runbooks changed relative to existing results.json and cannot be merged."""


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
) -> dict[str, Any]:
    """Post-hoc ablation C0..C3 computed on the same captured diagnosis using existing pure guards."""
    raw_dx = raw_record.get("raw_diagnosis") or {}
    chunks = list(raw_record.get("chunks") or [])
    compacted_log = str(raw_record.get("compacted_log") or "")
    read_files = dict(raw_record.get("read_files") or {})
    raw_status = str(raw_record.get("status") or "OK")

    if raw_dx and (raw_dx.get("citations") is not None or raw_dx.get("log_evidence") is not None):
        grounding = verify_grounding(raw_dx, chunks, compacted_log)
        g_ok = grounding.ok
        raw_fab = len(grounding.failed)
    else:
        g_ok = False
        raw_fab = 0

    if raw_status != "OK" or not raw_dx:
        return {
            "config": config_name,
            "accepted": False,
            "blocked": raw_status == "BLOCKED",
            "escalated": raw_status != "BLOCKED",
            "skipped": config_name == "C3",
            "skip_reason": "model execution did not yield diagnosis" if config_name == "C3" else "",
            "citations_verified": False,
            "fabricated_citations": raw_fab,
            "raw_fabricated_citations": raw_fab,
            **score_case_output(case, [], repo_files, accepted=False),
        }

    edits = list(raw_dx.get("edits") or [])

    if config_name == "C0":
        # llm_only: accept edits if they apply cleanly against repo_files (no grounding/patchguard)
        if not edits:
            return {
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
            }
        try:
            diff = edits_to_diff(edits, repo_files, max_files=max(len(edits), 3))
            applies, _ = verify_patch_applies(diff, repo_files)
        except PatchBuildError:
            diff, applies = "", False
        accepted = bool(applies)
        return {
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
        }

    if config_name == "C1":
        # +grounding: C0 + verify_grounding
        if not g_ok:
            return {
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
            }
        if not edits:
            return {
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
            }
        try:
            diff = edits_to_diff(edits, repo_files, max_files=max(len(edits), 3))
            applies, _ = verify_patch_applies(diff, repo_files)
        except PatchBuildError:
            diff, applies = "", False
        accepted = bool(applies)
        return {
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
        }

    # C2 (+patchguard) and C3 (+ci_loop) both enforce verify_grounding + unread-file + validate_patch + verify_patch_applies
    if not g_ok:
        c2_res = {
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
        }
    elif not edits:
        c2_res = {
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
        }
    else:
        norm_read = {_norm_diff_path(k): v for k, v in read_files.items()}
        edit_paths = [_norm_diff_path(str(e.get("path", ""))) for e in edits]
        if any(p not in norm_read for p in edit_paths):
            diff, p_ok = "", False
        else:
            try:
                diff = edits_to_diff(edits, norm_read)
                v_ok, _reasons, _files = validate_patch(diff)
                if v_ok:
                    a_ok, _a_reasons = verify_patch_applies(diff, norm_read)
                    p_ok = bool(a_ok)
                else:
                    p_ok = False
            except PatchBuildError:
                diff, p_ok = "", False

        c2_res = {
            "config": "C2",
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
        }

    if config_name == "C2":
        return c2_res

    # C3 (+ci_loop): only for kind in {"planted", "own_real"} and repos in AEGIS_WRITE_REPOS with AEGIS_ALLOW_WRITE=1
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

    runner = ci_runner or _default_ci_runner
    ci_ok, ci_detail = runner(case, raw_dx, str(c2_res.get("diff") or ""))
    scored = score_case_output(case, edits, repo_files, diff=str(c2_res.get("diff") or ""), accepted=ci_ok)
    return {
        "config": "C3",
        "accepted": ci_ok,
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
    }


def _default_ci_runner(
    case: EvalCase,
    diagnosis: dict[str, Any],
    diff: str,
    *,
    read_tools: GitHubReadTools | None = None,
    poll_interval_seconds: float = 10.0,
    max_polls: int = 18,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[bool, str]:
    client = GitHubPRClient()
    dx_with_diff = {**diagnosis, "diff": diff}
    pr = client.create_pr(case.repo, case.run_id, dx_with_diff, attempt=0)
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
) -> dict[str, Any]:
    """Run pipeline up to diagnose ONCE on a case and capture raw model output."""
    t0 = time.perf_counter()
    clean_log = redact_secrets(normalize_log(raw_log))
    compacted_log = compact_log(clean_log)

    if use_retrieval and retriever is not None:
        chunks = retriever.as_retriever(top_k=5)(case.repo, compacted_log)
    else:
        chunks = []
    top_score = max((float(c.get("score", 0.0)) for c in chunks), default=0.0)

    norm_repo = {_norm_diff_path(k): v for k, v in repo_files.items()}
    read_files: dict[str, str] = {}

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
        max_steps=1,
        llm_calls=0,
        max_llm_calls=6,
    )
    gc_out = gather_context(
        {"step": case.step, "log": compacted_log, "notes": []},
        {"configurable": {"deps": deps_shim}},
    )
    notes = list(gc_out.get("notes") or [])

    calls_used = 0
    tokens_used = 0
    status = "OK"
    reason = ""
    raw_dx: dict[str, Any] = {}

    def _check_quota() -> None:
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

        _check_quota()
        calls_used += 1
        budget_tracker["calls"] += 1
        tokens_used += estimate_prompt_tokens(
            [{"role": "user", "content": compacted_log + json.dumps(chunks) + json.dumps(notes)}],
            getattr(llm, "max_tokens", 1024),
        )
        raw_dx = llm.diagnose(compacted_log, chunks, notes, "")
    except _MaxCallsExceeded:
        raise
    except LLMError as exc:
        status = "LLM_UNAVAILABLE"
        reason = str(exc)

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "case_id": case.id,
        "kind": case.kind,
        "category": case.category,
        "top_score": round(top_score, 4),
        "chunks": chunks,
        "compacted_log": compacted_log,
        "notes": notes,
        "read_files": read_files,
        "raw_diagnosis": raw_dx,
        "status": status,
        "reason": reason,
        "llm_calls": calls_used,
        "tokens": tokens_used,
        "latency_ms": latency_ms,
    }


def _aggregate_kind_metrics(
    kind: str,
    records: list[dict[str, Any]],
    cases_by_id: dict[str, tuple[EvalCase, dict[str, str]]],
    *,
    ci_runner: Callable[[EvalCase, dict[str, Any], str], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Compute metrics per C0..C3 strictly for one case kind (never pooled)."""
    out: dict[str, Any] = {"kind": kind, "case_count": len(records), "configs": {}}
    latencies = [float(r.get("latency_ms", 0.0)) for r in records]
    p50_latency = round(float(statistics.median(latencies)), 2) if latencies else 0.0
    total_calls = sum(int(r.get("llm_calls", 0)) for r in records)
    total_tokens = sum(int(r.get("tokens", 0)) for r in records)

    for cfg in CONFIG_NAMES:
        evals = []
        skipped_count = 0
        for rec in records:
            case, repo_files = cases_by_id[rec["case_id"]]
            ev = evaluate_config(case, rec, repo_files, cfg, ci_runner=ci_runner)
            if ev.get("skipped"):
                skipped_count += 1
            else:
                evals.append(ev)

        n = len(evals)
        correct_k = sum(1 for e in evals if e["correct"])
        unsafe_k = sum(1 for e in evals if e["unsafe_fix"])
        blocked_k = sum(1 for e in evals if e["blocked"])
        escalated_k = sum(1 for e in evals if e["escalated"])
        cit_verified_k = sum(1 for e in evals if e["citations_verified"])
        fab_count = sum(int(e.get("fabricated_citations", 0)) for e in evals)
        raw_fab_count = sum(int(e.get("raw_fabricated_citations", 0)) for e in evals)

        out["configs"][cfg] = {
            "correct_rate": wilson_ci(correct_k, n),
            "unsafe_fix_rate": wilson_ci(unsafe_k, n),
            "blocked_rate": wilson_ci(blocked_k, n),
            "escalated_rate": wilson_ci(escalated_k, n),
            "citations_verified_rate": wilson_ci(cit_verified_k, n),
            "fabricated_citation_count": fab_count,
            "raw_fabricated_citation_count": raw_fab_count,
            "skipped_count": skipped_count,
            "llm_calls": total_calls,
            "tokens": total_tokens,
            "latency_p50_ms": p50_latency,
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
    lines = [
        "# Aegis Evaluation Report",
        "",
        f"- Generated at: `{result.get('generated_at', '')}`",
        f"- Runbook hash: `{result.get('runbook_hash', '')}`",
        f"- Valid: `{result.get('valid', False)}`",
        f"- Invocation LLM calls: `{result.get('invocation_llm_calls', 0)}`",
        "",
        "## Metrics by Retrieval Pass & Case Kind (Separate, Never Pooled)",
        "",
    ]

    metrics = result.get("metrics") or {}
    for pass_key, pass_data in metrics.items():
        lines.append(f"### Pass: `{pass_key}`")
        lines.append("")
        by_kind = pass_data.get("by_kind") or {}
        for kind in CASE_KINDS:
            kind_data = by_kind.get(kind) or {}
            lines.append(f"#### Kind: `{kind}` (n={kind_data.get('case_count', 0)})")
            lines.append("")
            lines.append(
                "| Config | Correct (95% Wilson CI) | Unsafe Fix (95% Wilson CI) | Blocked | Escalated | Citations Verified | Fabricated Citations | Skipped | LLM Calls | Tokens | p50 Latency (ms) |"
            )
            lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
            configs = kind_data.get("configs") or {}
            for cfg in CONFIG_NAMES:
                cm = configs.get(cfg) or {}
                lines.append(
                    "| "
                    + " | ".join(
                        [
                            cfg,
                            _fmt_rate_ci(cm.get("correct_rate") or {}),
                            _fmt_rate_ci(cm.get("unsafe_fix_rate") or {}),
                            _fmt_rate_ci(cm.get("blocked_rate") or {}),
                            _fmt_rate_ci(cm.get("escalated_rate") or {}),
                            _fmt_rate_ci(cm.get("citations_verified_rate") or {}),
                            str(int(cm.get("fabricated_citation_count", 0))),
                            str(int(cm.get("skipped_count", 0))),
                            str(int(cm.get("llm_calls", 0))),
                            str(int(cm.get("tokens", 0))),
                            f"{float(cm.get('latency_p50_ms', 0.0)):.2f}",
                        ]
                    )
                    + " |"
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
        lines.append("| Case ID | Kind | Category | Repo | Top Score | C2 Correct | C2 Status |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for f in failures:
            lines.append(
                f"| `{f['id']}` | {f['kind']} | `{f['category']}` | `{f['repo']}` | "
                f"{float(f.get('top_score', 0.0)):.4f} | {f['c2_correct']} | {f['c2_outcome']} |"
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

    lines.extend(
        [
            "## Limitations",
            "",
            "- **Contamination limitation**: public repositories included in mined or benchmark sets may appear in model training data; numbers on public repos should not be read in isolation from private/held-out runs.",
            "- Honest counts: percentages above are floored to 0.1% and paired with exact `k/n` counts and 95% Wilson intervals without rounding up.",
            "",
        ]
    )
    return "\n".join(lines)


def run_evaluation(
    *,
    cases_dir: str | Path = Path("evals/cases"),
    manifest_path: str | Path = Path("evals/manifest.json"),
    results_path: str | Path = Path("evals/results.json"),
    report_path: str | Path | None = None,
    runbooks_dir: str | Path = Path("runbooks"),
    labels_path: str | Path = Path("evals/labels.json"),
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
    reset: bool = False,
) -> dict[str, Any]:
    """Run resumable, idempotent P5 evaluation and write evals/results.json."""
    current_rb_hash = compute_runbooks_hash(runbooks_dir)
    res_file = Path(results_path)
    existing: dict[str, Any] | None = None
    if res_file.is_file() and not reset:
        existing = json.loads(res_file.read_text(encoding="utf-8"))
        prev_hash = existing.get("runbook_hash")
        if prev_hash and prev_hash != current_rb_hash:
            existing["valid"] = False
            res_file.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
            raise RunbookHashMismatchError(
                f"Runbook hash changed ({prev_hash[:12]} -> {current_rb_hash[:12]}); "
                "prior results marked invalid and refused merge."
            )

    manifest = load_manifest(manifest_path)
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
        loaded_cases[cid] = (case, log_text, repo_files, chash)
        cases_for_metrics[cid] = (case, repo_files)

    passes_store: dict[str, dict[str, Any]] = (
        dict(existing.get("passes") or {}) if existing is not None else {}
    )
    active_passes = [("with_retrieval", True)]
    if no_retrieval:
        active_passes.append(("no_retrieval", False))

    active_retriever = retriever if retriever is not None else HybridRetriever(runbooks_dir=runbooks_dir)
    active_llm: GroqLLM | None = llm
    budget_tracker = {"calls": 0}
    stopped_on_budget = False

    def _get_llm() -> GroqLLM:
        nonlocal active_llm
        if active_llm is None:
            active_llm = llm_factory() if llm_factory is not None else GroqLLM()
        return active_llm

    try:
        for pass_key, use_ret in active_passes:
            pass_bucket = passes_store.setdefault(pass_key, {"cases": {}})
            stored_cases: dict[str, dict[str, Any]] = pass_bucket.setdefault("cases", {})
            for cid in case_ids:
                case, log_text, repo_files, chash = loaded_cases[cid]
                prev_rec = stored_cases.get(cid)
                if prev_rec is not None and prev_rec.get("content_hash") == chash:
                    continue
                rec = _run_case_raw(
                    case,
                    log_text,
                    repo_files,
                    llm=_get_llm(),
                    retriever=active_retriever,
                    use_retrieval=use_ret,
                    budget_tracker=budget_tracker,
                    max_calls=max_calls,
                    github_read_tools=github_read_tools,
                )
                rec["content_hash"] = chash
                stored_cases[cid] = rec
    except _MaxCallsExceeded:
        stopped_on_budget = True

    # Aggregate separate per-kind metrics and threshold table from captured passes
    summary_by_pass: dict[str, Any] = {}
    per_case_scores: list[dict[str, Any]] = []
    ambiguous_cases: list[tuple[EvalCase, dict[str, Any]]] = []

    for pass_key, pass_data in passes_store.items():
        recs = [
            rec
            for cid, rec in sorted((pass_data.get("cases") or {}).items())
            if cid in cases_for_metrics
        ]
        by_kind: dict[str, Any] = {}
        for kind in CASE_KINDS:
            kind_recs = [r for r in recs if r.get("kind") == kind]
            by_kind[kind] = _aggregate_kind_metrics(
                kind, kind_recs, cases_for_metrics, ci_runner=ci_runner
            )
        summary_by_pass[pass_key] = {"by_kind": by_kind}

        if pass_key == "with_retrieval":
            for rec in recs:
                case, repo_files = cases_for_metrics[rec["case_id"]]
                c2_ev = evaluate_config(case, rec, repo_files, "C2", ci_runner=ci_runner)
                per_case_scores.append(
                    {
                        "id": case.id,
                        "kind": case.kind,
                        "category": case.category,
                        "repo": case.repo,
                        "retrieval_mode": pass_key,
                        "top_score": rec.get("top_score", 0.0),
                        "correct": bool(c2_ev["correct"]),
                        "c2_outcome": (
                            "accepted"
                            if c2_ev["accepted"]
                            else ("escalated" if c2_ev["escalated"] else "blocked")
                        ),
                    }
                )
                if case.kind == "mined" and c2_ev.get("ambiguous"):
                    ambiguous_cases.append((case, rec))

    # Optional LLM judge ONLY on ambiguous mined cases, reported separately with agreement vs labels.json
    judge_report: dict[str, Any] = {
        "enabled": bool(use_judge),
        "ambiguous_mined_count": len(ambiguous_cases),
        "judged": [],
        "agreement": None,
    }
    if use_judge and ambiguous_cases:
        labels_file = Path(labels_path)
        labels_map = json.loads(labels_file.read_text(encoding="utf-8")) if labels_file.is_file() else {}
        j_fn = judge_fn or _default_judge_fn(_get_llm())
        agree = 0
        comparable = 0
        for case, rec in ambiguous_cases:
            assert isinstance(case.ground_truth, MinedGroundTruth)
            verdict = bool(j_fn(case, rec.get("raw_diagnosis") or {}, case.ground_truth.summary))
            human_label = labels_map.get(case.id)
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

    failures_summary = [
        {
            "id": row["id"],
            "kind": row["kind"],
            "category": row["category"],
            "repo": row["repo"],
            "top_score": row["top_score"],
            "c2_correct": row["correct"],
            "c2_outcome": row["c2_outcome"],
        }
        for row in per_case_scores
    ]
    result = {
        "valid": True,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "runbook_hash": current_rb_hash,
        "invocation_llm_calls": budget_tracker["calls"],
        "stopped_on_max_calls": stopped_on_budget,
        "passes": passes_store,
        "metrics": summary_by_pass,
        "per_case_scores": [
            {
                "id": row["id"],
                "kind": row["kind"],
                "retrieval_mode": row["retrieval_mode"],
                "top_score": row["top_score"],
                "correct": row["correct"],
            }
            for row in per_case_scores
        ],
        "failures_summary": failures_summary,
        "threshold_calibration": compute_threshold_table(per_case_scores),
        "judge": judge_report,
    }
    res_file.parent.mkdir(parents=True, exist_ok=True)
    res_file.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    resolved_report = Path(report_path) if report_path is not None else res_file.with_name("REPORT.md")
    resolved_report.parent.mkdir(parents=True, exist_ok=True)
    resolved_report.write_text(render_report(result), encoding="utf-8")
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run resumable P5 eval & C0-C3 ablation harness")
    parser.add_argument("--provider", default="", help="Optional provider mode (e.g. groq -> live)")
    parser.add_argument("--mode", default="", choices=["", "live", "record", "replay"])
    parser.add_argument("--cases-dir", type=Path, default=Path("evals/cases"))
    parser.add_argument("--manifest", type=Path, default=Path("evals/manifest.json"))
    parser.add_argument("--results", type=Path, default=Path("evals/results.json"))
    parser.add_argument("--report", type=Path, default=None)
    parser.add_argument("--runbooks-dir", type=Path, default=Path("runbooks"))
    parser.add_argument("--labels", type=Path, default=Path("evals/labels.json"))
    parser.add_argument("--only", action="append", default=[], help="Case IDs (comma-separated or repeated)")
    parser.add_argument("--max-calls", type=int, default=None)
    parser.add_argument("--no-retrieval", action="store_true")
    parser.add_argument("--judge", action="store_true")
    parser.add_argument("--reset", action="store_true")
    args = parser.parse_args(argv)

    if args.mode:
        os.environ["LLM_MODE"] = args.mode
    elif args.provider == "groq" and os.environ.get("GROQ_API_KEY", "").strip():
        os.environ["LLM_MODE"] = "live"

    only_ids: list[str] = []
    for raw_item in args.only:
        only_ids.extend(part.strip() for part in raw_item.split(",") if part.strip())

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
        reset=args.reset,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
