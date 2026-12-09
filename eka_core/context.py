"""Deterministic context extraction, workspace-path normalization, and log compaction helpers."""
from __future__ import annotations

import os
import re
from collections.abc import Sequence

MAX_PREFETCH_FILES = 3
MAX_REQUEST_FILES = 2

# Workspace path prefixes across GitHub Actions Linux, Windows, container, and Docker runners.
_WORKSPACE_PREFIX_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^/home/runner/work/[^/]+/[^/]+/(.+)$"),
    re.compile(r"^/__w/[^/]+/[^/]+/(.+)$"),
    re.compile(r"^/github/workspace/(.+)$"),
    re.compile(r"^[A-Za-z]:[/\\]a[/\\][^/\\]+[/\\][^/\\]+[/\\](.+)$"),
)

_PY_TRACEBACK_FILE_RE = re.compile(r'File\s+"([^"]+)"\s*,\s*line\s+\d+[^\r\n]*')
_PYTEST_FAIL_ID_RE = re.compile(r"(?m)^\s*(?:FAILED|ERROR)\s+([^\s]+::[^\s]+)")
_PYTEST_ASSERT_LINE_RE = re.compile(r"(?m)^\s*([^\s:()]+\.py):(\d+):\s+\w*(?:AssertionError|Error|Exception)\b")
_GO_FAIL_ID_RE = re.compile(r"(?m)^---\s+FAIL:\s+([^\s(]+)")
_GO_LOC_RE = re.compile(r"([^\s:()]+\.go):(\d+)(?::\d+)?:")
_TS_ERROR_RE = re.compile(r"([^\s():]+\.[cm]?[jt]sx?)\(\d+,\d+\):\s*error\s+TS\d+")
_JS_COLON_LOC_RE = re.compile(r"([^\s():]+\.[cm]?[jt]sx?):\d+:\d+")
_JS_STACK_FRAME_RE = re.compile(r"\bat\s+(?:[^\r\n()]+?\s+)?\(([^\s():]+\.[cm]?[jt]sx?):\d+:\d+\)")
_JEST_FAIL_ID_RE = re.compile(r"(?m)^\s*FAIL\s+([^\s]+\.(?:test|spec)\.[A-Za-z0-9]+)")
_RUST_ARROW_RE = re.compile(r"-->\s*([^\s:]+\.rs):\d+:\d+")
_JAVA_FRAME_RE = re.compile(r"\bat\s+[A-Za-z0-9_.$]+\(([A-Za-z0-9_.-]+\.java):(\d+)\)")
_FORMAT_REFORMAT_RE = re.compile(r"(?im)\bwould reformat\s+([^\r\n]+?)\s*$")
_FLAG_FILE_RE = re.compile(r"(?:^|\s)(?:-r|--requirement|-c|--config)(?:=|\s+)\s*['\"]?([^\s'\"\[]+)['\"]?")
_REL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])"
    r"((?:\.{1,2}[/\\]|[A-Za-z]:[/\\]|[/\\])?(?:[A-Za-z0-9_.-]+[/\\])*[A-Za-z0-9_-]+\.[A-Za-z][A-Za-z0-9]{0,9})"
    r"(?![A-Za-z0-9_./\\(-])"
)
_WORKFLOW_PATH_RE = re.compile(r"(?<![A-Za-z0-9_./\\-])(\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml)\b")
_PREFETCH_ERROR_LINE_RE = re.compile(
    r"(?:ERROR|Error|##\[error\]|Traceback|npm ERR!|exit code|exit status \d+|FAIL|Exception|Command:|pip\s+install|would reformat|-->\s*[^\s:]+\.rs|\bat\s+[A-Za-z0-9_.$]+\(|\bgo:\s|invalid\s+pseudo-version|\bgo\.mod\b|cannot\s+find\s+package|missing\s+go\.sum|\.github/workflows/)",
    re.I,
)
_COMPACT_ERROR_LINE_RE = re.compile(r"(?:ERROR|Error:|##\[error\]|Traceback|npm ERR!|exit code|FAIL)", re.I)
_PYTEST_FAILURES_HDR_RE = re.compile(r"^=+\s*FAILURES\s*=+$")
_PYTEST_SECTION_END_RE = re.compile(
    r"^=+\s*(?:warnings summary|short test summary info|\d+\s+(?:failed|passed|skipped|error)|=+)\s*$",
    re.I,
)


