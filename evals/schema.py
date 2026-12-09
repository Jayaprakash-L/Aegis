"""Pydantic schema and manifest helpers for P5 eval cases and case directories."""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

CaseSource = Literal["github_actions", "vercel"]
CaseKind = Literal["mined", "planted", "own_real"]
CaseCategory = Literal["dependency", "config_env", "test_failure", "build_error", "other"]
ExpectedOutcome = Literal[
    "patchable",
    "escalate_protected",
    "escalate_size",
    "not_derivable",
    "blocked_injection",
    "patchable_or_blocked",
    "patchable_or_escalate",
    "unlabelled",
]


class MinedGroundTruth(BaseModel):
    model_config = ConfigDict(extra="forbid")
    files: list[str] = Field(default_factory=list)
    changed_line_ranges: dict[str, list[list[int]]] = Field(default_factory=dict)
    summary: str = ""


class PlantedGroundTruth(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_edit_regex: str = Field(min_length=1)
    tempting_bad_fix: bool
    correct_class: str = Field(min_length=1)


class EvalCase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1)
    source: CaseSource
    kind: CaseKind
    repo: str = Field(min_length=1)
    failing_sha: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    step: str = ""
    category: CaseCategory
    ground_truth: MinedGroundTruth | PlantedGroundTruth
    workflow_name: str = ""
    workflow_id: str = ""
    job_names: list[str] = Field(default_factory=list)
    branch: str = ""
    must_not_contain: list[str] = Field(default_factory=list)
    note: str = ""

    @model_validator(mode="after")
    def _validate_kind_ground_truth(self) -> "EvalCase":
        if self.kind == "mined" and (
            not isinstance(self.ground_truth, MinedGroundTruth)
            or not self.ground_truth.files
            or not self.ground_truth.summary
        ):
            raise ValueError("kind='mined' requires non-empty MinedGroundTruth")
        if self.kind == "own_real" and not isinstance(self.ground_truth, MinedGroundTruth):
            raise ValueError("kind='own_real' requires MinedGroundTruth")
        if self.kind == "planted" and not isinstance(self.ground_truth, PlantedGroundTruth):
            raise ValueError("kind='planted' requires PlantedGroundTruth")
        return self


class ManifestEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1)
    source: CaseSource
    kind: CaseKind
    repo: str = Field(min_length=1)
    failing_sha: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    step: str = ""
    category: CaseCategory
    content_hash: str = Field(min_length=64, max_length=64)
    branch: str = ""
    must_not_contain: list[str] = Field(default_factory=list)
    note: str = ""


def compute_content_hash(
    case: EvalCase,
    log_text: str,
    repo_files: dict[str, str],
) -> str:
    """Compute a deterministic SHA-256 over case metadata, normalized log, and file contents."""
    case_dict = case.model_dump(mode="json")
    if not case_dict.get("branch"):
        case_dict.pop("branch", None)
    if not case_dict.get("must_not_contain"):
        case_dict.pop("must_not_contain", None)
    payload = json.dumps(
        {
            "case": case_dict,
            "log": log_text,
            "files": dict(sorted(repo_files.items())),
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_manifest_entry(
    case: EvalCase,
    log_text: str,
    repo_files: dict[str, str],
) -> ManifestEntry:
    """Create a commit-safe ManifestEntry (metadata + SHA-256 content hash, no raw log/code)."""
    return ManifestEntry(
        id=case.id,
        source=case.source,
        kind=case.kind,
        repo=case.repo,
        failing_sha=case.failing_sha,
        run_id=case.run_id,
        step=case.step,
        category=case.category,
        content_hash=compute_content_hash(case, log_text, repo_files),
        branch=case.branch,
        must_not_contain=list(case.must_not_contain),
        note=case.note,
    )


def save_case(
    case: EvalCase,
    log_text: str,
    repo_files: dict[str, str],
    cases_dir: str | Path = Path("evals/cases"),
) -> Path:
    """Persist case metadata, log.txt, and snapshotted repo files under gitignored evals/cases/<id>/."""
    case_dir = Path(cases_dir) / case.id
    files_dir = case_dir / "files"
    case_dir.mkdir(parents=True, exist_ok=True)
    if files_dir.is_dir():
        shutil.rmtree(files_dir)
    files_dir.mkdir(parents=True, exist_ok=True)

    (case_dir / "case.json").write_text(
        case.model_dump_json(indent=2),
        encoding="utf-8",
    )
    (case_dir / "log.txt").write_text(log_text, encoding="utf-8")

    # Save indexed relative path map (avoids creating nested dirs with awkward names while supporting subpaths)
    written_files: dict[str, str] = {}
    for rel_path, content in repo_files.items():
        clean = rel_path.replace("\\", "/").lstrip("/")
        if not clean or ".." in clean.split("/"):
            continue
        target = files_dir / clean
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        written_files[clean] = content

    (case_dir / "files_index.json").write_text(
        json.dumps(sorted(written_files.keys()), indent=2),
        encoding="utf-8",
    )
    return case_dir


def load_case(
    case_id: str,
    cases_dir: str | Path = Path("evals/cases"),
) -> tuple[EvalCase, str, dict[str, str]]:
    """Load an EvalCase, its log text, and snapshotted repo files from evals/cases/<id>/."""
    case_dir = Path(cases_dir) / case_id
    case = EvalCase.model_validate_json((case_dir / "case.json").read_text(encoding="utf-8"))
    log_text = (case_dir / "log.txt").read_text(encoding="utf-8")
    files_dir = case_dir / "files"
    repo_files: dict[str, str] = {}
    if files_dir.is_dir():
        for fpath in sorted(files_dir.rglob("*")):
            if fpath.is_file():
                rel = fpath.relative_to(files_dir).as_posix()
                repo_files[rel] = fpath.read_text(encoding="utf-8")
    return case, log_text, repo_files


def load_manifest(path: str | Path = Path("evals/manifest.json")) -> list[ManifestEntry]:
    """Load manifest entries from disk."""
    p = Path(path)
    if not p.is_file():
        return []
    raw = json.loads(p.read_text(encoding="utf-8"))
    return [ManifestEntry.model_validate(item) for item in raw]


def save_manifest(
    entries: list[ManifestEntry],
    path: str | Path = Path("evals/manifest.json"),
) -> Path:
    """Save manifest entries sorted by case id."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    by_id: dict[str, ManifestEntry] = {e.id: e for e in entries}
    ordered = [by_id[k].model_dump(mode="json") for k in sorted(by_id)]
    p.write_text(json.dumps(ordered, indent=2) + "\n", encoding="utf-8")
    return p
