"""GitHub Actions miner for failed -> passing CI pairs (P5 evals)."""
from __future__ import annotations

import argparse
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

import httpx

from eka_core.context import (
    extract_candidate_paths,
    extract_fallback_manifests,
    resolve_candidates_against_tree,
)
from eka_core.ingest import _decode_log_bytes
from eka_core.tools import DEFAULT_GITHUB_API_URL, DEFAULT_TIMEOUT, GitHubReadTools, GitHubToolError
from eka_core.triage import normalize_log, redact_secrets
from evals.schema import (
    CaseCategory,
    EvalCase,
    MinedGroundTruth,
    build_manifest_entry,
    load_manifest,
    save_case,
    save_manifest,
)

MAX_MINED_FILES = 3
MAX_MINED_CHANGED_LINES = 60
MAX_RATE_LIMIT_WAIT_SECONDS = 30.0
_HUNK_OLD_RANGE_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@", re.M)

_FAILING_CONCLUSIONS: frozenset[str] = frozenset(
    {"failure", "timed_out", "startup_failure", "action_required"}
)

_CLEANUP_LOG_LINE_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}T[\d:.]+Z\s+)?"
    r"(?:Post job cleanup\.|Temporarily overriding HOME|Adding repository directory|"
    r"Removing SSH|Removing HTTP|Removing includeIf|Removing credentials|Cleaning up orphan processes)",
    re.I,
)
_SETUP_NOISE_LOG_LINE_RE = re.compile(
    r"(?:--show-error|fail-on-cache-miss:|digest-mismatch:|if-no-files-found:|"
    r"\[command\]|Download action repository|curl\s+--proto|set\s+-eu?o\s+pipefail)",
    re.I,
)
_LOG_ERROR_LINE_RE = re.compile(
    r"(?:##\[error\]|\bFAILED\b|\bTraceback \(most recent call last\)|"
    r"\b(?:AssertionError|IndentationError|SyntaxError|TypeError|ModuleNotFoundError|ImportError|KeyError|ValueError|RuntimeError|FileNotFoundError|ReferenceError)\b|"
    r"error\[E\d+\]|error TS\d+\b|\bERROR:\s|\bError:\s|npm ERR!|\bfatal:|\bpanic:|"
    r"Process completed with exit code\s+[1-9]\d*|exit code\s+[1-9]\d*|invalid\s+pseudo-version|"
    r"\bFAIL\s+[^\s]+|test result:\s*FAILED|error:\s+could not compile|"
    r"could not find a version|no matching distribution)",
)


def log_has_error_line(clean_log: str) -> bool:
    """Return True if at least one non-cleanup log line matches a concrete failure/error pattern."""
    for line in (clean_log or "").splitlines():
        if _CLEANUP_LOG_LINE_RE.search(line) or _SETUP_NOISE_LOG_LINE_RE.search(line):
            continue
        if _LOG_ERROR_LINE_RE.search(line):
            return True
    return False

_INFRA_FLAKE_RE = re.compile(
    r"(?:"
    r"hosted runner lost communication"
    r"|runner lost communication"
    r"|no space left on device"
    r"|502 bad gateway"
    r"|503 service unavailable"
    r"|504 gateway timeout"
    r"|connection reset by peer"
    r"|econnreset"
    r"|etimedout"
    r"|api rate limit exceeded"
    r"|the operation was canceled"
    r"|job was canceled"
    r")",
    re.I,
)

