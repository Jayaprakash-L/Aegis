"""Read-only Vercel source adapter implementing SourceAdapter and Vercel GitHub CI status matching."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Sequence

import httpx

from .ingest import RawFailure
from .tools import DEFAULT_TIMEOUT, _REPO_RE

DEFAULT_VERCEL_API_URL = "https://api.vercel.com"
MAX_VERCEL_LOG_BYTES = 2 * 1024 * 1024  # 2 MB cap
_ALLOWED_EVENT_TYPES = frozenset({"stdout", "stderr", "command"})

# Vercel REST API docs consulted:
# - List deployments (GET /v6/deployments):
#   https://vercel.com/docs/rest-api/reference/endpoints/deployments/list-deployments
# - Get deployment events (GET /v3/deployments/{idOrUrl}/events):
#   https://vercel.com/docs/rest-api/reference/endpoints/deployments/get-deployment-events
LIST_DEPLOYMENTS_PATH = "/v6/deployments"
DEPLOYMENT_EVENTS_PATH = "/v3/deployments/{deployment_id}/events"
DEPLOYMENT_DETAIL_PATH = "/v13/deployments/{deployment_id}"


class VercelAPIError(RuntimeError):
    """Raised when the Vercel REST API returns an error or rate-limit/5xx response."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _parse_since_ms(since: datetime | str | int | float | None) -> int | None:
    if since is None or since == "":
        return None
    if isinstance(since, (int, float)):
        val = int(since)
        return val * 1000 if 1_000_000_000 <= val < 10_000_000_000 else val
    if isinstance(since, datetime):
        dt = since if since.tzinfo is not None else since.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    raw = str(since).strip()
    try:
        val = int(float(raw))
        return val * 1000 if 1_000_000_000 <= val < 10_000_000_000 else val
    except ValueError:
        pass
    cleaned = raw.replace("Z", "+00:00")
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _cap_utf8_bytes(text: str, max_bytes: int = MAX_VERCEL_LOG_BYTES) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def extract_vercel_git_info(deployment: dict[str, Any]) -> tuple[str | None, str]:
    """Defensively extract ('owner/repo', commit_sha) from deployment meta/gitSource; repo=None if incomplete."""
    if not isinstance(deployment, dict):
        return None, ""
    meta = deployment.get("meta") if isinstance(deployment.get("meta"), dict) else {}
    git_source = deployment.get("gitSource") if isinstance(deployment.get("gitSource"), dict) else {}

    owner = str(
        meta.get("githubCommitOrg")
        or meta.get("githubOrg")
        or git_source.get("org")
        or ""
    ).strip()
    repo_part = str(
        meta.get("githubCommitRepo")
        or meta.get("githubRepo")
        or git_source.get("repo")
        or ""
    ).strip()
    sha = str(
        meta.get("githubCommitSha")
        or git_source.get("sha")
        or ""
    ).strip()

    full_repo: str | None = None
    if "/" in repo_part and _REPO_RE.match(repo_part):
        full_repo = repo_part
    elif owner and repo_part:
        candidate = f"{owner}/{repo_part}"
        if _REPO_RE.match(candidate):
            full_repo = candidate

    if not full_repo or not sha:
        return None, sha
    return full_repo, sha


def parse_vercel_events(raw_text: str, *, parsed_json: Any = None) -> list[dict[str, Any]]:
    """Defensively parse JSON array or NDJSON deployment events."""
    if parsed_json is not None:
        if isinstance(parsed_json, list):
            return [e for e in parsed_json if isinstance(e, dict)]
        if isinstance(parsed_json, dict):
            ev = parsed_json.get("events")
            if isinstance(ev, list):
                return [e for e in ev if isinstance(e, dict)]
            return [parsed_json]
    events: list[dict[str, Any]] = []
    for line in (raw_text or "").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                events.append(obj)
        except ValueError:
            continue
    return events


def join_vercel_event_logs(events: Sequence[dict[str, Any]], max_bytes: int = MAX_VERCEL_LOG_BYTES) -> str:
    """Join text of stdout/stderr/command events in order and cap total at max_bytes (2 MB)."""
    parts: list[str] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        ev_type = str(ev.get("type") or payload.get("type") or "").strip().lower()
        if ev_type not in _ALLOWED_EVENT_TYPES:
            continue
        info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
        candidates = [
            ev.get("text"),
            payload.get("text"),
            info.get("stdout"),
            info.get("stderr"),
        ]
        for cand in candidates:
            if isinstance(cand, str) and cand:
                parts.append(cand.rstrip("\r\n"))
    return _cap_utf8_bytes("\n".join(parts), max_bytes=max_bytes)


