"""Trigger a real CI failure on Gowtham232004/aegis-demo-target from planted/p1..p15."""
from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

DEMO_REPO = "Gowtham232004/aegis-demo-target"
DEFAULT_API_URL = "https://api.github.com"
_BRANCH_ARG_RE = re.compile(r"^(?:planted/)?(p(?:[1-9]|1[0-5]))$")


def _load_env_local(repo_root: Path) -> None:
    env_file = repo_root / ".env.local"
    if not env_file.is_file():
        return
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def normalize_planted_branch(raw_arg: str) -> str:
    m = _BRANCH_ARG_RE.match(raw_arg.strip())
    if not m:
        raise ValueError(f"Expected p1..p15 (or planted/p1..p15), got {raw_arg!r}")
    return f"planted/{m.group(1)}"


def validate_demo_repo(repo: str) -> str:
    if repo.strip().lower() != DEMO_REPO.lower():
        raise PermissionError(f"Refused: trigger_incident only allows {DEMO_REPO!r}, got {repo!r}")
    return DEMO_REPO


def trigger_incident(
    planted_arg: str,
    *,
    repo: str = DEMO_REPO,
    token: str | None = None,
    base_url: str | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, str]:
    target_repo = validate_demo_repo(repo)
    source_branch = normalize_planted_branch(planted_arg)
    tok = token if token is not None else os.environ.get("GITHUB_TOKEN", "")
    if not tok:
        raise RuntimeError("GITHUB_TOKEN is required (set in env or .env.local)")

    api_url = (base_url or os.environ.get("GITHUB_API_URL") or DEFAULT_API_URL).rstrip("/")
    headers = {
        "Authorization": f"Bearer {tok}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%d-%H%M%S")
    short_name = source_branch.split("/", 1)[1]
    new_branch = f"demo/{short_name}-{stamp}"

    def _run(client: httpx.Client) -> dict[str, str]:
        ref_resp = client.get(f"{api_url}/repos/{target_repo}/git/ref/heads/{source_branch}", headers=headers)
        ref_resp.raise_for_status()
        sha = str(ref_resp.json()["object"]["sha"])

        create_resp = client.post(
            f"{api_url}/repos/{target_repo}/git/refs",
            headers=headers,
            json={"ref": f"refs/heads/{new_branch}", "sha": sha},
        )
        create_resp.raise_for_status()
        return {
            "repo": target_repo,
            "source_branch": source_branch,
            "branch": new_branch,
            "sha": sha,
            "pushed_at": now.isoformat(),
        }

    if http_client is not None:
        return _run(http_client)
    with httpx.Client(timeout=20.0) as client:
        return _run(client)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Trigger a planted CI failure branch on the demo repo.")
    parser.add_argument("planted", help="Planted scenario p1..p15")
    parser.add_argument("--repo", default=DEMO_REPO, help=f"Must be {DEMO_REPO}")
    args = parser.parse_args(argv)

    _load_env_local(Path(__file__).resolve().parent.parent)
    result = trigger_incident(args.planted, repo=args.repo)
    print(
        f"Pushed {result['branch']} (from {result['source_branch']} @ {result['sha'][:12]}) "
        f"at {result['pushed_at']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