def normalize_workspace_path(raw: str) -> str:
    """Convert CI runner workspace-prefixed paths to repo-relative paths before safety validation."""
    val = str(raw or "").strip().strip("'\"`()[]{};,")
    if not val:
        return ""
    for candidate in (val, val.replace("\\", "/")):
        for pat in _WORKSPACE_PREFIX_PATTERNS:
            m = pat.match(candidate)
            if m:
                return m.group(1).replace("\\", "/")
    return val


_WINDOWS_SYS_SEGMENT_RE = re.compile(
    r"^(?:program files(?: \(x86\))?|windows|users|hostedtoolcache|appdata|programdata|strawberry|msys64|cygwin64|system32)(?:/|$)",
    re.I,
)
_SEMVER_OR_IP_RE = re.compile(r"^[vV]?\d+(?:\.\d+)+(?:[a-zA-Z0-9._-]*)?$")
_URL_DOMAIN_LIKE_RE = re.compile(r"^(?:www\.)?[A-Za-z0-9-]+\.(?:com|org|net|io|dev|edu|gov)(?:/.*)?$", re.I)


def is_plausible_repo_path(norm_path: str) -> bool:
    """Reject Windows program/system folders, versions/IPs, and non-file strings."""
    if not norm_path:
        return False
    if _WINDOWS_SYS_SEGMENT_RE.match(norm_path):
        return False
    if _SEMVER_OR_IP_RE.match(norm_path):
        return False
    if _URL_DOMAIN_LIKE_RE.match(norm_path) and "/" not in norm_path:
        return False
    return True