def parse_vercel_projects_env(raw: str | None = None) -> list[str]:
    val = os.environ.get("AEGIS_VERCEL_PROJECTS", "") if raw is None else raw
    return [item.strip() for item in val.split(",") if item.strip()]


def vercel_status_matches_expected(
    *,
    statuses: Sequence[dict[str, Any]] = (),
    check_runs: Sequence[dict[str, Any]] = (),
    expected_context: str | None = None,
) -> tuple[bool, str]:
    """Check whether any GitHub commit status or check run matches AEGIS_VERCEL_STATUS_CONTEXT.

    Returns (matched, conclusion) where conclusion is 'success', 'failure', or 'pending'.
    Non-matching contexts (even 'success') are ignored -> (False, 'ignored').
    """
    needle = (
        expected_context
        if expected_context is not None
        else os.environ.get("AEGIS_VERCEL_STATUS_CONTEXT", "Vercel")
    ).strip().lower() or "vercel"

    saw_failure = False
    saw_pending = False

    for st in statuses:
        if not isinstance(st, dict):
            continue
        ctx = str(st.get("context") or "")
        if needle not in ctx.lower():
            continue
        state = str(st.get("state") or "").lower()
        if state == "success":
            return True, "success"
        if state in {"failure", "error"}:
            saw_failure = True
        elif state == "pending":
            saw_pending = True

    for cr in check_runs:
        if not isinstance(cr, dict):
            continue
        name = str(cr.get("name") or "")
        if needle not in name.lower():
            continue
        status = str(cr.get("status") or "").lower()
        conclusion = str(cr.get("conclusion") or "").lower()
        if status != "completed":
            saw_pending = True
            continue
        if conclusion == "success":
            return True, "success"
        if conclusion in {"failure", "timed_out", "action_required", "startup_failure"}:
            saw_failure = True

    if saw_failure:
        return True, "failure"
    if saw_pending:
        return False, "pending"
    return False, "no matching Vercel status or check run"


