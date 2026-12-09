"""Read-only probe for Vercel deployments/events and GitHub commit statuses/check runs.

Vercel REST API docs consulted:
- List deployments (GET /v6/deployments):
  https://vercel.com/docs/rest-api/reference/endpoints/deployments/list-deployments
- Get deployment events (GET /v3/deployments/{idOrUrl}/events):
  https://vercel.com/docs/rest-api/reference/endpoints/deployments/get-deployment-events
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from eka_core.tools import DEFAULT_GITHUB_API_URL, DEFAULT_TIMEOUT, _validate_repo
from eka_core.triage import redact_secrets

DEFAULT_VERCEL_API_URL = "https://api.vercel.com"
# List deployments route verified in Vercel REST API docs:
# https://vercel.com/docs/rest-api/reference/endpoints/deployments/list-deployments
LIST_DEPLOYMENTS_PATH = "/v6/deployments"
# Get deployment events route verified in Vercel REST API docs:
# https://vercel.com/docs/rest-api/reference/endpoints/deployments/get-deployment-events
DEPLOYMENT_EVENTS_PATH = "/v3/deployments/{deployment_id}/events"


def _load_env_local(path: Path = Path(".env.local")) -> None:
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _describe_fields(obj: dict[str, Any]) -> dict[str, str]:
    return {str(k): type(v).__name__ for k, v in sorted(obj.items())}


def _extract_git_field_locations(deployment: dict[str, Any]) -> list[str]:
    locations: list[str] = []
    meta = deployment.get("meta")
    if isinstance(meta, dict):
        for k in sorted(meta):
            if any(tok in k.lower() for tok in ("git", "repo", "org", "owner", "sha", "branch", "ref")):
                locations.append(f"meta.{k} ({type(meta[k]).__name__})")
    git_source = deployment.get("gitSource")
    if isinstance(git_source, dict):
        for k in sorted(git_source):
            locations.append(f"gitSource.{k} ({type(git_source[k]).__name__})")
    return locations


def _parse_events_payload(resp: httpx.Response) -> list[dict[str, Any]]:
    text = resp.text.strip()
    if not text:
        return []
    try:
        data = resp.json()
        if isinstance(data, list):
            return [e for e in data if isinstance(e, dict)]
        if isinstance(data, dict):
            return [e for e in (data.get("events") or [data]) if isinstance(e, dict)]
    except ValueError:
        pass
    events: list[dict[str, Any]] = []
    for line in text.splitlines():
        line_s = line.strip()
        if not line_s:
            continue
        try:
            item = json.loads(line_s)
            if isinstance(item, dict):
                events.append(item)
        except ValueError:
            continue
    return events


def probe_vercel_project(
    project: str,
    *,
    token: str | None = None,
    team_id: str | None = None,
    base_url: str | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Perform one deployment-list read + one events read for most recent ERROR deployment; return redacted schema."""
    tok = token if token is not None else os.environ.get("VERCEL_TOKEN", "").strip()
    if not tok:
        raise ValueError("VERCEL_TOKEN environment variable is required")
    tid = team_id if team_id is not None else os.environ.get("VERCEL_TEAM_ID", "").strip()
    resolved_base = (base_url or os.environ.get("VERCEL_API_URL") or DEFAULT_VERCEL_API_URL).rstrip("/")
    headers = {"Authorization": f"Bearer {tok}", "Accept": "application/json"}

    params: dict[str, Any] = {"app": project, "limit": 20}
    if tid:
        params["teamId"] = tid

    def _get(url: str, qparams: dict[str, Any]) -> httpx.Response:
        if http_client is not None:
            return http_client.get(url, headers=headers, params=qparams, timeout=DEFAULT_TIMEOUT)
        with httpx.Client(timeout=DEFAULT_TIMEOUT) as client:
            return client.get(url, headers=headers, params=qparams)

    dep_resp = _get(f"{resolved_base}{LIST_DEPLOYMENTS_PATH}", params)
    dep_resp.raise_for_status()
    deployments = [d for d in (dep_resp.json().get("deployments") or []) if isinstance(d, dict)]

    states_seen = sorted({str(d.get("state")) for d in deployments if d.get("state") is not None})
    dep_fields = _describe_fields(deployments[0]) if deployments else {}
    git_fields: list[str] = []
    seen_git: set[str] = set()
    for d in deployments:
        for loc in _extract_git_field_locations(d):
            if loc not in seen_git:
                seen_git.add(loc)
                git_fields.append(loc)

    error_dep = next((d for d in deployments if str(d.get("state") or "").upper() == "ERROR"), None)
    event_types_seen: list[str] = []
    event_fields: dict[str, str] = {}
    payload_fields: dict[str, str] = {}
    if error_dep is not None:
        dep_id = str(error_dep.get("uid") or error_dep.get("id") or "")
        if dep_id:
            ev_params: dict[str, Any] = {"direction": "forward", "limit": -1}
            if tid:
                ev_params["teamId"] = tid
            ev_path = DEPLOYMENT_EVENTS_PATH.format(deployment_id=dep_id)
            ev_resp = _get(f"{resolved_base}{ev_path}", ev_params)
            ev_resp.raise_for_status()
            events = _parse_events_payload(ev_resp)
            event_types_seen = sorted(
                {str(e.get("type") or (e.get("payload") or {}).get("type") or "") for e in events} - {""}
            )
            if events:
                event_fields = _describe_fields(events[0])
                p = events[0].get("payload")
                if isinstance(p, dict):
                    payload_fields = _describe_fields(p)

    return {
        "project": redact_secrets(project),
        "deployment_count": len(deployments),
        "states_seen": [redact_secrets(s) for s in states_seen],
        "deployment_fields": dep_fields,
        "git_fields": [redact_secrets(g) for g in git_fields],
        "error_deployment_found": error_dep is not None,
        "event_types_seen": [redact_secrets(t) for t in event_types_seen],
        "event_fields": event_fields,
        "event_payload_fields": payload_fields,
    }