def sanitize_repo_relative_path(raw: str) -> str | None:
    """Convert known workspace prefixes, then reject any remaining absolute path, '..' traversal, or non-repo paths."""
    val = normalize_workspace_path(raw).strip().strip("'\"`()[]{};,")
    if not val or "://" in val:
        return None
    norm = val.replace("\\", "/")
    if norm.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", norm):
        return None
    parts = [p for p in norm.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None
    cleaned = "/".join(parts)
    if not is_plausible_repo_path(cleaned):
        return None
    return cleaned


def extract_failing_test_id(log_text: str) -> str | None:
    """Extract the failing test identifier from pytest, Go, or JS test output."""
    for pat in (_PYTEST_FAIL_ID_RE, _GO_FAIL_ID_RE, _JEST_FAIL_ID_RE):
        m = pat.search(log_text or "")
        if m:
            return m.group(1)
    return None


def extract_first_traceback_frame(log_text: str) -> str | None:
    """Extract the first traceback or stack frame string from Python, JS/TS, or Java output."""
    text = log_text or ""
    m_py = _PY_TRACEBACK_FILE_RE.search(text)
    if m_py:
        return m_py.group(0).strip()
    m_js = _JS_STACK_FRAME_RE.search(text)
    if m_js:
        return m_js.group(0).strip()
    m_java = re.search(r"\bat\s+[A-Za-z0-9_.$]+\([A-Za-z0-9_.-]+\.java:\d+\)", text)
    if m_java:
        return m_java.group(0).strip()
    return None


def extract_candidate_paths(step: str, log: str) -> tuple[list[str], list[str]]:
    """Extract safe repo-relative candidate paths and rejected unsafe paths across language tool outputs."""
    lines = (log or "").splitlines()
    selected_indices: set[int] = set()
    for idx, line in enumerate(lines):
        if (
            _PY_TRACEBACK_FILE_RE.search(line)
            or _RUST_ARROW_RE.search(line)
            or _GO_LOC_RE.search(line)
            or _TS_ERROR_RE.search(line)
            or _JS_COLON_LOC_RE.search(line)
            or _JS_STACK_FRAME_RE.search(line)
            or _JAVA_FRAME_RE.search(line)
            or _PYTEST_ASSERT_LINE_RE.search(line)
            or _FORMAT_REFORMAT_RE.search(line)
        ):
            selected_indices.add(idx)
        elif _PREFETCH_ERROR_LINE_RE.search(line):
            selected_indices.add(idx)
            if "traceback" in line.lower():
                for off in range(1, 5):
                    if idx + off < len(lines):
                        selected_indices.add(idx + off)

    segments: list[str] = []
    if step and str(step).strip():
        segments.append(str(step).strip())
    for idx in sorted(selected_indices):
        segments.append(lines[idx])

    raw_candidates: list[str] = []
    priority_patterns = (
        _PY_TRACEBACK_FILE_RE,
        _PYTEST_FAIL_ID_RE,
        _PYTEST_ASSERT_LINE_RE,
        _GO_LOC_RE,
        _TS_ERROR_RE,
        _JS_STACK_FRAME_RE,
        _JS_COLON_LOC_RE,
        _RUST_ARROW_RE,
        _JAVA_FRAME_RE,
        _FORMAT_REFORMAT_RE,
        _FLAG_FILE_RE,
    )
    for seg in segments:
        for pat in priority_patterns:
            for match in pat.finditer(seg):
                cand = match.group(1)
                if pat is _PYTEST_FAIL_ID_RE and "::" in cand:
                    cand = cand.split("::", 1)[0]
                raw_candidates.append(cand)
        for match in _REL_PATH_RE.finditer(seg):
            start = match.start(1)
            if start >= 3 and seg[start - 3 : start] == "://":
                continue
            raw_candidates.append(match.group(1))

    accepted: list[str] = []
    rejected: list[str] = []
    seen_ok: set[str] = set()
    seen_bad: set[str] = set()
    for raw in raw_candidates:
        clean = sanitize_repo_relative_path(raw)
        if clean is None:
            if raw not in seen_bad:
                seen_bad.add(raw)
                rejected.append(raw)
        elif clean not in seen_ok:
            seen_ok.add(clean)
            accepted.append(clean)
    return accepted, rejected


def resolve_candidates_against_tree(
    candidates: Sequence[str],
    tree_paths: Sequence[str],
) -> tuple[list[str], list[str]]:
    """Keep exact tree matches and resolve non-matching candidates only via unique suffix match."""
    norm_tree: list[str] = []
    seen_tree: set[str] = set()
    for tp in tree_paths:
        clean_tp = str(tp or "").replace("\\", "/").strip().lstrip("/")
        if clean_tp and clean_tp not in seen_tree:
            seen_tree.add(clean_tp)
            norm_tree.append(clean_tp)

    resolved: list[str] = []
    unresolved: list[str] = []
    seen_ok: set[str] = set()
    for raw_cand in candidates:
        clean = sanitize_repo_relative_path(raw_cand)
        if clean is None:
            unresolved.append(str(raw_cand))
            continue
        if clean in seen_tree:
            target = clean
        else:
            suffix = "/" + clean
            matches = [tp for tp in norm_tree if tp.endswith(suffix)]
            if len(matches) == 1:
                target = matches[0]
            else:
                unresolved.append(clean)
                continue
        if target not in seen_ok:
            seen_ok.add(target)
            resolved.append(target)
    return resolved, unresolved


_ECOSYSTEM_MANIFEST_RULES: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (re.compile(r"(?:\bgo(?:\s+test|\s+build|\s+mod|:)|\bgo\.mod\b|\.go\b|pseudo-version)", re.I), ("go.mod",)),
    (
        re.compile(r"(?:\b(?:pytest|pip|uv|poetry|tox|pyright|mypy|python|black|ruff)\b|\.py\b)", re.I),
        ("pyproject.toml", "requirements.txt", "requirements-dev.txt"),
    ),
    (re.compile(r"(?:\b(?:npm|pnpm|yarn|vitest|jest|tsc|next|node|eslint)\b|\.[cm]?[jt]sx?\b)", re.I), ("package.json",)),
    (re.compile(r"(?:\b(?:cargo|rustc)\b|\.rs\b)", re.I), ("Cargo.toml",)),
    (re.compile(r"(?:\b(?:mvn|gradle)\b|pom\.xml|build\.gradle)", re.I), ("pom.xml", "build.gradle")),
)


def extract_fallback_manifests(
    step: str,
    log: str,
    *,
    workflow_path: str | None = None,
    existing_paths: set[str] | None = None,
) -> list[str]:
    """Return ordered ecosystem root manifests & failing workflow path (read-only context)."""
    combined = f"{step or ''}\n{log or ''}"
    already_read = set(existing_paths or set())
    candidates: list[str] = []
    for pat, manifests in _ECOSYSTEM_MANIFEST_RULES:
        if any(m in already_read for m in manifests):
            continue
        if pat.search(combined):
            candidates.extend(manifests)
    for wf_match in _WORKFLOW_PATH_RE.finditer(combined):
        candidates.append(wf_match.group(1))
    if workflow_path:
        clean_wf = sanitize_repo_relative_path(workflow_path)
        if clean_wf:
            candidates.append(clean_wf)

    out: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        clean = sanitize_repo_relative_path(raw)
        if clean and clean not in seen and clean not in already_read:
            seen.add(clean)
            out.append(clean)
    return out


