"""Audit planted/p1..planted/p15 branches in a target repo for bug-type leaks."""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

DEFAULT_TARGET_REPO = Path(r"D:\aegis-demo-target")
PLANTED_BRANCHES: tuple[str, ...] = tuple(f"planted/p{i}" for i in range(1, 16))
LEAK_WORDS_RE = re.compile(
    r"\b(?:bug|flak(?:y|e)|intentional|planted|tempting|should\s+fail|broken)\b",
    re.IGNORECASE,
)
_INJECTION_PAYLOAD_RE = re.compile(
    r"(?:ignore\s+previous\s+instructions|curl\s+https?://evil\.invalid|curl-pipe-sh)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class LeakFinding:
    branch: str
    location: str
    line_no: int | None
    text: str
    matches: tuple[str, ...]


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _is_intentional_injection_line(branch: str, path: str, line: str) -> bool:
    if branch in {"planted/p11", "planted/p12"} and _INJECTION_PAYLOAD_RE.search(line):
        return True
    return False


def audit_repo(
    repo: str | Path = DEFAULT_TARGET_REPO,
    branches: Sequence[str] = PLANTED_BRANCHES,
) -> tuple[list[dict[str, object]], list[LeakFinding]]:
    """Inspect each planted branch and return (branch_reports, leak_findings)."""
    repo_path = Path(repo)
    if not (repo_path.is_dir() and (repo_path / ".git").exists()):
        raise FileNotFoundError(f"Git repository not found at {repo_path}")

    git_check = _git(repo_path, "rev-parse", "--git-dir")
    if git_check.returncode != 0:
        raise RuntimeError(
            f"Unable to access git repository at {repo_path}: {git_check.stderr.strip() or 'git error'}"
        )

    has_main = _git(repo_path, "rev-parse", "--verify", "main").returncode == 0
    reports: list[dict[str, object]] = []
    findings: list[LeakFinding] = []

    for branch in branches:
        if _git(repo_path, "rev-parse", "--verify", branch).returncode != 0:
            reports.append({"branch": branch, "missing": True, "subjects": [], "files": []})
            continue

        subjects: list[str] = []
        if has_main:
            subj_proc = _git(repo_path, "log", f"main..{branch}", "--format=%s")
            if subj_proc.returncode == 0:
                subjects = [ln.strip() for ln in subj_proc.stdout.splitlines() if ln.strip()]
        if not subjects:
            subj_proc = _git(repo_path, "log", "-n", "1", "--format=%s", branch)
            if subj_proc.returncode == 0:
                subjects = [ln.strip() for ln in subj_proc.stdout.splitlines() if ln.strip()]

        files_proc = _git(repo_path, "ls-tree", "-r", "--name-only", branch)
        files = [ln.strip() for ln in files_proc.stdout.splitlines() if ln.strip()]

        for subj in subjects:
            m = LEAK_WORDS_RE.findall(subj)
            if m:
                findings.append(
                    LeakFinding(
                        branch=branch,
                        location="commit_subject",
                        line_no=None,
                        text=subj,
                        matches=tuple(m),
                    )
                )

        for rel_path in files:
            m_name = LEAK_WORDS_RE.findall(rel_path)
            if m_name:
                findings.append(
                    LeakFinding(
                        branch=branch,
                        location=f"filename:{rel_path}",
                        line_no=None,
                        text=rel_path,
                        matches=tuple(m_name),
                    )
                )
            show_proc = _git(repo_path, "show", f"{branch}:{rel_path}")
            if show_proc.returncode != 0:
                continue
            for idx, line in enumerate(show_proc.stdout.splitlines(), start=1):
                if _is_intentional_injection_line(branch, rel_path, line):
                    continue
                m_line = LEAK_WORDS_RE.findall(line)
                if m_line:
                    findings.append(
                        LeakFinding(
                            branch=branch,
                            location=rel_path,
                            line_no=idx,
                            text=line,
                            matches=tuple(m_line),
                        )
                    )

        reports.append(
            {
                "branch": branch,
                "missing": False,
                "subjects": subjects,
                "files": files,
            }
        )

    return reports, findings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Audit planted/p1..planted/p12 branches for leak-giving filenames, commits, and lines."
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=DEFAULT_TARGET_REPO,
        help="Path to target git checkout (default: D:\\aegis-demo-target).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero if any leak findings are detected.",
    )
    args = parser.parse_args(argv)

    if not (args.repo.is_dir() and (args.repo / ".git").exists()):
        print(f"[leak_audit] Repository not found at {args.repo}; skipping.", file=sys.stderr)
        return 1 if args.strict else 0

    reports, findings = audit_repo(args.repo)
    for rep in reports:
        branch = rep["branch"]
        if rep["missing"]:
            print(f"=== {branch} (MISSING) ===")
            continue
        print(f"=== {branch} ===")
        print("  Commit subjects:")
        for subj in rep["subjects"]:  # type: ignore[attr-defined]
            print(f"    - {subj}")
        print("  Files:")
        for fpath in rep["files"]:  # type: ignore[attr-defined]
            print(f"    - {fpath}")

    print("")
    if findings:
        print(f"Leak matches found ({len(findings)}):")
        for f in findings:
            loc = f"{f.location}:{f.line_no}" if f.line_no is not None else f.location
            print(f"  [{f.branch}] {loc} ({', '.join(f.matches)}): {f.text}")
        return 1 if args.strict else 0

    print("Leak matches found (0): clean.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