class VercelAdapter:
    """Read-only Vercel deployments failure adapter implementing SourceAdapter."""

    def __init__(
        self,
        projects: Sequence[str] | str | None = None,
        *,
        token: str | None = None,
        team_id: str | None = None,
        base_url: str | None = None,
        timeout: httpx.Timeout | float = DEFAULT_TIMEOUT,
        http_client: httpx.Client | None = None,
        max_log_bytes: int = MAX_VERCEL_LOG_BYTES,
    ) -> None:
        if isinstance(projects, str):
            self.projects = [p.strip() for p in projects.split(",") if p.strip()]
        elif projects is not None:
            self.projects = [str(p).strip() for p in projects if str(p).strip()]
        else:
            self.projects = parse_vercel_projects_env()

        self.token = token
        self.team_id = team_id
        self.base_url = (base_url or os.environ.get("VERCEL_API_URL") or DEFAULT_VERCEL_API_URL).rstrip("/")
        self.timeout = timeout
        self.http_client = http_client
        self.max_log_bytes = max_log_bytes

    def _headers(self) -> dict[str, str]:
        tok = (self.token if self.token is not None else os.environ.get("VERCEL_TOKEN", "")).strip()
        if not tok:
            raise VercelAPIError("VERCEL_TOKEN environment variable is required")
        return {"Authorization": f"Bearer {tok}", "Accept": "application/json"}

    def _team_id(self) -> str:
        if self.team_id is not None:
            return self.team_id.strip()
        return os.environ.get("VERCEL_TEAM_ID", "").strip()

    def _get(self, path: str, *, params: dict[str, Any] | None = None) -> httpx.Response:
        url = f"{self.base_url}{path}"
        headers = self._headers()
        qparams = dict(params or {})
        tid = self._team_id()
        if tid and "teamId" not in qparams:
            qparams["teamId"] = tid
        try:
            if self.http_client is not None:
                resp = self.http_client.get(url, headers=headers, params=qparams, timeout=self.timeout)
            else:
                with httpx.Client(timeout=self.timeout) as client:
                    resp = client.get(url, headers=headers, params=qparams)
            if resp.status_code == 429 or resp.status_code >= 500 or resp.status_code >= 400:
                raise VercelAPIError(
                    f"Vercel GET {path} failed with HTTP {resp.status_code}",
                    status_code=resp.status_code,
                )
            return resp
        except VercelAPIError:
            raise
        except httpx.HTTPError as exc:
            raise VercelAPIError(f"Vercel GET {path} failed: {exc.__class__.__name__}") from exc

    def _fetch_deployment_log(self, deployment_id: str) -> str:
        ev_path = DEPLOYMENT_EVENTS_PATH.format(deployment_id=deployment_id)
        resp = self._get(ev_path, params={"direction": "forward", "limit": -1})
        try:
            parsed = resp.json()
        except ValueError:
            parsed = None
        events = parse_vercel_events(resp.text, parsed_json=parsed)
        return join_vercel_event_logs(events, max_bytes=self.max_log_bytes)

    def _to_raw_failure(self, project: str, deployment: dict[str, Any]) -> RawFailure | None:
        dep_id = str(deployment.get("uid") or deployment.get("id") or "").strip()
        if not dep_id:
            return None
        repo, commit_sha = extract_vercel_git_info(deployment)
        log_text = self._fetch_deployment_log(dep_id)
        return RawFailure(
            source="vercel",
            project=str(deployment.get("name") or project),
            failure_id=dep_id,
            log=log_text,
            repo=repo,
            commit_sha=commit_sha,
            step="build",
            status="failure",
        )

    def fetch_failures(self, since: datetime | str | int | float | None = None) -> list[RawFailure]:
        """List recent ERROR deployments for configured Vercel projects since optional timestamp."""
        since_ms = _parse_since_ms(since)
        failures: list[RawFailure] = []
        for project in self.projects:
            params: dict[str, Any] = {"app": project, "state": "ERROR", "limit": 20}
            if since_ms is not None:
                params["since"] = since_ms
            resp = self._get(LIST_DEPLOYMENTS_PATH, params=params)
            try:
                deployments = resp.json().get("deployments") or []
            except ValueError:
                deployments = []
            if not isinstance(deployments, list):
                continue

            for dep in deployments:
                if not isinstance(dep, dict):
                    continue
                if str(dep.get("state") or "").upper() != "ERROR":
                    continue
                if since_ms is not None:
                    created = dep.get("created") or dep.get("createdAt")
                    if created is not None:
                        try:
                            if int(created) < since_ms:
                                continue
                        except (TypeError, ValueError):
                            pass
                item = self._to_raw_failure(project, dep)
                if item is not None:
                    failures.append(item)
        return failures

    def fetch_failure_by_id(self, project: str, failure_id: str) -> RawFailure | None:
        """Fetch a single deployment failure by ID (detail endpoint, falling back to deployment list)."""
        try:
            resp = self._get(DEPLOYMENT_DETAIL_PATH.format(deployment_id=failure_id))
            dep = resp.json()
            if isinstance(dep, dict):
                raw = self._to_raw_failure(project, dep)
                if raw is not None:
                    state = str(dep.get("state") or "ERROR").upper()
                    status = "failure" if state == "ERROR" else state.lower()
                    return RawFailure(
                        source="vercel",
                        project=project or raw.project,
                        failure_id=raw.failure_id,
                        log=raw.log,
                        repo=raw.repo,
                        commit_sha=raw.commit_sha,
                        step="build",
                        status=status,
                    )
        except VercelAPIError as exc:
            if exc.status_code not in {404}:
                raise

        resp = self._get(LIST_DEPLOYMENTS_PATH, params={"app": project, "limit": 20})
        deployments = resp.json().get("deployments") or []
        for dep in deployments:
            if not isinstance(dep, dict):
                continue
            dep_id = str(dep.get("uid") or dep.get("id") or "")
            if dep_id == failure_id:
                raw = self._to_raw_failure(project, dep)
                if raw is not None:
                    state = str(dep.get("state") or "").upper()
                    status = "failure" if state == "ERROR" else state.lower()
                    return RawFailure(
                        source="vercel",
                        project=project,
                        failure_id=raw.failure_id,
                        log=raw.log,
                        repo=raw.repo,
                        commit_sha=raw.commit_sha,
                        step="build",
                        status=status,
                    )
        return None
