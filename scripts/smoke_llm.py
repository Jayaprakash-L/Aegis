"""Smoke-test a single Groq diagnose call in LLM_MODE=record against a real log + runbook."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from eka_core.grounding import verify_grounding
from eka_core.llm import GroqLLM
from eka_core.patchguard import PatchBuildError, edits_to_diff, validate_patch, verify_patch_applies

_HEADING_RE = re.compile(r"(?m)^(?=#{1,6}\s+)")


def _load_env_local(path: Path = Path(".env.local")) -> None:
    """Populate unset environment variables from .env.local if present."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def build_runbook_chunks(runbook_path: Path) -> list[dict[str, Any]]:
    """Split a markdown runbook on headings into chunk dicts."""
    text = runbook_path.read_text(encoding="utf-8")
    sections = [part.strip() for part in _HEADING_RE.split(text) if part.strip()]
    return [
        {
            "id": f"runbook:{runbook_path.name}#{idx}",
            "text": section,
            "score": 1.0,
        }
        for idx, section in enumerate(sections, start=1)
    ]


def parse_file_mappings(entries: list[str]) -> dict[str, str]:
    """Parse --file REPO_PATH=LOCAL_PATH entries into {repo_path: file_text}."""
    real_files: dict[str, str] = {}
    for entry in entries:
        if "=" not in entry:
            raise ValueError(f"Expected REPO_PATH=LOCAL_PATH for --file, got {entry!r}")
        repo_path, local_path = entry.split("=", 1)
        clean_repo_path = re.sub(r"^(?:a/|b/|\./)", "", repo_path.strip()).lstrip("/")
        if not clean_repo_path:
            raise ValueError(f"Empty repository path in --file {entry!r}")
        real_files[clean_repo_path] = Path(local_path.strip()).read_text(encoding="utf-8")
    return real_files


def run_smoke(
    log_path: Path,
    runbook_path: Path,
    llm: GroqLLM | None = None,
    file_mappings: list[str] | None = None,
) -> dict[str, Any]:
    """Run one diagnose call in LLM_MODE=record and evaluate grounding + patch guards."""
    log_text = log_path.read_text(encoding="utf-8")
    chunks = build_runbook_chunks(runbook_path)
    client = llm or GroqLLM(mode="record")
    diagnosis = client.diagnose(log_text, chunks, notes=[])
    real_files = parse_file_mappings(file_mappings or [])
    edits = diagnosis.get("edits", [])
    grounding = verify_grounding(diagnosis, chunks, log_text)

    edit_paths = [
        re.sub(r"^(?:a/|b/|\./)", "", str(e.get("path", "")).strip()).lstrip("/")
        for e in edits
    ]
    unread_files = [p for p in edit_paths if p not in real_files]
    unread_blocked = bool(unread_files)

    diff = ""
    if not edits:
        patch = {"ok": False, "reasons": ["no patch proposed"], "files": [], "status": "ESCALATED"}
        applies_res = {"ok": False, "reasons": ["no patch proposed"]}
    else:
        try:
            diff = edits_to_diff(edits, real_files)
        except PatchBuildError as exc:
            patch = {"ok": False, "reasons": [str(exc)], "files": edit_paths}
            applies_res = {"ok": False, "reasons": [str(exc)]}
        else:
            patch_ok, patch_reasons, patch_files = validate_patch(diff)
            applies_ok, applies_reasons = verify_patch_applies(diff, real_files)
            patch = {"ok": patch_ok, "reasons": patch_reasons, "files": patch_files}
            applies_res = {"ok": applies_ok, "reasons": applies_reasons}

    return {
        "diagnosis": diagnosis,
        "diff": diff,
        "grounding": grounding,
        "patch": patch,
        "verify_patch_applies": applies_res,
        "unread_file_rule": {
            "ok": not unread_blocked,
            "unread_files": unread_files,
            "reason": "patch targets unread file" if unread_blocked else "",
        },
    }


def main(argv: list[str] | None = None) -> int:
    _load_env_local()
    parser = argparse.ArgumentParser(description="Smoke test one Groq diagnose call in record mode.")
    parser.add_argument("log_path", type=Path, help="Path to CI log file")
    parser.add_argument("runbook_path", type=Path, help="Path to markdown runbook file")
    parser.add_argument(
        "--file",
        dest="files",
        action="append",
        default=[],
        metavar="REPO_PATH=LOCAL_PATH",
        help="Optional real file mapping for patch apply and unread-file checks",
    )
    args = parser.parse_args(argv)

    result = run_smoke(args.log_path, args.runbook_path, file_mappings=args.files)
    g = result["grounding"]
    p = result["patch"]

    print("=== MODEL JSON ===")
    print(json.dumps(result["diagnosis"], indent=2, ensure_ascii=False))
    print("\n=== VERIFY_GROUNDING ===")
    print(f"ok: {g.ok}")
    print("verified:", json.dumps(g.verified, indent=2, ensure_ascii=False))
    print("failed:", json.dumps(g.failed, indent=2, ensure_ascii=False))
    print("\n=== VALIDATE_PATCH ===")
    print(json.dumps(p, indent=2, ensure_ascii=False))
    print("\n=== VERIFY_PATCH_APPLIES ===")
    print(json.dumps(result["verify_patch_applies"], indent=2, ensure_ascii=False))
    print("\n=== UNREAD_FILE_RULE ===")
    print(json.dumps(result["unread_file_rule"], indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
