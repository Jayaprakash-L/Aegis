"""Close open PRs labelled 'aegis' and delete 'aegis/fix-*' branches strictly in AEGIS_WRITE_REPOS."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Sequence

import httpx

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from eka_core.tools import DEFAULT_GITHUB_API_URL, DEFAULT_TIMEOUT, _validate_repo


def parse_allowed_write_repos(raw: str | None = None) -> list[str]:
    """Return validated owner/repo list from AEGIS_WRITE_REPOS (preserves order, deduplicates)."""
    val = os.environ.get("AEGIS_WRITE_REPOS", "") if raw is None else raw
    repos: list[str] = []
    seen: set[str] = set()
    for part in val.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        validated = _validate_repo(cleaned)
        key = validated.lower()
        if key not in seen:
            seen.add(key)
            repos.append(validated)
    return repos


def _headers(token: str | None = None, *, required: bool = False) -> dict[str, str]:
    tok = token if token is not None else os.environ.get("GITHUB_TOKEN", "")
    if required and not tok:
        raise RuntimeError("GITHUB_TOKEN environment variable is required when --apply is set")
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    return headers


def _request(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
) -> httpx.Response:
    resp = client.request(method, url, headers=headers, params=params, json=json_body, timeout=DEFAULT_TIMEOUT)
    resp.raise_for_status()
    return resp


def _paginate_list(
    client: httpx.Client,
    url: str,
    *,
    headers: dict[str, str],
    extra_params: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        params = dict(extra_params or {})
        params["per_page"] = 100
        params["page"] = page
        resp = _request(client, "GET", url, headers=headers, params=params)
        batch = resp.json()
        if not isinstance(batch, list) or not batch:
            break
        items.extend(x for x in batch if isinstance(x, dict))
        if len(batch) < 100:
            break
        page += 1
    return items


def cleanup_aegis_prs(
    *,
    repos: Sequence[str] | None = None,
    dry_run: bool = True,
    token: str | None = None,
    base_url: str | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Close open PRs labelled 'aegis' and delete 'aegis/fix-*' branches for AEGIS_WRITE_REPOS only."""
    allowed = parse_allowed_write_repos()
    allowed_map = {r.lower(): r for r in allowed}

    if repos is not None:
        target_repos: list[str] = []
        for req_repo in repos:
            validated = _validate_repo(req_repo.strip())
            if validated.lower() not in allowed_map:
                raise PermissionError(
                    f"Refusing cleanup for repo {validated!r}: not listed in AEGIS_WRITE_REPOS"
                )
            target_repos.append(allowed_map[validated.lower()])
    else:
        target_repos = allowed

    resolved_base = (base_url or os.environ.get("GITHUB_API_URL") or DEFAULT_GITHUB_API_URL).rstrip("/")
    headers = _headers(token, required=(not dry_run and bool(target_repos)))

    summary: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "repos": target_repos,
        "prs_matched": [],
        "prs_closed": [],
        "branches_matched": [],
        "branches_deleted": [],
    }
    if not target_repos:
        return summary

    def _run_with_client(client: httpx.Client) -> None:
        for repo in target_repos:
            open_prs = _paginate_list(
                client,
                f"{resolved_base}/repos/{repo}/pulls",
                headers=headers,
                extra_params={"state": "open"},
            )
            for pr in open_prs:
                labels = {
                    str(lbl.get("name") or "").strip().lower()
                    for lbl in (pr.get("labels") or [])
                    if isinstance(lbl, dict)
                }
                if "aegis" not in labels:
                    continue
                number = pr["number"]
                pr_info = {
                    "repo": repo,
                    "number": number,
                    "title": str(pr.get("title") or ""),
                    "head": str((pr.get("head") or {}).get("ref") or ""),
                    "url": str(pr.get("html_url") or pr.get("url") or ""),
                }
                summary["prs_matched"].append(pr_info)
                if not dry_run:
                    _request(
                        client,
                        "PATCH",
                        f"{resolved_base}/repos/{repo}/pulls/{number}",
                        headers=headers,
                        json_body={"state": "closed"},
                    )
                    summary["prs_closed"].append(pr_info)

            branches = _paginate_list(
                client,
                f"{resolved_base}/repos/{repo}/branches",
                headers=headers,
            )
            for br in branches:
                name = str(br.get("name") or "")
                if not name.startswith("aegis/fix-"):
                    continue
                if name in {"main", "master"} or br.get("protected"):
                    continue
                br_info = {"repo": repo, "branch": name}
                summary["branches_matched"].append(br_info)
                if not dry_run:
                    _request(
                        client,
                        "DELETE",
                        f"{resolved_base}/repos/{repo}/git/refs/heads/{name}",
                        headers=headers,
                    )
                    summary["branches_deleted"].append(br_info)

    if http_client is not None:
        _run_with_client(http_client)
    else:
        with httpx.Client(timeout=DEFAULT_TIMEOUT) as client:
            _run_with_client(client)

    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Close open 'aegis' PRs and delete 'aegis/fix-*' branches in AEGIS_WRITE_REPOS."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview PRs and branches to clean up without making changes (default).",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="Actually close matched PRs and delete matched branches on GitHub.",
    )
    parser.add_argument(
        "--repo",
        action="append",
        default=[],
        help="Optional repo subset (must still be present in AEGIS_WRITE_REPOS).",
    )
    args = parser.parse_args(argv)

    dry_run = not args.apply
    result = cleanup_aegis_prs(
        repos=args.repo or None,
        dry_run=dry_run,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
