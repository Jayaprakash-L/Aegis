"""Deterministic failure triage: secret redaction, candidate filtering, fingerprinting, and cache revalidation."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from dataclasses import replace
from typing import Any

from .grounding import verify_grounding
from .ingest import RawFailure
from .patchguard import PatchBuildError, edits_to_diff, verify_patch_applies
from .store import (
    get_incident_by_fingerprint,
    increment_incident_hit,
    save_failure,
    save_normal_log,
)
from .tools import _SECRET_PATTERNS

_EXTRA_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?i)(?:api[-_]?key|api[-_]?token|token|secret)\s*[:=]\s*['\"]?[A-Za-z0-9\-_\.]{16,}['\"]?"),
        "[REDACTED_SECRET]",
    ),
    (re.compile(r"(?i)Authorization\s*:\s*[^\r\n]{10,}"), "Authorization: [REDACTED]"),
)

_FAILURE_STATUSES = frozenset({"failure", "failed", "error", "timed_out", "startup_failure", "action_required"})
_ERROR_LINE_RE = re.compile(r"(?:ERROR|Error:|##\[error\]|Traceback|npm ERR!|exit code)", re.I)
_ANSI_ESCAPE_RE = re.compile(r"(?:\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|(?:\x1b\[|\x9b)[0-9;?]*[ -/]*[@-~]|\x1b[@-Z\\-_])")


def normalize_log(text: str) -> str:
    """Strip BOM and ANSI escape sequences and normalize CRLF/CR line endings to LF."""
    out = str(text or "").lstrip("\ufeff").replace("\ufeff", "")
    out = _ANSI_ESCAPE_RE.sub("", out)
    return out.replace("\r\n", "\n").replace("\r", "\n")

_ISO_TS_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:z|[+-]\d{2}:?\d{2})?\b"
)
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|us|ns|sec|secs|min|mins|[smhd])\b")
_HEX_RE = re.compile(r"\b0x[0-9a-f]+\b|\b[0-9a-f]{7,}\b")
_ABS_PATH_PREFIX_RE = re.compile(r"(?:[a-z]:\\(?:[^\\\s:]+\\)*|/(?:[^/\s:]+/)+)")
_NUMBERS_RE = re.compile(r"\d+")


def redact_secrets(text: str) -> str:
    """Redact tokens, API keys, and Authorization headers before any storage."""
    out = str(text or "")
    for pattern, replacement in _SECRET_PATTERNS:
        out = pattern.sub(replacement, out)
    for pattern, replacement in _EXTRA_SECRET_PATTERNS:
        out = pattern.sub(replacement, out)
    return out


def compact_log(log: str, max_chars: int | None = None) -> str:
    """Keep first 20 lines, +-5 lines around error lines, and last 40 lines within max_chars."""
    limit = (
        int(os.environ.get("LLM_MAX_INPUT_CHARS", "6000"))
        if max_chars is None
        else int(max_chars)
    )
    lines = (log or "").splitlines()
    n = len(lines)
    if n == 0 or limit <= 0:
        return ""

    keep: set[int] = set(range(0, min(20, n)))
    keep.update(range(max(0, n - 40), n))
    for i, line in enumerate(lines):
        if _ERROR_LINE_RE.search(line):
            keep.update(range(max(0, i - 5), min(n, i + 6)))

    def _render(indices: list[int]) -> str:
        out: list[str] = []
        prev = -1
        for idx in indices:
            if idx - prev > 1:
                omitted = idx - prev - 1
                out.append(f"[... omitted {omitted} lines ...]")
            out.append(lines[idx])
            prev = idx
        if n - 1 - prev > 0:
            out.append(f"[... omitted {n - 1 - prev} lines ...]")
        return "\n".join(out)

    sorted_keep = sorted(keep)
    result = _render(sorted_keep)
    if len(result) <= limit:
        return result

    # If still over max_chars, retain error windows and tail first, then head, within limit.
    priority: set[int] = set(range(max(0, n - 40), n))
    for i, line in enumerate(lines):
        if _ERROR_LINE_RE.search(line):
            priority.update(range(max(0, i - 5), min(n, i + 6)))
    trimmed_indices = sorted(priority)
    result = _render(trimmed_indices)
    if len(result) <= limit:
        return result
    return result[-limit:]


def is_candidate(raw: RawFailure) -> bool:
    """Allow only genuine failure states into the diagnostic pipeline."""
    status = (raw.status or "").strip().lower()
    return status in _FAILURE_STATUSES


def _normalize_error_line(line: str) -> str:
    s = line.lower()
    s = _ISO_TS_RE.sub(" ", s)
    s = _UUID_RE.sub(" ", s)
    s = _DURATION_RE.sub(" ", s)
    s = _HEX_RE.sub(" ", s)
    s = _ABS_PATH_PREFIX_RE.sub("", s)
    s = _NUMBERS_RE.sub(" ", s)
    return re.sub(r"\s+", " ", s).strip()


def fingerprint(log: str, step: str) -> str:
    """Compute SHA-256 fingerprint from sorted distinct normalized error lines plus step."""
    distinct_lines = sorted(
        {
            norm
            for line in (log or "").splitlines()
            if _ERROR_LINE_RE.search(line)
            for norm in (_normalize_error_line(line),)
            if norm
        }
    )
    norm_step = re.sub(r"\s+", " ", (step or "").lower()).strip()
    payload = "\n".join(distinct_lines + [f"step:{norm_step}"])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def revalidate(
    incident: dict[str, Any],
    new_log: str,
    real_files: dict[str, str],
    chunks: list[dict[str, Any]] | None = None,
) -> bool:
    """Re-verify stored grounding against new_log and stored patch against current real_files."""
    raw_dx = incident.get("diagnosis", {})
    diagnosis = json.loads(raw_dx) if isinstance(raw_dx, str) else dict(raw_dx)
    raw_edits = incident.get("edits", diagnosis.get("edits", []))
    edits = json.loads(raw_edits) if isinstance(raw_edits, str) else list(raw_edits)

    clean_log = redact_secrets(normalize_log(new_log))
    chunk_list = chunks if chunks is not None else incident.get("chunks", diagnosis.get("chunks", []))
    g = verify_grounding(diagnosis, chunk_list, clean_log)
    if not g.ok:
        return False

    if edits:
        try:
            diff = edits_to_diff(edits, real_files)
        except PatchBuildError:
            return False
    elif diagnosis.get("diff"):
        diff = str(diagnosis["diff"])
    else:
        return False

    applies, _reasons = verify_patch_applies(diff, real_files)
    return applies


def redact_failure(raw: RawFailure) -> RawFailure:
    """Return a copy of RawFailure whose log is normalized and redacted for downstream use."""
    return replace(raw, log=redact_secrets(normalize_log(raw.log)))


def triage_for_diagnosis(
    raw: RawFailure,
    store: sqlite3.Connection,
    *,
    real_files: dict[str, str] | None = None,
    chunks: list[dict[str, Any]] | None = None,
) -> tuple[str, str, dict[str, Any] | None, str]:
    """Triage raw failure and return (route, reason, cached_incident_or_none, normalized_redacted_log)."""
    normalized_redacted = redact_secrets(normalize_log(raw.log))
    decision, reason, incident = route_with_incident(
        replace(raw, log=normalized_redacted),
        store,
        real_files=real_files,
        chunks=chunks,
    )
    return decision, reason, incident, normalized_redacted


def route_with_incident(
    raw: RawFailure,
    store: sqlite3.Connection,
    *,
    real_files: dict[str, str] | None = None,
    chunks: list[dict[str, Any]] | None = None,
) -> tuple[str, str, dict[str, Any] | None]:
    """Normalize log once, redact secrets, classify, and persist a RawFailure without LLM calls."""
    redacted_log = redact_secrets(normalize_log(raw.log))

    if not is_candidate(raw):
        save_normal_log(
            store,
            raw.source,
            raw.project,
            raw.failure_id,
            redacted_log,
        )
        return "IGNORE_NORMAL", f"non-failure status: {raw.status!r}", None

    fp = fingerprint(redacted_log, raw.step)
    incident = get_incident_by_fingerprint(store, fp)
    if incident is not None:
        if real_files is not None and not revalidate(incident, redacted_log, real_files, chunks=chunks):
            reason = f"cache hit failed revalidation for {fp[:12]}"
            save_failure(
                store,
                source=raw.source,
                project=raw.project,
                failure_id=raw.failure_id,
                repo=raw.repo,
                commit_sha=raw.commit_sha,
                step=raw.step,
                fingerprint=fp,
                redacted_log=redacted_log,
                route="NOVEL",
                reason=reason,
            )
            return "NOVEL", reason, None

        increment_incident_hit(store, fp)
        updated_incident = get_incident_by_fingerprint(store, fp)
        reason = f"matched verified incident {fp[:12]}"
        save_failure(
            store,
            source=raw.source,
            project=raw.project,
            failure_id=raw.failure_id,
            repo=raw.repo,
            commit_sha=raw.commit_sha,
            step=raw.step,
            fingerprint=fp,
            redacted_log=redacted_log,
            route="CACHE_HIT",
            reason=reason,
        )
        return "CACHE_HIT", reason, updated_incident

    reason = f"novel failure {fp[:12]}"
    save_failure(
        store,
        source=raw.source,
        project=raw.project,
        failure_id=raw.failure_id,
        repo=raw.repo,
        commit_sha=raw.commit_sha,
        step=raw.step,
        fingerprint=fp,
        redacted_log=redacted_log,
        route="NOVEL",
        reason=reason,
    )
    return "NOVEL", reason, None


def route(
    raw: RawFailure,
    store: sqlite3.Connection,
    *,
    real_files: dict[str, str] | None = None,
    chunks: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Classify and persist a RawFailure without ever calling an LLM."""
    decision, reason, _incident = route_with_incident(
        raw,
        store,
        real_files=real_files,
        chunks=chunks,
    )
    return decision, reason
