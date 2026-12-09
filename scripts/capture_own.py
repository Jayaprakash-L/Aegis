"""Capture a real own failure into evals/manifest.json with kind='own_real' and empty ground_truth."""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Any

import httpx

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from eka_core.graph import extract_candidate_paths
from eka_core.ingest import GitHubActionsAdapter, RawFailure
from eka_core.tools import GitHubReadTools
from eka_core.triage import normalize_log, redact_secrets
from eka_core.vercel import VercelAdapter
from evals.mine import classify_failure_category
from evals.schema import (
    EvalCase,
    ManifestEntry,
    MinedGroundTruth,
    build_manifest_entry,
    load_manifest,
    save_case,
    save_manifest,
)

OWN_REAL_LABEL_NOTE = "A human label in evals/labels.json is required before this own_real case is scored."


def capture_own_case(
    source: str,
    project: str,
    failure_id: str,
    *,
    cases_dir: str | Path = Path("evals/cases"),
    manifest_path: str | Path = Path("evals/manifest.json"),
    vercel_client: httpx.Client | None = None,
    github_client: httpx.Client | None = None,
    raw_failure: RawFailure | None = None,
) -> ManifestEntry:
    """Fetch or accept a RawFailure, store case artifacts, and add an own_real ManifestEntry."""
    if raw_failure is not None:
        raw = raw_failure
    elif source == "vercel":
        adapter = VercelAdapter(projects=[project], http_client=vercel_client)
        fetched = adapter.fetch_failure_by_id(project, failure_id)
        if fetched is None:
            raise ValueError(f"Vercel failure {failure_id!r} not found for project {project!r}")
        raw = fetched
    elif source == "github_actions":
        gh = GitHubActionsAdapter(project, http_client=github_client)
        matches = [
            item
            for item in gh.fetch_failures()
            if item.failure_id == failure_id or item.failure_id.startswith(f"{failure_id}:")
        ]
        if not matches:
            raise ValueError(f"GitHub failure {failure_id!r} not found for repo {project!r}")
        raw = matches[0]
    else:
        raise ValueError(f"Unsupported source: {source!r}")

    clean_log = redact_secrets(normalize_log(raw.log))
    repo_files: dict[str, str] = {}
    if raw.repo and raw.commit_sha:
        reader = GitHubReadTools(http_client=github_client)
        cands, _rej = extract_candidate_paths(raw.step, clean_log)
        for rel in cands:
            try:
                repo_files[rel] = reader.read_file(raw.repo, rel, ref=raw.commit_sha)
            except Exception:
                continue

    category = classify_failure_category(clean_log, raw.step) or "other"
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"own-{source}-{project}-{failure_id}").strip("-")
    case = EvalCase(
        id=safe_id,
        source=source,  # type: ignore[arg-type]
        kind="own_real",
        repo=raw.repo or raw.project,
        failing_sha=raw.commit_sha or "unknown",
        run_id=raw.failure_id,
        step=raw.step,
        category=category,
        ground_truth=MinedGroundTruth(files=[], changed_line_ranges={}, summary=""),
        workflow_name=raw.workflow_name,
        workflow_id=raw.workflow_id,
        job_names=list(raw.job_names),
        note=OWN_REAL_LABEL_NOTE,
    )
    save_case(case, clean_log, repo_files, cases_dir=cases_dir)
    entry = build_manifest_entry(case, clean_log, repo_files)
    entries = load_manifest(manifest_path)
    entries.append(entry)
    save_manifest(entries, path=manifest_path)
    return entry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Capture own_real failure into evals manifest")
    parser.add_argument("source", choices=["vercel", "github_actions"])
    parser.add_argument("project", help="Vercel project name or GitHub owner/repo")
    parser.add_argument("failure_id", help="Deployment ID or workflow run/job ID")
    parser.add_argument("--cases-dir", type=Path, default=Path("evals/cases"))
    parser.add_argument("--manifest", type=Path, default=Path("evals/manifest.json"))
    args = parser.parse_args(argv)

    entry = capture_own_case(
        args.source,
        args.project,
        args.failure_id,
        cases_dir=args.cases_dir,
        manifest_path=args.manifest,
    )
    print(f"Captured {entry.id} ({entry.kind}): {entry.note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
