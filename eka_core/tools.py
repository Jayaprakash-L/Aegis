"""Read-only GitHub REST tools for the investigate node (GET only, no write methods)."""
from __future__ import annotations

import base64
import os
import re
from pathlib import PurePosixPath
from typing import Any, Callable

import httpx

DEFAULT_GITHUB_API_URL = "https://api.github.com"
DEFAULT_TIMEOUT = httpx.Timeout(connect=15.0, read=45.0, write=15.0, pool=15.0)
MAX_TOOL_OUTPUT_CHARS = 4000
DEFAULT_MAX_TREE_ENTRIES = 10000

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"Bearer\s+[A-Za-z0-9\-_\.]{16,}", re.I), "Bearer [REDACTED]"),
    (re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAKIA[0-9A-Z]{12,}\b"), "[REDACTED_AWS_KEY]"),
)


class GitHubToolError(RuntimeError):
    """Raised when a read-only GitHub tool call fails validation or transport."""


def sanitize_tool_output(text: str, max_len: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    """Strip control characters, redact secrets, and truncate to max_len characters."""
    cleaned = str(text).replace("\x00", "")
    cleaned = _CONTROL_CHAR_RE.sub("", cleaned)
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned[:max_len]


def _validate_repo(repo: str) -> str:
    if not repo or not _REPO_RE.match(repo):
        raise GitHubToolError(f"Invalid repository identifier: {repo!r}")
    return repo


def _clean_repo_path(path: str, *, allow_empty: bool = False) -> str:
    raw = (path or "").strip()
    if not raw:
        if allow_empty:
            return ""
        raise GitHubToolError("Path must not be empty")
    if raw.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", raw):
        raise GitHubToolError(f"Absolute path is not allowed: {path!r}")
    normalized = raw.replace("\\", "/")
    parts = PurePosixPath(normalized).parts
    if ".." in parts:
        raise GitHubToolError(f"Path traversal is not allowed: {path!r}")
    return "/".join(parts)


class GitHubReadTools:
    """Read-only GitHub REST API tools backed by httpx."""

    def __init__(
        self,
        token: str | None = None,
        base_url: str | None = None,
        timeout: httpx.Timeout | float = DEFAULT_TIMEOUT,
        http_client: httpx.Client | None = None,
        sanitize: Callable[[str], str] | None = None,
    ) -> None:
        self.token = token
        self.base_url = (base_url or os.environ.get("GITHUB_API_URL") or DEFAULT_GITHUB_API_URL).rstrip("/")
        self.timeout = timeout
        self.http_client = http_client
        self.sanitize = sanitize or sanitize_tool_output
        self.read_files: dict[str, str] = {}
        self._tree_cache: dict[tuple[str, str], list[str]] = {}

    def _headers(self, accept: str = "application/vnd.github+json") -> dict[str, str]:
        headers = {
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
        }
        tok = self.token if self.token is not None else os.environ.get("GITHUB_TOKEN", "")
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        return headers

    def _get(
        self,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        accept: str = "application/vnd.github+json",
        extra_headers: dict[str, str] | None = None,
        allow_not_modified: bool = False,
    ) -> httpx.Response:
        url = f"{self.base_url}{endpoint}"
        headers = self._headers(accept=accept)
        if extra_headers:
            headers.update(extra_headers)
        try:
            if self.http_client is not None:
                resp = self.http_client.get(
                    url,
                    headers=headers,
                    params=params,
                    timeout=self.timeout,
                    follow_redirects=True,
                )
            else:
                with httpx.Client(timeout=self.timeout, follow_redirects=True) as client:
                    resp = client.get(url, headers=headers, params=params, follow_redirects=True)
            if allow_not_modified and resp.status_code == 304:
                return resp
            resp.raise_for_status()
            return resp
        except httpx.HTTPError as exc:
            raise GitHubToolError(f"GitHub GET {endpoint} failed: {exc.__class__.__name__}") from exc

    def _finalize(self, raw_text: str) -> str:
        return str(self.sanitize(raw_text))[:MAX_TOOL_OUTPUT_CHARS]

    def read_file(self, repo: str, path: str, ref: str | None = None) -> str:
        """Read a file's text contents from a repository at an optional git ref."""
        repo = _validate_repo(repo)
        clean_path = _clean_repo_path(path)
        params = {"ref": ref} if ref else None
        resp = self._get(f"/repos/{repo}/contents/{clean_path}", params=params)
        data = resp.json()
        if isinstance(data, list):
            raise GitHubToolError(f"Expected file at {clean_path!r}, got directory listing")
        if not isinstance(data, dict):
            raise GitHubToolError(f"Unexpected contents payload for {clean_path!r}")

        encoding = data.get("encoding")
        content = data.get("content", "")
        if encoding == "base64":
            decoded = base64.b64decode(content).decode("utf-8", errors="replace")
        elif isinstance(content, str):
            decoded = content
        else:
            raise GitHubToolError(f"Unsupported file encoding {encoding!r} for {clean_path!r}")
        result = self._finalize(decoded)
        self.read_files[clean_path] = result
        return result

    def get_repo_tree(
        self,
        repo: str,
        ref: str,
        *,
        max_entries: int = DEFAULT_MAX_TREE_ENTRIES,
    ) -> list[str]:
        """Fetch recursive git tree blob paths once per (repo, ref), capped at max_entries."""
        repo = _validate_repo(repo)
        clean_ref = (ref or "").strip()
        if not clean_ref:
            raise GitHubToolError("Git ref is required for repository tree lookup")
        cache_key = (repo, clean_ref)
        if cache_key in self._tree_cache:
            return list(self._tree_cache[cache_key])

        resp = self._get(
            f"/repos/{repo}/git/trees/{clean_ref}",
            params={"recursive": "1"},
        )
        data = resp.json()
        entries = list(data.get("tree") or []) if isinstance(data, dict) else []
        cap = max(1, int(max_entries))
        paths: list[str] = []
        seen: set[str] = set()
        for item in entries:
            if not isinstance(item, dict):
                continue
            if item.get("type") not in {None, "blob"}:
                continue
            raw_path = str(item.get("path") or "").strip().lstrip("/")
            if not raw_path or raw_path in seen:
                continue
            seen.add(raw_path)
            paths.append(raw_path)
            if len(paths) >= cap:
                break
        self._tree_cache[cache_key] = paths
        return list(paths)

    def list_files(self, repo: str, path: str = "", ref: str | None = None) -> str:
        """List files and subdirectories in a repository path at an optional git ref."""
        repo = _validate_repo(repo)
        clean_path = _clean_repo_path(path, allow_empty=True)
        endpoint = f"/repos/{repo}/contents/{clean_path}" if clean_path else f"/repos/{repo}/contents"
        params = {"ref": ref} if ref else None
        resp = self._get(endpoint, params=params)
        data = resp.json()
        if isinstance(data, dict):
            lines = [f"{data.get('type', 'file')} {data.get('path', clean_path)}"]
        elif isinstance(data, list):
            lines = [
                f"{item.get('type', 'file')} {item.get('path', item.get('name', ''))}"
                for item in data
            ]
        else:
            raise GitHubToolError(f"Unexpected listing payload for {clean_path!r}")
        return self._finalize("\n".join(lines))

    def git_diff_since_last_green(self, repo: str, branch: str) -> str:
        """Fetch unified diff between the latest passing workflow run and branch head."""
        repo = _validate_repo(repo)
        if not branch or not branch.strip():
            raise GitHubToolError("Branch name must not be empty")

        runs_resp = self._get(
            f"/repos/{repo}/actions/runs",
            params={"branch": branch, "status": "completed", "per_page": 20},
        )
        runs = runs_resp.json().get("workflow_runs", [])
        green_run = next((r for r in runs if r.get("conclusion") == "success" and r.get("head_sha")), None)
        if green_run is None:
            return self._finalize(f"No previous green workflow run found for branch {branch}")

        base_sha = green_run["head_sha"]
        compare_resp = self._get(
            f"/repos/{repo}/compare/{base_sha}...{branch}",
            accept="application/vnd.github.diff",
        )
        content_type = compare_resp.headers.get("content-type", "")
        if "json" in content_type:
            files = compare_resp.json().get("files", [])
            diff_text = "\n".join(
                f"--- a/{f.get('filename', '')}\n+++ b/{f.get('filename', '')}\n{f.get('patch', '')}"
                for f in files
            )
        else:
            diff_text = compare_resp.text
        return self._finalize(diff_text)

    def as_dict(
        self,
        default_repo: str | None = None,
        default_ref: str | None = None,
        default_branch: str | None = None,
    ) -> dict[str, Callable[..., str]]:
        """Return read-only tool mapping suitable for graph deps.tools."""
        if default_repo is None:
            return {
                "read_file": self.read_file,
                "list_files": self.list_files,
                "git_diff_since_last_green": self.git_diff_since_last_green,
            }

        def _read_file(path: str, repo: str = default_repo, ref: str | None = default_ref) -> str:
            return self.read_file(repo, path, ref)

        def _list_files(path: str = "", repo: str = default_repo, ref: str | None = default_ref) -> str:
            return self.list_files(repo, path, ref)

        def _git_diff(branch: str | None = default_branch, repo: str = default_repo) -> str:
            if not branch:
                raise GitHubToolError("Branch name must not be empty")
            return self.git_diff_since_last_green(repo, branch)

        return {
            "read_file": _read_file,
            "list_files": _list_files,
            "git_diff_since_last_green": _git_diff,
        }


def read_file(
    repo: str,
    path: str,
    ref: str | None = None,
    *,
    http_client: httpx.Client | None = None,
    sanitize: Callable[[str], str] | None = None,
) -> str:
    return GitHubReadTools(http_client=http_client, sanitize=sanitize).read_file(repo, path, ref)


def list_files(
    repo: str,
    path: str = "",
    ref: str | None = None,
    *,
    http_client: httpx.Client | None = None,
    sanitize: Callable[[str], str] | None = None,
) -> str:
    return GitHubReadTools(http_client=http_client, sanitize=sanitize).list_files(repo, path, ref)


def git_diff_since_last_green(
    repo: str,
    branch: str,
    *,
    http_client: httpx.Client | None = None,
    sanitize: Callable[[str], str] | None = None,
) -> str:
    return GitHubReadTools(http_client=http_client, sanitize=sanitize).git_diff_since_last_green(repo, branch)
