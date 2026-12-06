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
from eka_core.patchguard import validate_patch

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


def run_smoke(
    log_path: Path,
    runbook_path: Path,
    llm: GroqLLM | None = None,
) -> dict[str, Any]:
    """Run one diagnose call in LLM_MODE=record and evaluate grounding + patch guards."""
    log_text = log_path.read_text(encoding="utf-8")
    chunks = build_runbook_chunks(runbook_path)
    client = llm or GroqLLM(mode="record")
    diagnosis = client.diagnose(log_text, chunks, notes=[])
    grounding = verify_grounding(diagnosis, chunks, log_text)
    patch_ok, patch_reasons, patch_files = validate_patch(diagnosis.get("diff", ""))
    return {
        "diagnosis": diagnosis,
        "grounding": grounding,
        "patch": {"ok": patch_ok, "reasons": patch_reasons, "files": patch_files},
    }


def main(argv: list[str] | None = None) -> int:
    _load_env_local()
    parser = argparse.ArgumentParser(description="Smoke test one Groq diagnose call in record mode.")
    parser.add_argument("log_path", type=Path, help="Path to CI log file")
    parser.add_argument("runbook_path", type=Path, help="Path to markdown runbook file")
    args = parser.parse_args(argv)

    result = run_smoke(args.log_path, args.runbook_path)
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