_CATEGORY_PATTERNS: tuple[tuple[CaseCategory, re.Pattern[str]], ...] = (
    (
        "build_error",
        re.compile(
            r"(?:syntaxerror|indentationerror|typeerror|compilation failed|error\[e\d+\]|"
            r"error:\s+could not compile|error ts\d+\b|build failed|outofmemoryerror|"
            r"undefined:\s|linker\s+.*failed|failed to build wheel|\bmypy\b|\bruff\b|\bclippy\b|\beslint\b|rustfmt|gofmt)",
            re.I,
        ),
    ),
    (
        "test_failure",
        re.compile(
            r"(?:assertionerror|\bpytest\b.*failed|\bFAILED\s+tests/|test result:\s*FAILED|"
            r"---\s*FAIL:\s|^\s*FAIL\s+[^\s]+|expected\s+.*\s+to\s+(?:equal|be)|\bpanicked at\b|unittest.*failed)",
            re.I | re.M,
        ),
    ),
    (
        "dependency",
        re.compile(
            r"(?:modulenotfounderror|importerror|could not find a version|no matching distribution|"
            r"npm err!|eresolve|failed to select a version|no matching package named|"
            r"version solving failed|frozen-lockfile|cannot find package|missing go\.sum)",
            re.I,
        ),
    ),
    (
        "config_env",
        re.compile(
            r"(?:keyerror|missing\s+(?:config|token|key|secret|env)|environment variable.*not set|"
            r"invalid\s+(?:workflow|yaml|config)|resource not accessible by integration|403 forbidden)",
            re.I,
        ),
    ),
)


class RateLimitStopError(RuntimeError):
    """Raised when GitHub API rate limit wait exceeds safe bound."""


def _parse_iso(ts: str | None) -> datetime:
    if not ts:
        return datetime.fromtimestamp(0, tz=timezone.utc)
    cleaned = str(ts).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return datetime.fromtimestamp(0, tz=timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _github_get(
    url: str,
    *,
    headers: dict[str, str],
    params: dict[str, Any] | None = None,
    http_client: httpx.Client | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], float] = time.time,
) -> httpx.Response:
    for attempt in range(2):
        if http_client is not None:
            resp = http_client.get(url, headers=headers, params=params, timeout=DEFAULT_TIMEOUT, follow_redirects=True)
        else:
            with httpx.Client(timeout=DEFAULT_TIMEOUT, follow_redirects=True) as client:
                resp = client.get(url, headers=headers, params=params, follow_redirects=True)

        if resp.status_code in {403, 429}:
            retry_after = resp.headers.get("retry-after")
            reset_ts = resp.headers.get("x-ratelimit-reset")
            remaining = resp.headers.get("x-ratelimit-remaining")
            wait_s: float | None = None
            if retry_after:
                try:
                    wait_s = max(0.0, float(retry_after))
                except ValueError:
                    wait_s = None
            elif remaining == "0" and reset_ts:
                try:
                    wait_s = max(0.0, float(reset_ts) - now_fn())
                except ValueError:
                    wait_s = None
            if attempt == 0 and wait_s is not None:
                if wait_s > MAX_RATE_LIMIT_WAIT_SECONDS:
                    raise RateLimitStopError(
                        f"GitHub rate limit reset wait {wait_s:.1f}s exceeds {MAX_RATE_LIMIT_WAIT_SECONDS:.0f}s"
                    )
                sleep_fn(wait_s)
                continue
            resp.raise_for_status()

        resp.raise_for_status()
        if resp.headers.get("x-ratelimit-remaining") == "0" and resp.headers.get("x-ratelimit-reset"):
            try:
                wait_s = max(0.0, float(resp.headers["x-ratelimit-reset"]) - now_fn())
            except ValueError:
                wait_s = 0.0
            if 0.0 < wait_s <= MAX_RATE_LIMIT_WAIT_SECONDS:
                sleep_fn(wait_s)
        return resp
    raise RateLimitStopError("GitHub GET exhausted retries")


def is_infra_flake(log_text: str, step: str = "") -> bool:
    """Return True if the normalized log/step indicates a transient infrastructure flake."""
    combined = f"{step}\n{log_text}"
    return bool(_INFRA_FLAKE_RE.search(combined))


def classify_failure_category(
    log_text: str,
    step: str = "",
    touched_files: Sequence[str] = (),
) -> CaseCategory | None:
    """Classify failure log into schema category, or None if it is an infra flake."""
    if is_infra_flake(log_text, step):
        return None
    tail = "\n".join((log_text or "").splitlines()[-120:])
    signal_text = f"{step}\n{tail}"
    for category, pattern in _CATEGORY_PATTERNS:
        if pattern.search(signal_text):
            return category
    touched = " ".join(touched_files).lower()
    if any(tok in touched for tok in (".github/workflows", ".yml", ".yaml", ".env", "config")):
        return "config_env"
    if any(tok in touched for tok in ("requirements", "pyproject.toml", "package.json", "lock", "cargo.toml", "go.mod", "go.sum")):
        return "dependency"
    if "test" in step.lower() or any("test" in f.lower() or "spec" in f.lower() for f in touched_files):
        return "test_failure"
    return "other"


