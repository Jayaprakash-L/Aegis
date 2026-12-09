"""Read-only diagnostic script explaining zero-edit / empty-patch eval cases (zero LLM calls)."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Sequence

import httpx

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from eka_core.context import (
    extract_candidate_paths,
    extract_failing_test_id,
    extract_first_traceback_frame,
)
from eka_core.graph import gather_context
from eka_core.patchguard import _norm_diff_path
from eka_core.tools import DEFAULT_GITHUB_API_URL, DEFAULT_TIMEOUT
from evals.schema import MinedGroundTruth, load_case


def _is_file_mentioned_in_log(rel_path: str, log_text: str) -> bool:
    if not rel_path or not log_text:
        return False
    norm_path = _norm_diff_path(rel_path)
    norm_log = log_text.replace("\\", "/")
    if norm_path in norm_log:
        return True
    basename = Path(norm_path).name
    return bool(basename and basename in log_text)


def make_contents_checker(
    *,
    http_client: httpx.Client | None = None,
    token: str | None = None,
    base_url: str | None = None,
    offline: bool = False,
) -> Callable[[str, str, str, dict[str, str]], tuple[bool, int | None, str]]:
    """Return a function (repo, sha, path, local_files) -> (readable, http_status, error_detail)."""
    tok = (token if token is not None else os.environ.get("GITHUB_TOKEN", "")).strip()
    resolved_base = (base_url or os.environ.get("GITHUB_API_URL") or DEFAULT_GITHUB_API_URL).rstrip("/")

    def _check(repo: str, sha: str, path: str, local_files: dict[str, str]) -> tuple[bool, int | None, str]:
        clean = _norm_diff_path(path)
        if clean in {_norm_diff_path(k) for k in local_files}:
            if offline:
                return True, 200, ""
        if offline or not repo or "/" not in repo or not sha:
            return clean in {_norm_diff_path(k) for k in local_files}, None, ""

        url = f"{resolved_base}/repos/{repo}/contents/{clean}"
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        try:
            if http_client is not None:
                resp = http_client.get(url, headers=headers, params={"ref": sha}, timeout=DEFAULT_TIMEOUT)
            else:
                with httpx.Client(timeout=DEFAULT_TIMEOUT) as client:
                    resp = client.get(url, headers=headers, params={"ref": sha})
            if resp.status_code < 400:
                return True, resp.status_code, ""
            return False, resp.status_code, f"HTTP {resp.status_code}"
        except httpx.HTTPError as exc:
            return False, None, exc.__class__.__name__

    return _check


def diagnose_case(
    case_id: str,
    rec: dict[str, Any],
    *,
    cases_dir: str | Path = Path("evals/cases"),
    contents_checker: Callable[[str, str, str, dict[str, str]], tuple[bool, int | None, str]] | None = None,
) -> dict[str, Any]:
    """Produce read-only diagnostic record for one stored eval case record (zero LLM calls)."""
    case, full_log, local_files = load_case(case_id, cases_dir=cases_dir)
    compacted_log = str(rec.get("compacted_log") or "")
    raw_dx = rec.get("raw_diagnosis") or {}
    edits = list(raw_dx.get("edits") or [])
    edits_empty = len(edits) == 0

    stored_read_files = {_norm_diff_path(k): v for k, v in (rec.get("read_files") or {}).items()}
    for note in rec.get("notes") or []:
        if isinstance(note, dict) and note.get("tool") == "read_file":
            p = _norm_diff_path(str((note.get("args") or {}).get("path", "")))
            if p and note.get("out"):
                stored_read_files.setdefault(p, str(note["out"]))

    norm_local = {_norm_diff_path(k): v for k, v in local_files.items()}
    read_errors: list[dict[str, Any]] = []
    seen_errors: set[tuple[str, int | None, str]] = set()

    def _add_err(path: str, status_code: int | None, detail: str) -> None:
        key = (path, status_code, detail)
        if key not in seen_errors:
            seen_errors.add(key)
            read_errors.append({"path": path, "http_status": status_code, "detail": detail})

    for note in rec.get("notes") or []:
        if isinstance(note, dict) and note.get("tool") == "read_file" and not note.get("out"):
            p = _norm_diff_path(str((note.get("args") or {}).get("path", "")))
            if p:
                _add_err(p, None, "empty tool output in stored notes")

    checker = contents_checker or make_contents_checker(offline=True)

    # Replay deterministic gather_context (0 LLM calls) and track prefetch + HTTP errors
    accepted_cands, _rejected = extract_candidate_paths(case.step, compacted_log)

    def _prefetch_reader(path: str) -> str:
        clean = _norm_diff_path(path)
        if clean in norm_local:
            return norm_local[clean]
        if clean in stored_read_files:
            return stored_read_files[clean]
        ok, status_code, detail = checker(case.repo, case.failing_sha, clean, local_files)
        if not ok:
            _add_err(clean, status_code, detail or "not found")
            raise FileNotFoundError(clean)
        return norm_local.get(clean, stored_read_files.get(clean, ""))

    gc_out = gather_context(
        {"step": case.step, "log": compacted_log, "notes": []},
        {"configurable": {"deps": SimpleNamespace(sanitize=lambda s: s, tools={"read_file": _prefetch_reader})}},
    )
    gc_trace = (gc_out.get("trace") or [{}])[0]
    prefetched = list(gc_trace.get("files") or [])

    # Check each ground-truth fix file for contents readability at failing_sha and whether agent read it
    gt_files: list[str] = []
    if isinstance(case.ground_truth, MinedGroundTruth):
        gt_files = list(case.ground_truth.files)

    gt_checks: list[dict[str, Any]] = []
    for gt_path in gt_files:
        clean_gt = _norm_diff_path(gt_path)
        readable, status_code, detail = checker(case.repo, case.failing_sha, clean_gt, local_files)
        if not readable and status_code is not None:
            _add_err(clean_gt, status_code, detail)
        agent_read = clean_gt in stored_read_files
        gt_checks.append(
            {
                "path": gt_path,
                "readable_at_failing_sha": readable,
                "http_status": status_code,
                "agent_read": agent_read,
            }
        )

    failing_test_id = extract_failing_test_id(full_log)
    first_tb_frame = extract_first_traceback_frame(full_log)
    fix_mentioned = any(_is_file_mentioned_in_log(p, full_log) for p in gt_files) if gt_files else False

    return {
        "case_id": case.id,
        "kind": case.kind,
        "category": case.category,
        "repo": case.repo,
        "failing_sha": case.failing_sha,
        "prefetched_files": prefetched,
        "candidate_paths": accepted_cands,
        "read_errors": read_errors,
        "ground_truth_files": gt_checks,
        "compacted_log_length": len(compacted_log),
        "failing_test_id": failing_test_id,
        "contains_failing_test_id": (failing_test_id in compacted_log) if failing_test_id else None,
        "first_traceback_frame": first_tb_frame,
        "contains_first_traceback_frame": (first_tb_frame in compacted_log) if first_tb_frame else None,
        "root_cause": str(raw_dx.get("root_cause") or ""),
        "edits_empty": edits_empty,
        "stated_reason": str(rec.get("reason") or raw_dx.get("reason") or ""),
        "fix_file_mentioned_in_log": fix_mentioned,
    }


def summarize_diagnoses(rows: Sequence[dict[str, Any]]) -> dict[str, int]:
    """Compute counts of context failures, conservative empty-edit cases, and unmentioned fix files."""
    no_gt_read = 0
    gt_read_empty_edits = 0
    fix_unmentioned = 0

    for row in rows:
        gt_files = row.get("ground_truth_files") or []
        if not gt_files:
            continue
        any_gt_read = any(bool(g.get("agent_read")) for g in gt_files)
        if not any_gt_read:
            no_gt_read += 1
        elif row.get("edits_empty"):
            gt_read_empty_edits += 1
        if not row.get("fix_file_mentioned_in_log"):
            fix_unmentioned += 1

    return {
        "total_cases": len(rows),
        "empty_edits_cases": sum(1 for r in rows if r.get("edits_empty")),
        "no_gt_fix_file_read_context_failure": no_gt_read,
        "gt_fix_file_read_but_empty_edits_model_conservative": gt_read_empty_edits,
        "fix_file_not_mentioned_in_log": fix_unmentioned,
    }


def run_diagnose(
    *,
    results_path: str | Path = Path("evals/results.json"),
    cases_dir: str | Path = Path("evals/cases"),
    pass_key: str = "with_retrieval",
    http_client: httpx.Client | None = None,
    offline: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Load stored results.json and diagnose every case read-only (0 LLM calls)."""
    results = json.loads(Path(results_path).read_text(encoding="utf-8"))
    cases_map = ((results.get("passes") or {}).get(pass_key) or {}).get("cases") or {}
    checker = make_contents_checker(http_client=http_client, offline=offline)
    rows: list[dict[str, Any]] = []
    for cid in sorted(cases_map):
        if not (Path(cases_dir) / cid / "case.json").is_file():
            continue
        rows.append(
            diagnose_case(
                cid,
                cases_map[cid],
                cases_dir=cases_dir,
                contents_checker=checker,
            )
        )
    summary = summarize_diagnoses(rows)
    return rows, summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Diagnose zero-edit cases from stored evals (0 LLM calls)")
    parser.add_argument("--results", type=Path, default=Path("evals/results.json"))
    parser.add_argument("--cases-dir", type=Path, default=Path("evals/cases"))
    parser.add_argument("--pass-key", default="with_retrieval")
    parser.add_argument("--offline", action="store_true", help="Skip live GitHub contents API HTTP checks")
    args = parser.parse_args(argv)

    rows, summary = run_diagnose(
        results_path=args.results,
        cases_dir=args.cases_dir,
        pass_key=args.pass_key,
        offline=args.offline,
    )
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))
    print(f"SUMMARY: {json.dumps(summary, ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