def probe_gh_statuses(
    repo: str,
    sha: str,
    *,
    token: str | None = None,
    base_url: str | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch GitHub commit statuses and check runs for a SHA (redacted names/states)."""
    repo = _validate_repo(repo)
    tok = token if token is not None else os.environ.get("GITHUB_TOKEN", "").strip()
    resolved_base = (base_url or os.environ.get("GITHUB_API_URL") or DEFAULT_GITHUB_API_URL).rstrip("/")
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    def _get(url: str) -> httpx.Response:
        if http_client is not None:
            return http_client.get(url, headers=headers, timeout=DEFAULT_TIMEOUT)
        with httpx.Client(timeout=DEFAULT_TIMEOUT) as client:
            return client.get(url, headers=headers)

    st_resp = _get(f"{resolved_base}/repos/{repo}/commits/{sha}/status")
    st_resp.raise_for_status()
    cr_resp = _get(f"{resolved_base}/repos/{repo}/commits/{sha}/check-runs")
    cr_resp.raise_for_status()

    statuses = [
        {
            "context": redact_secrets(str(s.get("context") or "")),
            "state": redact_secrets(str(s.get("state") or "")),
        }
        for s in (st_resp.json().get("statuses") or [])
        if isinstance(s, dict)
    ]
    check_runs = [
        {
            "name": redact_secrets(str(c.get("name") or "")),
            "status": redact_secrets(str(c.get("status") or "")),
            "conclusion": redact_secrets(str(c.get("conclusion") or "")) if c.get("conclusion") is not None else None,
        }
        for c in (cr_resp.json().get("check_runs") or [])
        if isinstance(c, dict)
    ]
    return {"repo": repo, "sha": sha, "statuses": statuses, "check_runs": check_runs}


def main(argv: list[str] | None = None) -> int:
    _load_env_local()
    parser = argparse.ArgumentParser(description="Read-only probe for Vercel deployments or GitHub SHA statuses")
    parser.add_argument("project", nargs="?", help="Vercel project name to inspect")
    parser.add_argument("--gh-statuses", nargs=2, metavar=("OWNER/REPO", "SHA"), help="Inspect GitHub statuses/checks")
    args = parser.parse_args(argv)

    if args.gh_statuses:
        summary = probe_gh_statuses(args.gh_statuses[0], args.gh_statuses[1])
        print(json.dumps(summary, indent=2))
        return 0
    if not args.project:
        parser.error("Provide a Vercel project name or --gh-statuses OWNER/REPO SHA")
    summary = probe_vercel_project(args.project)
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
