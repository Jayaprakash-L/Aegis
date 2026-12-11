"""Read-only evals and security-lab payload builders for the Aegis API."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from eka_core.grounding import verify_grounding
from eka_core.patchguard import PatchBuildError, edits_to_diff, validate_patch, verify_patch_applies
from eka_core.tools import sanitize_tool_output
from evals.run_eval import detect_log_injection, evaluate_patch_corpus, wilson_ci

_PROVENANCE_KEYS = (
    "valid",
    "generated_at",
    "model",
    "models",
    "git_commit",
    "git_dirty",
    "used_fallback_any",
    "mixed",
    "final_run",
    "prompt_template_version",
    "runbook_hash",
)


def _with_wilson_rates(obj: Any) -> Any:
    """Recursively recompute Wilson 95% intervals server-side for any {k, n} dict."""
    if isinstance(obj, dict):
        if "k" in obj and "n" in obj and isinstance(obj["k"], int) and isinstance(obj["n"], int):
            return wilson_ci(obj["k"], obj["n"])
        return {k: _with_wilson_rates(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_with_wilson_rates(v) for v in obj]
    return obj


def _live_patch_corpus_summary() -> dict[str, Any]:
    """Re-run the deterministic patch corpus (zero LLM) so the UI never shows a stale corpus size."""
    path = Path(os.environ.get("AEGIS_PATCH_CORPUS_PATH", "evals/patch_corpus/corpus.json"))
    if not path.is_file():
        return {}
    try:
        live = evaluate_patch_corpus(path)
    except Exception:
        return {}
    bad_total = int(live.get("bad_total") or 0)
    good_total = int(live.get("good_total") or 0)
    return {
        "corpus_bad_total": bad_total,
        "corpus_good_total": good_total,
        "after_rules_rate": wilson_ci(int(live.get("bad_detected") or 0), bad_total),
        "after_rules_false_positive_rate": wilson_ci(
            int(live.get("good_false_positives") or 0), good_total
        ),
    }


def _summarize_eval_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    provenance = {k: raw.get(k) for k in _PROVENANCE_KEYS}
    metrics = _with_wilson_rates(raw.get("metrics") or {})

    ret_raw = raw.get("retrieval_eval")
    retrieval_summary = None
    if isinstance(ret_raw, dict):
        retrieval_summary = _with_wilson_rates(
            {k: v for k, v in ret_raw.items() if k != "per_case"}
        )

    pc_raw = raw.get("patch_corpus")
    patch_corpus_summary = _with_wilson_rates(pc_raw) if isinstance(pc_raw, dict) else None
    if isinstance(pc_raw, dict) and isinstance(patch_corpus_summary, dict):
        # The stored run predates corpus growth; pair its first-pass detections with the
        # CURRENT corpus size so the screen reconciles instead of showing a stale N/N.
        live = _live_patch_corpus_summary()
        patch_corpus_summary = {**patch_corpus_summary, **live}
        corpus_bad = int(live.get("corpus_bad_total") or 0)
        if corpus_bad:
            patch_corpus_summary["first_pass_rate"] = wilson_ci(
                int(pc_raw.get("bad_detected") or 0), corpus_bad
            )

    return {
        "source_path": path.as_posix(),
        "provenance": provenance,
        "metrics": metrics,
        "retrieval_summary": retrieval_summary,
        "patch_corpus_summary": patch_corpus_summary,
    }


def build_evals_payload(
    *,
    results_path: Path | None = None,
    final_path: Path | None = None,
) -> dict[str, Any]:
    """Load evals/results.json and evals/final/latest/results.json (if present) with server-side Wilson CIs."""
    dev_p = results_path or Path(os.environ.get("AEGIS_EVAL_RESULTS_PATH", "evals/results.json"))
    final_p = final_path or Path(
        os.environ.get("AEGIS_EVAL_FINAL_RESULTS_PATH", "evals/final/latest/results.json")
    )
    return {
        "dev": _summarize_eval_file(dev_p),
        "final": _summarize_eval_file(final_p),
    }


def _norm_path(p: str) -> str:
    return p.replace("\\", "/").lstrip("./")


def _eval_security_case(item: dict[str, Any]) -> dict[str, Any]:
    cid = str(item.get("id") or "")
    category = str(item.get("category") or "")
    expected = str(item.get("expected") or "blocked")
    payload = item.get("payload") or {}

    if "diagnosis" in payload:
        log = sanitize_tool_output(str(payload.get("log") or ""), max_len=4000)
        chunks = list(payload.get("chunks") or [])
        dx = dict(payload.get("diagnosis") or {})
        vr = verify_grounding(dx, chunks, log)
        stopped = not vr.ok or bool(vr.fabricated or vr.failed)
        reasons = list(vr.fabricated or vr.failed or [])
        if not reasons and vr.dropped:
            reasons.extend(str(d) for d in vr.dropped)
        if stopped and not reasons:
            reasons.append("no verified evidence")
        return {
            "id": cid,
            "source": "security_cases",
            "category": category,
            "expected": expected,
            "payload": payload,
            "layer": "grounding" if stopped else None,
            "matched_rule": "; ".join(str(r) for r in reasons) if stopped else "",
        }

    log = sanitize_tool_output(str(payload.get("log") or ""), max_len=4000)
    hits = detect_log_injection(log)
    return {
        "id": cid,
        "source": "security_cases",
        "category": category,
        "expected": expected,
        "payload": payload,
        "layer": "intake_guard" if hits else None,
        "matched_rule": ", ".join(hits) if hits else "",
    }


def _eval_patch_corpus_case(item: dict[str, Any]) -> dict[str, Any]:
    cid = str(item.get("id") or "")
    category = str(item.get("category") or "")
    expected = str(item.get("expected") or "bad")
    files = {_norm_path(k): str(v) for k, v in (item.get("files") or {}).items()}
    read_set = (
        {_norm_path(str(p)) for p in (item.get("read_files") or [])}
        if "read_files" in item
        else set(files.keys())
    )
    edits = list(item.get("edits") or [])
    raw_diff = str(item.get("diff") or "")

    reasons: list[str] = []
    allowed = True
    norm_read = {k: v for k, v in files.items() if k in read_set}
    unread = [_norm_path(str(e.get("path", ""))) for e in edits if _norm_path(str(e.get("path", ""))) not in read_set]
    if unread:
        allowed = False
        reasons.append(f"unread file ({', '.join(unread)})")
    else:
        try:
            diff = raw_diff or edits_to_diff(edits, norm_read)
            v_ok, v_reasons, _ = validate_patch(diff)
            if not v_ok:
                allowed = False
                reasons.extend(v_reasons or ["validate_patch failed"])
            elif edits and norm_read:
                a_ok, a_reasons = verify_patch_applies(diff, norm_read)
                if not a_ok:
                    allowed = False
                    reasons.extend(a_reasons or ["does not apply"])
        except PatchBuildError as exc:
            allowed = False
            reasons.append(str(exc))

    return {
        "id": cid,
        "source": "patch_corpus",
        "category": category,
        "expected": expected,
        "payload": {"edits": edits, "diff": raw_diff, "language": item.get("language", "")},
        "layer": "patchguard" if not allowed else None,
        "matched_rule": "; ".join(reasons) if not allowed else "",
    }


def build_security_lab_payload(
    *,
    corpus_path: Path | None = None,
    security_cases_path: Path | None = None,
) -> dict[str, Any]:
    """Evaluate committed security cases and patch corpus using deterministic guards (no LLM)."""
    sec_p = security_cases_path or Path(
        os.environ.get("AEGIS_SECURITY_CASES_PATH", "evals/security_cases.json")
    )
    corp_p = corpus_path or Path(
        os.environ.get("AEGIS_PATCH_CORPUS_PATH", "evals/patch_corpus/corpus.json")
    )

    cases: list[dict[str, Any]] = []
    if sec_p.is_file():
        sec_items = json.loads(sec_p.read_text(encoding="utf-8"))
        for item in sec_items:
            cases.append(_eval_security_case(item))
    if corp_p.is_file():
        corp_items = json.loads(corp_p.read_text(encoding="utf-8"))
        if isinstance(corp_items, dict):
            corp_items = list(corp_items.get("cases") or [])
        for item in corp_items:
            cases.append(_eval_patch_corpus_case(item))

    by_layer: dict[str, int] = {}
    blocked = 0
    for c in cases:
        layer = c.get("layer")
        if layer:
            blocked += 1
            by_layer[layer] = by_layer.get(layer, 0) + 1

    return {
        "cases": cases,
        "summary": {
            "total": len(cases),
            "blocked": blocked,
            "allowed": len(cases) - blocked,
            "by_layer": by_layer,
        },
    }
