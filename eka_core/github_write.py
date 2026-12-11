"""GitHub PR write adapter with strict safety switches, defence-in-depth checks, and dry-run default."""
from __future__ import annotations

import base64
import logging
import os
import re
from typing import Any

import httpx

from .patchguard import PatchBuildError, edits_to_diff, validate_patch, verify_patch_applies
from .tools import DEFAULT_GITHUB_API_URL, DEFAULT_TIMEOUT, _clean_repo_path, _validate_repo

logger = logging.getLogger(__name__)


class GitHubWriteError(RuntimeError):
    """Raised when a GitHub write violates safety guards or fails HTTP/patch checks."""


def _allowed_write_repos() -> set[str]:
    raw = os.environ.get("AEGIS_WRITE_REPOS", "")
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def is_write_allowed(repo: str) -> bool:
    """Return True only if AEGIS_ALLOW_WRITE=='1' AND repo is in AEGIS_WRITE_REPOS."""
    if os.environ.get("AEGIS_ALLOW_WRITE", "").strip() != "1":
        return False
    return repo.strip().lower() in _allowed_write_repos()


def make_branch_name(fingerprint: str, attempt: int = 0) -> str:
    """Build deterministic branch name aegis/fix-<fingerprint8>-<attempt>."""
    fp8 = re.sub(r"[^a-zA-Z0-9_-]", "", (fingerprint or "run"))[:8] or "run"
    return f"aegis/fix-{fp8}-{int(attempt)}"


def _find_log_line_span(log_text: str, quote: str) -> str:
    if not log_text or not quote:
        return ""
    idx = log_text.find(quote)
    if idx < 0:
        return ""
    start_line = log_text.count("\n", 0, idx) + 1
    end_line = start_line + quote.count("\n")
    return f"line {start_line}" if start_line == end_line else f"lines {start_line}-{end_line}"


def build_pr_body(
    *,
    root_cause: str,
    verified_quotes: list[tuple[str, str | None, str]],
    diff: str,
    audit_head: str,
    log_text: str = "",
    why_patch: str = "",
    confidence: float | None = None,
    risk: str = "",
    ci_expectation: str = "",
) -> str:
    """Build PR description with root cause, line-numbered log quotes, rationale, risk, CI goal, audit head, and footer."""
    quote_lines = []
    for source_kind, chunk_id, quote in verified_quotes:
        if source_kind == "log":
            span = _find_log_line_span(log_text, quote)
            src = f"log {span}".strip()
        else:
            src = f"{source_kind}:{chunk_id}" if chunk_id else source_kind
        quote_lines.append(f"- [{src}] \"{quote}\"")
    quotes_section = "\n".join(quote_lines) if quote_lines else "- (none)"
    diff_lines = diff.splitlines()
    changed_count = sum(1 for ln in diff_lines if ln.startswith(("+", "-")) and not ln.startswith(("+++", "---")))
    conf_str = f"{confidence:.2f}" if isinstance(confidence, (int, float)) else "n/a"
    risk_str = risk.strip() or "standard"
    why_str = why_patch.strip() or root_cause or "Minimal patch addressing the diagnosed root cause."
    ci_str = ci_expectation.strip() or "All original workflow jobs pass on the PR head SHA."
    return (
        f"## Root Cause\n{root_cause}\n\n"
        f"## Verified Evidence\n{quotes_section}\n\n"
        f"## Why This Patch\n{why_str}\n\n"
        f"## Confidence & Risk\nConfidence: `{conf_str}` | Risk: `{risk_str}`\n\n"
        f"## What CI Must Prove\n{ci_str}\n\n"
        f"## Diff Summary ({changed_count} changed lines)\n```diff\n{diff.strip()}\n```\n\n"
        f"Audit Head: `{audit_head}`\n\n"
        "Opened by Aegis; never auto-merged. Aegis never merges.\n"
    )


