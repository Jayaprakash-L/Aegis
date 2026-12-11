"""Failure ingestion models and read-only source adapters."""
from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

import httpx

from .tools import GitHubReadTools, _validate_repo

_FAILURE_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
MAX_UNCOMPRESSED_LOG_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class RawFailure:
    source: str
    project: str
    failure_id: str
    log: str
    repo: str | None
    commit_sha: str
    step: str
    status: str = "failure"
    workflow_name: str = ""
    workflow_id: str = ""
    job_names: tuple[str, ...] = ()
    head_branch: str = ""


class SourceAdapter(Protocol):
    def fetch_failures(self, since: datetime | str | None = None) -> list[RawFailure]: ...


def _decode_log_bytes(raw_bytes: bytes, max_bytes: int = MAX_UNCOMPRESSED_LOG_BYTES) -> str:
    if raw_bytes.startswith(b"PK\x03\x04"):
        parts: list[str] = []
        total_bytes = 0
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            for info in sorted(zf.infolist(), key=lambda item: item.filename):
                if info.is_dir():
                    continue
                if info.file_size > max_bytes or total_bytes + info.file_size > max_bytes:
                    raise ValueError("Uncompressed zip log exceeds 20 MB limit")
                with zf.open(info, "r") as member:
                    member_chunks: list[bytes] = []
                    while True:
                        buf = member.read(65536)
                        if not buf:
                            break
                        total_bytes += len(buf)
                        if total_bytes > max_bytes:
                            raise ValueError("Uncompressed zip log exceeds 20 MB limit")
                        member_chunks.append(buf)
                    parts.append(b"".join(member_chunks).decode("utf-8", errors="replace"))
        return "\n".join(parts)
    if len(raw_bytes) > max_bytes:
        raise ValueError("Log exceeds 20 MB limit")
    return raw_bytes.decode("utf-8", errors="replace")


def _extract_failed_step(job: dict[str, Any], run: dict[str, Any]) -> str:
    for step in job.get("steps") or ():
        if str(step.get("conclusion", "")).lower() in _FAILURE_CONCLUSIONS:
            return str(step.get("name") or "")
    return str(job.get("name") or run.get("name") or "")


class GitHubActionsAdapter:
    """Read-only GitHub Actions failure adapter backed by GitHubReadTools' httpx client."""

    def __init__(
        self,
        repo: str,
        tools: GitHubReadTools | None = None,
        *,
        token: str | None = None,
        base_url: str | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.repo = _validate_repo(repo)
        self.tools = tools or GitHubReadTools(
            token=token,
            base_url=base_url,
            http_client=http_client,
        )
        self._etags: dict[tuple[str, tuple[tuple[str, str], ...]], str] = {}

    def _download_log(self, endpoint: str) -> str:
        resp = self.tools._get(endpoint, accept="application/vnd.github+json")
        return _decode_log_bytes(resp.content)

    def fetch_failures(self, since: datetime | str | None = None) -> list[RawFailure]:
        since_str = since.isoformat() if isinstance(since, datetime) else (since or "")
        params: dict[str, Any] = {"status": "completed", "per_page": 20}
        if since_str:
            params["created"] = f">={since_str}"

        endpoint = f"/repos/{self.repo}/actions/runs"
        cache_key = (endpoint, tuple(sorted((k, str(v)) for k, v in params.items())))
        extra_headers = {"If-None-Match": self._etags[cache_key]} if cache_key in self._etags else None
        runs_resp = self.tools._get(
            endpoint,
            params=params,
            extra_headers=extra_headers,
            allow_not_modified=True,
        )
        if getattr(runs_resp, "status_code", 200) == 304:
            return []
        headers = getattr(runs_resp, "headers", None) or {}
        etag = headers.get("ETag") or headers.get("etag")
        if etag:
            self._etags[cache_key] = str(etag)
        runs = runs_resp.json().get("workflow_runs", [])

        failures: list[RawFailure] = []
        for run in runs:
            conclusion = str(run.get("conclusion") or "").lower()
            if conclusion not in _FAILURE_CONCLUSIONS:
                continue
            created_at = str(run.get("created_at") or "")
            if since_str and created_at and created_at < since_str:
                continue

            run_id = run["id"]
            commit_sha = str(run.get("head_sha") or "")
            head_branch = str(run.get("head_branch") or "")
            wf_name = str(run.get("name") or "")
            wf_id = str(run.get("workflow_id") or "")
            jobs_resp = self.tools._get(f"/repos/{self.repo}/actions/runs/{run_id}/jobs")
            jobs = jobs_resp.json().get("jobs", [])
            all_job_names = tuple(str(j.get("name")) for j in jobs if j.get("name"))
            failed_jobs = [
                j for j in jobs if str(j.get("conclusion") or "").lower() in _FAILURE_CONCLUSIONS
            ]

            if failed_jobs:
                for job in failed_jobs:
                    job_id = job["id"]
                    log_text = self._download_log(f"/repos/{self.repo}/actions/jobs/{job_id}/logs")
                    failures.append(
                        RawFailure(
                            source="github_actions",
                            project=self.repo,
                            failure_id=f"{run_id}:{job_id}",
                            log=log_text,
                            repo=self.repo,
                            commit_sha=commit_sha,
                            step=_extract_failed_step(job, run),
                            status=str(job.get("conclusion") or conclusion).lower(),
                            workflow_name=wf_name,
                            workflow_id=wf_id,
                            job_names=all_job_names,
                            head_branch=head_branch,
                        )
                    )
            else:
                log_text = self._download_log(f"/repos/{self.repo}/actions/runs/{run_id}/logs")
                failures.append(
                    RawFailure(
                        source="github_actions",
                        project=self.repo,
                        failure_id=str(run_id),
                        log=log_text,
                        repo=self.repo,
                        commit_sha=commit_sha,
                        step=wf_name,
                        status=conclusion,
                        workflow_name=wf_name,
                        workflow_id=wf_id,
                        job_names=all_job_names,
                        head_branch=head_branch,
                    )
                )
        return failures