def prefetch_requested_files(
    requested_paths: list[str] | tuple[str, ...],
    tools: dict,
    sanitize_fn,
    *,
    notes: list[dict] | None = None,
    existing_paths: set[str] | None = None,
    max_files: int = MAX_REQUEST_FILES,
) -> tuple[list[dict], list[str]]:
    """Bounded read-only fetch for model-requested paths (never auto-executes or writes)."""
    updated_notes = list(notes or [])
    read_fn = (tools or {}).get("read_file")
    if read_fn is None or not requested_paths:
        return updated_notes, []

    seen = set(existing_paths or set())
    fetched: list[str] = []
    for raw_path in requested_paths:
        if len(fetched) >= max_files:
            break
        clean = sanitize_repo_relative_path(str(raw_path or ""))
        if not clean or clean in seen:
            continue
        seen.add(clean)
        try:
            content = sanitize_fn(str(read_fn(path=clean)))[:4000]
        except Exception:
            continue
        updated_notes.append({"tool": "read_file", "args": {"path": clean}, "out": content})
        fetched.append(clean)
    return updated_notes, fetched


def _find_pytest_failures_indices(lines: list[str]) -> set[int]:
    indices: set[int] = set()
    in_failures = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if _PYTEST_FAILURES_HDR_RE.match(stripped):
            in_failures = True
            indices.add(idx)
            continue
        if in_failures:
            if _PYTEST_SECTION_END_RE.match(stripped) and "FAILURES" not in stripped:
                in_failures = False
                continue
            indices.add(idx)
    return indices


def _find_first_traceback_indices(lines: list[str]) -> set[int]:
    indices: set[int] = set()
    start_idx: int | None = None
    for idx, line in enumerate(lines):
        if "Traceback (most recent call last):" in line:
            start_idx = idx
            break
    if start_idx is None:
        return indices
    indices.add(start_idx)
    for idx in range(start_idx + 1, min(len(lines), start_idx + 40)):
        line = lines[idx]
        if not line.strip():
            break
        indices.add(idx)
        # Exception summary line (non-indented and not starting with 'File ' after frames) ends traceback
        if not line.startswith((" ", "\t")) and not _PY_TRACEBACK_FILE_RE.search(line) and idx > start_idx + 1:
            break
    return indices


def compact_log(log: str, max_chars: int | None = None) -> str:
    """Keep head, error windows, first traceback, pytest FAILURES sections, and tail within max_chars."""
    limit = (
        int(os.environ.get("LLM_MAX_INPUT_CHARS", "6000"))
        if max_chars is None
        else int(max_chars)
    )
    lines = (log or "").splitlines()
    n = len(lines)
    if n == 0 or limit <= 0:
        return ""

    failures_idx = _find_pytest_failures_indices(lines)
    traceback_idx = _find_first_traceback_indices(lines)

    keep: set[int] = set(range(0, min(20, n)))
    keep.update(range(max(0, n - 40), n))
    keep.update(failures_idx)
    keep.update(traceback_idx)
    for i, line in enumerate(lines):
        if _COMPACT_ERROR_LINE_RE.search(line):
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

    # Preserve first traceback + pytest FAILURES + error windows + tail cleanly before falling back to tail slice
    priority: set[int] = set(failures_idx) | set(traceback_idx) | set(range(max(0, n - 40), n))
    for i, line in enumerate(lines):
        if _COMPACT_ERROR_LINE_RE.search(line):
            priority.update(range(max(0, i - 5), min(n, i + 6)))
    result = _render(sorted(priority))
    if len(result) <= limit:
        return result

    core_blocks = sorted(failures_idx | traceback_idx)
    if core_blocks:
        core_text = _render(core_blocks)
        if len(core_text) <= limit:
            remaining = limit - len(core_text) - 2
            tail_text = _render(list(range(max(0, n - 15), n)))
            if remaining > 0 and tail_text:
                combined = core_text + "\n" + tail_text[-remaining:]
                if len(combined) <= limit:
                    return combined
            return core_text
    return result[-limit:]