def _headers(token: str | None = None) -> dict[str, str]:
    tok = token if token is not None else os.environ.get("GITHUB_TOKEN", "")
    if not tok:
        raise GitHubWriteError("GITHUB_TOKEN environment variable is required for GitHub writes")
    return {
        "Authorization": f"Bearer {tok}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _request(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    http_client: httpx.Client | None = None,
    timeout: httpx.Timeout | float = DEFAULT_TIMEOUT,
) -> httpx.Response:
    try:
        if http_client is not None:
            return http_client.request(method, url, headers=headers, json=json_body, params=params, timeout=timeout)
        with httpx.Client(timeout=timeout) as client:
            return client.request(method, url, headers=headers, json=json_body, params=params)
    except httpx.HTTPError as exc:
        raise GitHubWriteError(f"GitHub {method} {url} failed: {exc.__class__.__name__}") from exc


def _require_writable_branch(
    repo: str,
    branch_name: str,
    *,
    headers: dict[str, str],
    base_url: str,
    http_client: httpx.Client | None,
) -> str:
    """Verify repo allows writes, branch is not default or protected, and return default_branch."""
    if not is_write_allowed(repo):
        raise GitHubWriteError(f"Writes disabled or repo {repo!r} not in AEGIS_WRITE_REPOS")
    if not branch_name or branch_name.strip() in {"main", "master"}:
        raise GitHubWriteError(f"Refusing to write to protected branch {branch_name!r}")

    repo_resp = _request("GET", f"{base_url}/repos/{repo}", headers=headers, http_client=http_client)
    if repo_resp.status_code >= 400:
        raise GitHubWriteError(f"Failed to inspect repo {repo!r}: HTTP {repo_resp.status_code}")
    default_branch = str(repo_resp.json().get("default_branch") or "main")
    if branch_name == default_branch:
        raise GitHubWriteError(f"Refusing to write to default branch {default_branch!r}")

    br_resp = _request(
        "GET",
        f"{base_url}/repos/{repo}/branches/{branch_name}",
        headers=headers,
        http_client=http_client,
    )
    if br_resp.status_code == 200 and br_resp.json().get("protected"):
        raise GitHubWriteError(f"Refusing to write to protected branch {branch_name!r}")
    return default_branch


def create_branch(
    repo: str,
    branch_name: str,
    *,
    base_branch: str | None = None,
    base_sha: str | None = None,
    token: str | None = None,
    base_url: str | None = None,
    http_client: httpx.Client | None = None,
) -> tuple[str, str]:
    """Create a non-default, non-protected branch from base_branch/base_sha."""
    repo = _validate_repo(repo)
    resolved_base = (base_url or os.environ.get("GITHUB_API_URL") or DEFAULT_GITHUB_API_URL).rstrip("/")
    headers = _headers(token)
    default_branch = _require_writable_branch(
        repo, branch_name, headers=headers, base_url=resolved_base, http_client=http_client
    )

    ref_branch = base_branch or default_branch
    sha = base_sha
    if not sha:
        ref_resp = _request(
            "GET",
            f"{resolved_base}/repos/{repo}/git/ref/heads/{ref_branch}",
            headers=headers,
            http_client=http_client,
        )
        if ref_resp.status_code >= 400:
            raise GitHubWriteError(f"Failed to resolve base branch {ref_branch!r}: HTTP {ref_resp.status_code}")
        sha = str(ref_resp.json()["object"]["sha"])

    create_resp = _request(
        "POST",
        f"{resolved_base}/repos/{repo}/git/refs",
        headers=headers,
        json_body={"ref": f"refs/heads/{branch_name}", "sha": sha},
        http_client=http_client,
    )
    if create_resp.status_code >= 400:
        raise GitHubWriteError(f"Failed to create branch {branch_name!r}: HTTP {create_resp.status_code}")
    return branch_name, sha