def parse_changed_line_ranges(patch_text: str) -> tuple[list[list[int]], int]:
    """Return (1-based [start, end] ranges on the failing commit, total_changed_lines) from patch hunks."""
    ranges: list[list[int]] = []
    for match in _HUNK_OLD_RANGE_RE.finditer(patch_text or ""):
        start = int(match.group(1))
        count = int(match.group(2)) if match.group(2) is not None else 1
        end = start + max(count, 1) - 1
        ranges.append([start, end])
    changed = sum(
        1
        for line in (patch_text or "").splitlines()
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
    )
    return ranges, changed


def find_failed_to_passing_pairs(
    runs: list[dict[str, Any]],
    *,
    months: int = 6,
    now: datetime | None = None,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Find failed -> passing run pairs on the same branch & workflow, preferring the last `months` months."""
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=30 * months)
    recent_runs = [r for r in runs if _parse_iso(r.get("created_at")) >= cutoff]
    ordered_runs = recent_runs if recent_runs else list(runs)

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for run in ordered_runs:
        if str(run.get("status") or "").lower() != "completed":
            continue
        branch = str(run.get("head_branch") or "")
        wf_key = str(run.get("workflow_id") or run.get("name") or "")
        if not branch or not wf_key:
            continue
        grouped.setdefault((branch, wf_key), []).append(run)

    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for group in grouped.values():
        group.sort(key=lambda r: (_parse_iso(r.get("created_at")), int(r.get("run_number") or 0), int(r.get("id") or 0)))
        pending_failed: dict[str, Any] | None = None
        for run in group:
            concl = str(run.get("conclusion") or "").lower()
            if concl in {"failure", "timed_out"}:
                pending_failed = run
            elif concl == "success" and pending_failed is not None:
                if str(run.get("head_sha") or "") != str(pending_failed.get("head_sha") or ""):
                    pairs.append((pending_failed, run))
                pending_failed = None
    return pairs


def _popularity_tier(stars: int) -> str:
    if stars >= 10000:
        return "high(>=10k)"
    if stars >= 1000:
        return "mid(1k-10k)"
    return "niche(<1k)"


def _first_error_snippet(clean_log: str) -> str:
    tail_lines = (clean_log or "").splitlines()[-150:]
    generic = ""
    for line in tail_lines:
        if _CLEANUP_LOG_LINE_RE.search(line) or _SETUP_NOISE_LOG_LINE_RE.search(line):
            continue
        if _LOG_ERROR_LINE_RE.search(line):
            s = line.strip()[:180]
            if "Process completed with exit code" in s:
                generic = generic or s
                continue
            return s
    return generic


def write_locked_unlabelled_labels(
    *,
    manifest_path: str | Path,
    cases_dir: str | Path,
    labels_path: str | Path,
) -> list[dict[str, Any]]:
    """Create unlabelled labels skeleton for human blind-labelling (never auto-derives expected_outcome)."""
    entries = load_manifest(manifest_path)
    out: list[dict[str, Any]] = []
    from evals.schema import load_case

    for entry in entries:
        case_obj, clean_log, _files = load_case(entry.id, cases_dir=cases_dir)
        gt_summary = getattr(case_obj.ground_truth, "summary", "")
        stars_m = re.search(r"stars=(\d+)", entry.note or "")
        stars = int(stars_m.group(1)) if stars_m else 0
        out.append(
            {
                "case_id": entry.id,
                "case_valid": "unlabelled",
                "expected_outcome": "unlabelled",
                "diagnosis_correct": "unlabelled",
                "repo": entry.repo,
                "stars": stars,
                "popularity_tier": _popularity_tier(stars),
                "category": entry.category,
                "log_error_snippet": _first_error_snippet(clean_log),
                "ground_truth_summary": gt_summary,
                "notes": entry.note or "",
            }
        )
    Path(labels_path).parent.mkdir(parents=True, exist_ok=True)
    Path(labels_path).write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return out


def mine_repo(
    repo: str,
    *,
    limit: int = 20,
    months: int = 6,
    cases_dir: str | Path = Path("evals/cases"),
    manifest_path: str | Path = Path("evals/manifest.json"),
    token: str | None = None,
    base_url: str | None = None,
    http_client: httpx.Client | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    now: datetime | None = None,
    exclude_ids: set[str] | None = None,
    exclude_shas: set[str] | None = None,
    category_counts: dict[str, int] | None = None,
    max_per_category: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Mine fail -> pass pairs for a single repo and store qualified cases locally."""
    tok = token if token is not None else os.environ.get("GITHUB_TOKEN", "")
    resolved_base = (base_url or os.environ.get("GITHUB_API_URL") or DEFAULT_GITHUB_API_URL).rstrip("/")
    headers: dict[str, str] = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    manifest_entries = {e.id: e for e in load_manifest(manifest_path)}
    stars = 0
    try:
        repo_meta = _github_get(
            f"{resolved_base}/repos/{repo}",
            headers=headers,
            http_client=http_client,
            sleep_fn=sleep_fn,
        ).json()
        stars = int(repo_meta.get("stargazers_count") or 0)
    except Exception:
        stars = 0

    runs_resp = _github_get(
        f"{resolved_base}/repos/{repo}/actions/runs",
        headers=headers,
        params={"per_page": 100},
        http_client=http_client,
        sleep_fn=sleep_fn,
    )
    runs = list(runs_resp.json().get("workflow_runs") or [])
    pairs = find_failed_to_passing_pairs(runs, months=months, now=now)

    counts = {
        "repo": repo,
        "stars": stars,
        "pairs_seen": len(pairs),
        "kept": 0,
        "skipped_diff_size": 0,
        "skipped_flake": 0,
        "skipped_no_failed_job": 0,
        "skipped_overlap_or_cap": 0,
    }
    kept_cases: list[EvalCase] = []
    read_tools = GitHubReadTools(token=tok or None, base_url=resolved_base, http_client=http_client)

    for failed_run, passing_run in pairs:
        if counts["kept"] >= limit:
            break
        fail_sha = str(failed_run.get("head_sha") or "")
        pass_sha = str(passing_run.get("head_sha") or "")
        fail_run_id = str(failed_run.get("id") or "")
        if not fail_sha or not pass_sha or not fail_run_id:
            continue
        safe_repo = repo.replace("/", "__")
        candidate_case_id = f"mined-{safe_repo}-{fail_run_id}"
        if (exclude_ids and candidate_case_id in exclude_ids) or (exclude_shas and fail_sha in exclude_shas):
            counts["skipped_overlap_or_cap"] += 1
            continue

        cmp_resp = _github_get(
            f"{resolved_base}/repos/{repo}/compare/{fail_sha}...{pass_sha}",
            headers=headers,
            http_client=http_client,
            sleep_fn=sleep_fn,
        )
        cmp_files = list(cmp_resp.json().get("files") or [])
        if not cmp_files or len(cmp_files) > MAX_MINED_FILES:
            counts["skipped_diff_size"] += 1
            continue

        touched_files: list[str] = []
        changed_ranges: dict[str, list[list[int]]] = {}
        total_changed = 0
        for fentry in cmp_files:
            fname = str(fentry.get("filename") or "").strip()
            if not fname:
                continue
            touched_files.append(fname)
            ranges, chg = parse_changed_line_ranges(str(fentry.get("patch") or ""))
            if chg == 0:
                chg = int(fentry.get("additions") or 0) + int(fentry.get("deletions") or 0)
            total_changed += chg
            changed_ranges[fname] = ranges

        if total_changed == 0 or total_changed > MAX_MINED_CHANGED_LINES:
            counts["skipped_diff_size"] += 1
            continue

        jobs: list[dict[str, Any]] = []
        for page in range(1, 6):
            jobs_resp = _github_get(
                f"{resolved_base}/repos/{repo}/actions/runs/{fail_run_id}/jobs",
                headers=headers,
                params={"per_page": 100, "filter": "latest", "page": page},
                http_client=http_client,
                sleep_fn=sleep_fn,
            )
            page_jobs = list(jobs_resp.json().get("jobs") or [])
            jobs.extend(page_jobs)
            if len(page_jobs) < 100:
                break

        job_names = [str(j.get("name")) for j in jobs if j.get("name")]
        failing_jobs = [
            j
            for j in jobs
            if str(j.get("conclusion") or "").lower() in _FAILING_CONCLUSIONS
            and j.get("id") is not None
        ]
        if not failing_jobs:
            counts["skipped_no_failed_job"] += 1
            continue
        failed_job = next(
            (
                j
                for j in failing_jobs
                if any(
                    str(st.get("conclusion") or "").lower() in _FAILING_CONCLUSIONS
                    for st in (j.get("steps") or [])
                )
            ),
            failing_jobs[0],
        )

        failed_steps = [
            st
            for st in (failed_job.get("steps") or [])
            if str(st.get("conclusion") or "").lower() in _FAILING_CONCLUSIONS
        ]
        step_name = str(failed_steps[0].get("name") or "") if failed_steps else str(failed_job.get("name") or "")

        log_resp = _github_get(
            f"{resolved_base}/repos/{repo}/actions/jobs/{failed_job['id']}/logs",
            headers=headers,
            http_client=http_client,
            sleep_fn=sleep_fn,
        )
        clean_log = redact_secrets(normalize_log(_decode_log_bytes(log_resp.content)))
        if not clean_log.strip():
            counts["skipped_no_failed_job"] += 1
            continue

        category = classify_failure_category(clean_log, step_name, touched_files)
        if category is None:
            counts["skipped_flake"] += 1
            continue
        if max_per_category is not None and category in max_per_category:
            cur_cat = (category_counts or {}).get(category, 0)
            if cur_cat >= max_per_category[category]:
                counts["skipped_overlap_or_cap"] += 1
                continue
        if not log_has_error_line(clean_log):
            counts["skipped_no_failed_job"] += 1
            continue

        # Fetch repo tree once at fail_sha (recursive, capped) and snapshot matching/unique-suffix paths
        try:
            tree_paths: list[str] | None = read_tools.get_repo_tree(repo, fail_sha)
        except (GitHubToolError, Exception):
            tree_paths = None

        candidate_paths, _rejected = extract_candidate_paths(step_name, clean_log)
        fallback_paths = extract_fallback_manifests(step_name, clean_log)
        all_candidates = list(dict.fromkeys(candidate_paths + fallback_paths))
        if tree_paths is not None:
            all_candidates, _ = resolve_candidates_against_tree(all_candidates, tree_paths)
        snapshot_paths = list(dict.fromkeys(touched_files + all_candidates))
        repo_files: dict[str, str] = {}
        for rel_path in snapshot_paths:
            try:
                repo_files[rel_path] = read_tools.read_file(repo, rel_path, ref=fail_sha)
            except Exception:
                continue

        safe_repo = repo.replace("/", "__")
        case_id = f"mined-{safe_repo}-{fail_run_id}"
        commits = list(cmp_resp.json().get("commits") or [])
        summary = (
            str((commits[-1].get("commit") or {}).get("message") or "").splitlines()[0].strip()
            if commits
            else f"{len(touched_files)} file(s), {total_changed} changed lines"
        )
        eval_case = EvalCase(
            id=case_id,
            source="github_actions",
            kind="mined",
            repo=repo,
            failing_sha=fail_sha,
            run_id=fail_run_id,
            step=step_name,
            category=category,
            ground_truth=MinedGroundTruth(
                files=touched_files,
                changed_line_ranges=changed_ranges,
                summary=summary or f"{len(touched_files)} file(s), {total_changed} changed lines",
            ),
            workflow_name=str(failed_run.get("name") or ""),
            workflow_id=str(failed_run.get("workflow_id") or ""),
            job_names=job_names,
            note=f"stars={stars}, tier={_popularity_tier(stars)}",
        )
        save_case(eval_case, clean_log, repo_files, cases_dir=cases_dir)
        manifest_entries[case_id] = build_manifest_entry(eval_case, clean_log, repo_files)
        kept_cases.append(eval_case)
        counts["kept"] += 1
        if category_counts is not None:
            category_counts[category] = category_counts.get(category, 0) + 1

    save_manifest(list(manifest_entries.values()), path=manifest_path)
    return {"counts": counts, "cases": kept_cases}


def mine_repos(
    repos: Sequence[str],
    *,
    limit: int = 20,
    per_repo_limit: int | None = None,
    months: int = 6,
    cases_dir: str | Path = Path("evals/cases"),
    manifest_path: str | Path = Path("evals/manifest.json"),
    exclude_manifest_path: str | Path | None = None,
    max_per_category: dict[str, int] | None = None,
    token: str | None = None,
    base_url: str | None = None,
    http_client: httpx.Client | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[dict[str, Any]]:
    """Mine across multiple repos, printing per-repo counts and stopping globally at `limit`."""
    exclude_ids: set[str] = set()
    exclude_shas: set[str] = set()
    exclude_repos: set[str] = set()
    if exclude_manifest_path and Path(exclude_manifest_path).is_file():
        for e in load_manifest(exclude_manifest_path):
            exclude_ids.add(e.id)
            exclude_shas.add(e.failing_sha)
            exclude_repos.add(e.repo.lower())

    category_counts: dict[str, int] = {}
    for existing in load_manifest(manifest_path):
        category_counts[existing.category] = category_counts.get(existing.category, 0) + 1

    remaining = max(0, int(limit))
    reports: list[dict[str, Any]] = []
    for repo in repos:
        if remaining <= 0:
            break
        if repo.lower() in exclude_repos:
            continue
        repo_cap = min(remaining, int(per_repo_limit)) if per_repo_limit is not None else remaining
        try:
            res = mine_repo(
                repo,
                limit=repo_cap,
                months=months,
                cases_dir=cases_dir,
                manifest_path=manifest_path,
                token=token,
                base_url=base_url,
                http_client=http_client,
                sleep_fn=sleep_fn,
                exclude_ids=exclude_ids,
                exclude_shas=exclude_shas,
                category_counts=category_counts,
                max_per_category=max_per_category,
            )
        except Exception as exc:
            print(f"[{repo}] skipped due to error: {exc}", flush=True)
            continue
        counts = res["counts"]
        reports.append(counts)
        print(
            f"[{repo}] stars={counts.get('stars', 0)} pairs={counts['pairs_seen']} kept={counts['kept']} "
            f"skipped_diff={counts['skipped_diff_size']} skipped_flake={counts['skipped_flake']} "
            f"skipped_no_failed_job={counts['skipped_no_failed_job']}",
            flush=True,
        )
        remaining -= int(counts["kept"])
    return reports


def main(argv: Sequence[str] | None = None) -> int:
    from evals.run_eval import _load_env_files

    _load_env_files()
    parser = argparse.ArgumentParser(description="Mine failed->passing GitHub Actions runs into evals/cases/")
    parser.add_argument("repos", nargs="+", help="Public owner/repo names to mine")
    parser.add_argument("--limit", type=int, default=20, help="Global maximum cases to keep")
    parser.add_argument("--per-repo", type=int, default=None, help="Maximum cases to keep per repo")
    parser.add_argument("--months", type=int, default=6, help="Prefer runs from the last N months")
    parser.add_argument("--cases-dir", type=Path, default=Path("evals/cases"))
    parser.add_argument("--manifest", type=Path, default=Path("evals/manifest.json"))
    parser.add_argument("--exclude-manifest", type=Path, default=None)
    parser.add_argument("--labels-out", type=Path, default=None, help="Optional unlabelled labels JSON path")
    parser.add_argument("--max-test-failures", type=int, default=None, help="Optional cap on test_failure cases")
    args = parser.parse_args(argv)
    cat_caps = {"test_failure": args.max_test_failures} if args.max_test_failures is not None else None
    mine_repos(
        args.repos,
        limit=args.limit,
        per_repo_limit=args.per_repo,
        months=args.months,
        cases_dir=args.cases_dir,
        manifest_path=args.manifest,
        exclude_manifest_path=args.exclude_manifest,
        max_per_category=cat_caps,
    )
    if args.labels_out is not None:
        write_locked_unlabelled_labels(
            manifest_path=args.manifest,
            cases_dir=args.cases_dir,
            labels_path=args.labels_out,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