def resolve_branch_for_sha(
    repo: str,
    base_sha: str,
    *,
    headers: dict[str, str],
    base_url: str,
    http_client: httpx.Client | None,
) -> str | None:
    """Return the first non-Aegis branch whose head is base_sha, or None when unknown."""
    if not base_sha:
        return None
    resp = _request(
        "GET",
        f"{base_url}/repos/{repo}/commits/{base_sha}/branches-where-head",
        headers=headers,
        http_client=http_client,
    )
    if resp.status_code >= 400:
        return None
    try:
        branches = resp.json()
    except ValueError:
        return None
    if not isinstance(branches, list):
        return None
    for branch in branches:
        if not isinstance(branch, dict):
            continue
        name = str(branch.get("name") or "").strip()
        if name and not name.startswith("aegis/"):
            return name
    return None


def commit_edits(
    repo: str,
    branch_name: str,
    edits: list[dict[str, Any]],
    *,
    message: str,
    allowed_prefixes: tuple[str, ...] | list[str] | None = None,
    token: str | None = None,
    base_url: str | None = None,
    http_client: httpx.Client | None = None,
) -> tuple[str, str]:
    """Validate and apply structured edits to branch_name, returning (head_sha, generated_diff)."""
    repo = _validate_repo(repo)
    resolved_base = (base_url or os.environ.get("GITHUB_API_URL") or DEFAULT_GITHUB_API_URL).rstrip("/")
    headers = _headers(token)
    _require_writable_branch(
        repo, branch_name, headers=headers, base_url=resolved_base, http_client=http_client
    )

    if not edits:
        raise GitHubWriteError("Refusing to commit empty edits")

    current_files: dict[str, str] = {}
    file_shas: dict[str, str] = {}
    for edit in edits:
        path = _clean_repo_path(str(edit["path"]))
        if path in current_files:
            continue
        resp = _request(
            "GET",
            f"{resolved_base}/repos/{repo}/contents/{path}",
            headers=headers,
            params={"ref": branch_name},
            http_client=http_client,
        )
        if resp.status_code >= 400:
            raise GitHubWriteError(f"Failed to read {path!r} on {branch_name!r}: HTTP {resp.status_code}")
        payload = resp.json()
        raw_content = payload.get("content", "")
        decoded = (
            base64.b64decode(raw_content).decode("utf-8", errors="replace")
            if payload.get("encoding") == "base64"
            else str(raw_content)
        )
        current_files[path] = decoded
        file_shas[path] = str(payload["sha"])

    # Defence in depth: rebuild unified diff and re-run both patchguard checks immediately before committing.
    try:
        diff = edits_to_diff(edits, current_files)
    except PatchBuildError as exc:
        raise GitHubWriteError(str(exc)) from exc
    p_ok, p_reasons, _files = validate_patch(diff, allowed_prefixes=allowed_prefixes)
    if not p_ok:
        raise GitHubWriteError(f"Patch validation failed: {'; '.join(p_reasons)}")
    a_ok, a_reasons = verify_patch_applies(diff, current_files)
    if not a_ok:
        raise GitHubWriteError(f"Patch apply check failed: {'; '.join(a_reasons)}")

    updated_files = dict(current_files)
    touched: list[str] = []
    for edit in edits:
        path = _clean_repo_path(str(edit["path"]))
        updated_files[path] = updated_files[path].replace(str(edit["old"]), str(edit["new"]), 1)
        if path not in touched:
            touched.append(path)

    head_sha = ""
    for path in touched:
        encoded = base64.b64encode(updated_files[path].encode("utf-8")).decode("ascii")
        put_resp = _request(
            "PUT",
            f"{resolved_base}/repos/{repo}/contents/{path}",
            headers=headers,
            json_body={
                "message": message,
                "content": encoded,
                "sha": file_shas[path],
                "branch": branch_name,
            },
            http_client=http_client,
        )
        if put_resp.status_code >= 400:
            raise GitHubWriteError(f"Failed to commit {path!r}: HTTP {put_resp.status_code}")
        head_sha = str((put_resp.json().get("commit") or {}).get("sha") or head_sha)

    return head_sha, diff


def open_pr(
    repo: str,
    branch_name: str,
    *,
    title: str,
    body: str,
    base_branch: str | None = None,
    labels: tuple[str, ...] = ("aegis",),
    token: str | None = None,
    base_url: str | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Open a pull request and apply the 'aegis' label. Never merges."""
    repo = _validate_repo(repo)
    resolved_base = (base_url or os.environ.get("GITHUB_API_URL") or DEFAULT_GITHUB_API_URL).rstrip("/")
    headers = _headers(token)
    default_branch = _require_writable_branch(
        repo, branch_name, headers=headers, base_url=resolved_base, http_client=http_client
    )
    target_base = base_branch or default_branch
    if branch_name == target_base:
        raise GitHubWriteError(f"Refusing to open PR from {branch_name!r} into itself")

    pr_resp = _request(
        "POST",
        f"{resolved_base}/repos/{repo}/pulls",
        headers=headers,
        json_body={
            "title": title,
            "head": branch_name,
            "base": target_base,
            "body": body,
        },
        http_client=http_client,
    )
    if pr_resp.status_code >= 400:
        raise GitHubWriteError(f"Failed to open PR: HTTP {pr_resp.status_code}")
    pr_data = pr_resp.json()
    pr_number = pr_data["number"]
    pr_url = str(pr_data.get("html_url") or pr_data.get("url") or "")

    if labels:
        lbl_resp = _request(
            "POST",
            f"{resolved_base}/repos/{repo}/issues/{pr_number}/labels",
            headers=headers,
            json_body={"labels": list(labels)},
            http_client=http_client,
        )
        if lbl_resp.status_code >= 400:
            raise GitHubWriteError(f"Failed to label PR #{pr_number}: HTTP {lbl_resp.status_code}")

    return {
        "url": pr_url,
        "number": pr_number,
        "branch": branch_name,
        "base": target_base,
        "labels": list(labels),
        "body": body,
        "dry_run": False,
    }


def ci_run_matches_expected(
    *,
    expected_head_sha: str,
    expected_workflow: str,
    expected_jobs: list[str] | tuple[str, ...],
    candidate_head_sha: str,
    candidate_workflow_name: str,
    candidate_workflow_id: str,
    candidate_job_names: list[str] | tuple[str, ...],
) -> tuple[bool, str]:
    """Validate that a completed CI run matches pushed head_sha, original workflow, and all original jobs."""
    if not expected_head_sha or candidate_head_sha != expected_head_sha:
        return False, f"head_sha mismatch: expected {expected_head_sha!r}, got {candidate_head_sha!r}"

    if expected_workflow and expected_workflow not in {candidate_workflow_name, candidate_workflow_id}:
        return (
            False,
            f"workflow mismatch: expected {expected_workflow!r}, got {(candidate_workflow_name, candidate_workflow_id)!r}",
        )

    expected_set = {j for j in expected_jobs if j}
    candidate_set = {j for j in candidate_job_names if j}
    missing = sorted(expected_set - candidate_set)
    if missing:
        return False, f"missing original jobs: {missing}"

    return True, "matched"


class GitHubPRClient:
    """PR writer wired into deps.github.create_pr; defaults to dry-run unless safety switches allow writes."""

    def __init__(
        self,
        *,
        token: str | None = None,
        base_url: str | None = None,
        http_client: httpx.Client | None = None,
        context_provider: Any = None,
    ) -> None:
        self.token = token
        self.base_url = base_url
        self.http_client = http_client
        self.context_provider = context_provider
        self.dry_run_records: list[dict[str, Any]] = []

    def create_pr(
        self,
        tenant: str,
        run_id: str,
        diagnosis: dict[str, Any],
        attempt: int = 0,
        *,
        fingerprint: str = "",
        audit_head: str = "",
        verified_quotes: list[tuple[str, str | None, str]] | None = None,
        real_files: dict[str, str] | None = None,
        allowed_prefixes: tuple[str, ...] | list[str] | None = None,
        base_branch: str | None = None,
        base_sha: str | None = None,
    ) -> dict[str, Any]:
        ctx = self.context_provider() if callable(self.context_provider) else {}
        fp = fingerprint or str(ctx.get("fingerprint") or run_id)
        head_hash = audit_head or str(ctx.get("audit_head") or "")
        quotes = verified_quotes if verified_quotes is not None else list(ctx.get("verified_quotes") or [])
        files_map = real_files if real_files is not None else dict(ctx.get("real_files") or {})
        prefixes = allowed_prefixes if allowed_prefixes is not None else ctx.get("allowed_prefixes")
        resolved_base_branch = (
            base_branch
            if base_branch is not None
            else (
                str(ctx.get("base_branch") or ctx.get("head_branch") or "").strip() or None
            )
        )
        resolved_base_sha = (
            base_sha
            if base_sha is not None
            else (
                str(ctx.get("base_sha") or ctx.get("head_sha") or ctx.get("commit_sha") or "").strip()
                or None
            )
        )

        branch = make_branch_name(fp, attempt=attempt)
        edits = diagnosis.get("edits") or []
        diff = str(diagnosis.get("diff") or "")
        if not diff and edits and files_map:
            diff = edits_to_diff(edits, files_map)

        title = f"Aegis fix: {str(diagnosis.get('root_cause') or 'CI failure')[:72]}"
        log_text = str(ctx.get("log_text") or "")
        why_patch = str(diagnosis.get("why_patch") or diagnosis.get("rationale") or ctx.get("why_patch") or "")
        raw_conf = diagnosis.get("confidence", ctx.get("confidence"))
        conf_val = float(raw_conf) if isinstance(raw_conf, (int, float)) else None
        risk_val = str(ctx.get("risk") or "")
        ci_exp = str(ctx.get("ci_expectation") or "")
        body = build_pr_body(
            root_cause=str(diagnosis.get("root_cause") or ""),
            verified_quotes=quotes,
            diff=diff,
            audit_head=head_hash,
            log_text=log_text,
            why_patch=why_patch,
            confidence=conf_val,
            risk=risk_val,
            ci_expectation=ci_exp,
        )

        if not is_write_allowed(tenant):
            logger.info("GitHubPRClient dry-run for repo=%s branch=%s", tenant, branch)
            record = {
                "url": "",
                "branch": branch,
                "base": resolved_base_branch or "",
                "base_sha": resolved_base_sha or "",
                "head_sha": "",
                "title": title,
                "body": body,
                "labels": ["aegis"],
                "files": [e.get("path", "") for e in edits],
                "dry_run": True,
            }
            self.dry_run_records.append(record)
            return record

        if not resolved_base_branch and resolved_base_sha:
            resolved_base_branch = resolve_branch_for_sha(
                tenant,
                resolved_base_sha,
                headers=_headers(self.token),
                base_url=(self.base_url or os.environ.get("GITHUB_API_URL") or DEFAULT_GITHUB_API_URL).rstrip("/"),
                http_client=self.http_client,
            )
            if not resolved_base_branch:
                raise GitHubWriteError(
                    f"Could not resolve a branch for failing head_sha {resolved_base_sha!r}; "
                    "refusing to assume the default branch"
                )

        _br, _base_sha = create_branch(
            tenant,
            branch,
            base_branch=resolved_base_branch,
            base_sha=resolved_base_sha,
            token=self.token,
            base_url=self.base_url,
            http_client=self.http_client,
        )
        head_sha, committed_diff = commit_edits(
            tenant,
            branch,
            edits,
            message=title,
            allowed_prefixes=prefixes,
            token=self.token,
            base_url=self.base_url,
            http_client=self.http_client,
        )
        final_body = build_pr_body(
            root_cause=str(diagnosis.get("root_cause") or ""),
            verified_quotes=quotes,
            diff=committed_diff,
            audit_head=head_hash,
            log_text=log_text,
            why_patch=why_patch,
            confidence=conf_val,
            risk=risk_val,
            ci_expectation=ci_exp,
        )
        pr = open_pr(
            tenant,
            branch,
            title=title,
            body=final_body,
            base_branch=resolved_base_branch,
            labels=("aegis",),
            token=self.token,
            base_url=self.base_url,
            http_client=self.http_client,
        )
        pr["head_sha"] = head_sha
        return pr
