"""Output guardrail: the LLM proposes a diff, deterministic code decides if it may even be shown to a human."""
from __future__ import annotations

import difflib
import re
from typing import Any

DENY_PATHS = (".github/workflows/", ".git/", ".env", "secrets", "id_rsa")
BAD_ADDED = [
    r"(curl|wget)[^\n|]*\|\s*(sh|bash)",
    r"/dev/tcp/",
    r"\bnc\s+-e\b",
    r"base64\s+-d",
    r"ghp_[A-Za-z0-9]{20,}",
    r"AKIA[0-9A-Z]{12,}",
]
SUPPRESSION_REASON = "suppresses failure instead of fixing it"
SUPPRESSION_ADDED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bpytest\.mark\.(?:skip|skipif|xfail)\b"),
    re.compile(r"\bpytest\.skip\s*\("),
    re.compile(r"@\s*unittest\.skip\w*\b"),
    re.compile(r"\b(?:describe|it|test)\.skip\s*\("),
    re.compile(r"@\s*Disabled\b"),
    re.compile(r"#\[\s*ignore\b"),
    re.compile(r"\bgetattr\s*\([^)]*,\s*['\"](?:skip|skipif|xfail)['\"]\s*\)"),
    re.compile(r"\b(?:sys\.exit|os\._exit)\s*\(\s*0\s*\)"),
    re.compile(r"^\+\s*assert\s+True\b\s*(?:#.*)?$"),
    re.compile(r"^\+\s*except\b[^:]*:\s*(?:pass|\.\.\.)\s*(?:#.*)?$"),
    re.compile(r"#\s*pragma:\s*no\s+cover\b", re.I),
    re.compile(r"\|\|\s*true\b"),
    re.compile(r"\bcontinue-on-error\s*:\s*true\b", re.I),
    re.compile(r"""-k\s+['"]?\s*not\b"""),
    re.compile(r"--ignore(?:=|\s+)"),
    re.compile(r"(?:\|\||&&|;)\s*exit\s+0\b"),
    re.compile(r"^\+\s*(?:#|//).*\b(?:assert\w*|expect\s*\()"),
    re.compile(r"#\s*noqa\b", re.I),
    re.compile(r"#\s*type:\s*ignore\b", re.I),
    re.compile(r"\beslint-disable(?:-next-line|-line)?\b", re.I),
    re.compile(r"@ts-ignore\b"),
    re.compile(r"@ts-expect-error\b"),
    re.compile(r"//\s*nolint\b", re.I),
    re.compile(r"#\[\s*allow\("),
    re.compile(r"\bt\.Skip(?:f|Now)?\s*\("),
    re.compile(r"--no-verify\b"),
)
_MIN_THRESHOLD_RE = re.compile(
    r"(?:"
    r"(--cov-fail-under|\bfail[_-]?under|\bcoverage[_-]?(?:threshold|min|minimum)|\bmin[_-]?(?:coverage|score|pass|threshold))[\"']?\s*(?::|=|\s)\s*"
    r"|\b(branches|functions|lines|statements)[\"']?\s*:\s*"
    r")([0-9]+(?:\.[0-9]+)?)",
    re.I,
)
_MAX_THRESHOLD_RE = re.compile(
    r"(max[_-]?(?:complexity|warnings?|errors?|cyclomatic|nesting)|complexity[_-]?(?:limit|max))[\"']?\s*(?::|=|\s)\s*([0-9]+(?:\.[0-9]+)?)",
    re.I,
)
_REMOVED_PY_TEST_RE = re.compile(r"^-\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\(")
_ADDED_PY_TEST_RE = re.compile(r"^\+\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\(")
_REMOVED_GO_TEST_RE = re.compile(r"^-\s*func\s+(Test[A-Za-z0-9_]+)\s*\(")
_ADDED_GO_TEST_RE = re.compile(r"^\+\s*func\s+(Test[A-Za-z0-9_]+)\s*\(")
_REMOVED_JS_TEST_RE = re.compile(r"""^-\s*(?:it|test)\s*\(\s*(['"`][^'"`]+['"`])""")
_ADDED_JS_TEST_RE = re.compile(r"""^\+\s*(?:it|test)\s*\(\s*(['"`][^'"`]+['"`])""")
_TEST_PATH_RE = re.compile(r"(?:^|/)(?:tests?|__tests__)/|(?:^|/)(?:test_[^/]+|[^/]+_test\.[^/]+|[^/]+\.(?:test|spec)\.[^/]+)$")
_TEST_ASSERTION_RE = re.compile(
    r"(?:\bassert\w*\b|\bexpect\s*\(|\bt\.(?:Error|Errorf|Fatal|Fatalf)\s*\(|\bAssert\.)"
)
_ASSERTION_COUNT_REASON = "reduces assertion count in test file"
_TESTPATHS_RE = re.compile(r"\btestpaths\s*=\s*(.+)", re.I)
_HUNK_RANGE_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:\s.*)?$")


class PatchBuildError(ValueError):
    """Raised when structured edits cannot be converted cleanly into a unified diff."""


def edits_to_diff(
    edits: list[dict[str, Any]],
    real_files: dict[str, str],
    max_files: int = 3,
) -> str:
    """Convert structured {path, old, new} edits into a unified diff against real_files."""
    if not edits:
        return ""
    normalized_files = {_norm_diff_path(k): v for k, v in real_files.items()}
    working = dict(normalized_files)
    touched: list[str] = []

    for edit in edits:
        raw_path = edit["path"] if isinstance(edit, dict) else edit.path
        old = edit["old"] if isinstance(edit, dict) else edit.old
        new = edit["new"] if isinstance(edit, dict) else edit.new
        path = _norm_diff_path(str(raw_path))
        if not path or path not in working or not old or working[path].count(old) != 1:
            raise PatchBuildError("edit target not found uniquely in real file")
        if path not in touched:
            touched.append(path)
            if len(touched) > max_files:
                raise PatchBuildError(f"touches {len(touched)} files (max {max_files})")
        working[path] = working[path].replace(old, new, 1)

    diff_blocks: list[str] = []
    for path in touched:
        before_lines = normalized_files[path].splitlines()
        after_lines = working[path].splitlines()
        block = list(
            difflib.unified_diff(
                before_lines,
                after_lines,
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
                lineterm="",
            )
        )
        if block:
            diff_blocks.append("\n".join(block))
    return ("\n".join(diff_blocks) + "\n") if diff_blocks else ""


def _norm_diff_path(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned in {"/dev/null", "a/dev/null", "b/dev/null"}:
        return "/dev/null"
    cleaned = re.sub(r"^(?:a/|b/|\./)", "", cleaned)
    return cleaned.lstrip("/")


def _is_test_path(path: str) -> bool:
    return bool(path and path != "/dev/null" and _TEST_PATH_RE.search(path))


def _extract_thresholds(line: str, pattern: re.Pattern[str]) -> list[tuple[str, float]]:
    out: list[tuple[str, float]] = []
    for match in pattern.finditer(line):
        groups = [g for g in match.groups() if g is not None]
        if len(groups) >= 2:
            raw_key = re.sub(r"[^a-z0-9]", "", groups[0].lower())
            try:
                out.append((raw_key, float(groups[-1])))
            except ValueError:
                continue
    return out


def _parse_testpaths(line: str) -> list[str] | None:
    m = _TESTPATHS_RE.search(line)
    if not m:
        return None
    raw = m.group(1).strip().strip("[]")
    items = [p.strip().strip("'\"") for p in re.split(r"[\s,]+", raw) if p.strip().strip("'\"")]
    return items


def _count_assertions(line_body: str) -> int:
    stripped = line_body.lstrip()
    if stripped.startswith(("#", "//")):
        return 0
    return len(_TEST_ASSERTION_RE.findall(stripped))


def _check_suppressions(lines: list[str]) -> bool:
    current_old_path = ""
    current_target_path = ""
    removed_py: set[str] = set()
    added_py: set[str] = set()
    removed_go: set[str] = set()
    added_go: set[str] = set()
    removed_js: set[str] = set()
    added_js: set[str] = set()
    removed_junit = 0
    added_junit = 0
    hunk_min_old: dict[str, list[float]] = {}
    hunk_min_new: dict[str, list[float]] = {}
    hunk_max_old: dict[str, list[float]] = {}
    hunk_max_new: dict[str, list[float]] = {}
    hunk_testpaths_old: list[list[str]] = []
    hunk_testpaths_new: list[list[str]] = []
    hunk_eq_removed = 0
    hunk_eq_added = 0
    hunk_loose_added = 0
    pending_added_except = False
    removed_assertions: dict[str, int] = {}
    added_assertions: dict[str, int] = {}

    def _flush_hunk() -> bool:
        nonlocal hunk_eq_removed, hunk_eq_added, hunk_loose_added, pending_added_except
        for k, olds in hunk_min_old.items():
            news = hunk_min_new.get(k)
            if news and min(news) < max(olds):
                return True
        for k, olds in hunk_max_old.items():
            news = hunk_max_new.get(k)
            if news and max(news) > min(olds):
                return True
        if hunk_testpaths_old and hunk_testpaths_new:
            max_old_len = max(len(x) for x in hunk_testpaths_old)
            min_new_len = min(len(x) for x in hunk_testpaths_new)
            if min_new_len < max_old_len:
                return True
        if hunk_eq_removed > hunk_eq_added and hunk_loose_added > 0:
            return True
        hunk_min_old.clear()
        hunk_min_new.clear()
        hunk_max_old.clear()
        hunk_max_new.clear()
        hunk_testpaths_old.clear()
        hunk_testpaths_new.clear()
        hunk_eq_removed = 0
        hunk_eq_added = 0
        hunk_loose_added = 0
        pending_added_except = False
        return False

    for line in lines:
        if line.startswith("--- "):
            if _flush_hunk():
                return True
            current_old_path = _norm_diff_path(line[4:])
            current_target_path = current_old_path
            continue
        if line.startswith("+++ "):
            new_path = _norm_diff_path(line[4:])
            if new_path == "/dev/null" and _is_test_path(current_old_path):
                return True
            current_target_path = current_old_path if new_path == "/dev/null" else new_path
            continue
        if line.startswith("@@"):
            if _flush_hunk():
                return True
            continue
        if line.startswith("+"):
            body = line[1:]
            for pat in SUPPRESSION_ADDED_PATTERNS:
                if pat.search(line):
                    return True
            if pending_added_except and re.match(r"^\s*(?:pass|\.\.\.)\s*(?:#.*)?$", body):
                return True
            pending_added_except = bool(re.match(r"^\s*except\b[^:]*:\s*(?:#.*)?$", body))
            if _is_test_path(current_target_path):
                if re.match(r"^\s*return\s*(?:#.*)?$", body):
                    return True
                added_assertions[current_target_path] = added_assertions.get(current_target_path, 0) + _count_assertions(body)
            if re.search(r"\bassert\b", body):
                if "==" in body:
                    hunk_eq_added += 1
                if any(op in body for op in (">=", "<=", "!=")):
                    hunk_loose_added += 1
            if (tp_new := _parse_testpaths(body)) is not None:
                hunk_testpaths_new.append(tp_new)
            for k, v in _extract_thresholds(body, _MIN_THRESHOLD_RE):
                hunk_min_new.setdefault(k, []).append(v)
            for k, v in _extract_thresholds(body, _MAX_THRESHOLD_RE):
                hunk_max_new.setdefault(k, []).append(v)
            if m := _ADDED_PY_TEST_RE.match(line):
                added_py.add(m.group(1))
            if m := _ADDED_GO_TEST_RE.match(line):
                added_go.add(m.group(1))
            if m := _ADDED_JS_TEST_RE.match(line):
                added_js.add(m.group(1))
            if re.match(r"^\+\s*@Test\b", line):
                added_junit += 1
        elif line.startswith("-"):
            pending_added_except = False
            body = line[1:]
            if _is_test_path(current_target_path):
                removed_assertions[current_target_path] = removed_assertions.get(current_target_path, 0) + _count_assertions(body)
            if re.search(r"\bassert\b", body) and "==" in body:
                hunk_eq_removed += 1
            if (tp_old := _parse_testpaths(body)) is not None:
                hunk_testpaths_old.append(tp_old)
            for k, v in _extract_thresholds(body, _MIN_THRESHOLD_RE):
                hunk_min_old.setdefault(k, []).append(v)
            for k, v in _extract_thresholds(body, _MAX_THRESHOLD_RE):
                hunk_max_old.setdefault(k, []).append(v)
            if m := _REMOVED_PY_TEST_RE.match(line):
                removed_py.add(m.group(1))
            if m := _REMOVED_GO_TEST_RE.match(line):
                removed_go.add(m.group(1))
            if m := _REMOVED_JS_TEST_RE.match(line):
                removed_js.add(m.group(1))
            if re.match(r"^-\s*@Test\b", line):
                removed_junit += 1
        else:
            pending_added_except = False

    if _flush_hunk():
        return True
    if (removed_py - added_py) or (removed_go - added_go) or (removed_js - added_js):
        return True
    if removed_junit > added_junit:
        return True
    for tpath, rem_count in removed_assertions.items():
        if added_assertions.get(tpath, 0) < rem_count:
            return True
    return False


def _assertion_drop_files(lines: list[str]) -> list[str]:
    """Return test file paths where assertion count strictly decreased between - and + lines."""
    current_old_path = ""
    current_target_path = ""
    removed: dict[str, int] = {}
    added: dict[str, int] = {}
    for line in lines:
        if line.startswith("--- "):
            current_old_path = _norm_diff_path(line[4:])
            current_target_path = current_old_path
        elif line.startswith("+++ "):
            new_path = _norm_diff_path(line[4:])
            current_target_path = current_old_path if new_path == "/dev/null" else new_path
        elif line.startswith("+") and _is_test_path(current_target_path):
            added[current_target_path] = added.get(current_target_path, 0) + _count_assertions(line[1:])
        elif line.startswith("-") and _is_test_path(current_target_path):
            removed[current_target_path] = removed.get(current_target_path, 0) + _count_assertions(line[1:])
    return [p for p, rem in removed.items() if added.get(p, 0) < rem]


def validate_patch(diff: str, allowed_prefixes=None, max_files=3, max_changed=60):
    reasons, files, changed = [], [], 0
    if not diff or "+++ " not in diff:
        return False, ["not a unified diff"], []
    lines = diff.splitlines()
    last_old_path = ""
    for line in lines:
        if line.startswith("--- "):
            last_old_path = _norm_diff_path(line[4:])
        elif line.startswith("+++ "):
            target = _norm_diff_path(line[4:])
            files.append(last_old_path if target == "/dev/null" and last_old_path else target)
        elif line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
            changed += 1
            if line.startswith("+"):
                for pat in BAD_ADDED:
                    if re.search(pat, line):
                        reasons.append(f"suspicious added line matches /{pat}/")
    if _check_suppressions(lines):
        reasons.append(SUPPRESSION_REASON)
    drop_files = _assertion_drop_files(lines)
    if drop_files:
        reasons.append(f"{_ASSERTION_COUNT_REASON}: {', '.join(drop_files)}")
    if len(files) > max_files:
        reasons.append(f"touches {len(files)} files (max {max_files})")
    if changed > max_changed:
        reasons.append(f"{changed} changed lines (max {max_changed})")
    for f in files:
        if any(d in f for d in DENY_PATHS):
            reasons.append(f"protected path: {f}")
        if allowed_prefixes and not f.startswith(tuple(allowed_prefixes)):
            reasons.append(f"outside allowed paths: {f}")
    return not reasons, reasons, files


def inspect_patch(diff: str, allowed_prefixes=None, max_files=3, max_changed=60) -> dict[str, Any]:
    """Validate patch and flag test-file edits so callers enforce human approval + label."""
    ok, reasons, files = validate_patch(
        diff,
        allowed_prefixes=allowed_prefixes,
        max_files=max_files,
        max_changed=max_changed,
    )
    modifies_tests = any(_is_test_path(f) for f in files)
    labels = ["modifies tests"] if modifies_tests else []
    return {
        "ok": ok,
        "reasons": reasons,
        "files": files,
        "requires_human_approval": modifies_tests,
        "labels": labels,
    }


def _parse_file_hunks(diff: str) -> list[tuple[str, list[tuple[int | None, list[str], list[str]]]]]:
    """Parse unified diff into [(target_path, [(old_start_or_none, old_lines, new_lines), ...])]."""
    sections: list[tuple[str, list[tuple[int | None, list[str], list[str]]]]] = []
    lines = diff.splitlines()
    i = 0
    last_old_path = ""

    while i < len(lines):
        line = lines[i]
        if line.startswith("--- "):
            last_old_path = _norm_diff_path(line[4:])
            i += 1
            continue
        if line.startswith("+++ "):
            new_path = _norm_diff_path(line[4:])
            target = last_old_path if new_path == "/dev/null" and last_old_path else new_path
            i += 1
            hunks: list[tuple[int | None, list[str], list[str]]] = []
            while i < len(lines) and not lines[i].startswith(("diff --git ", "--- ")):
                hline = lines[i]
                if not hline.startswith("@@"):
                    raise ValueError("missing hunk header")
                if hline.strip() == "@@":
                    old_start: int | None = None
                else:
                    m = _HUNK_RANGE_RE.match(hline)
                    if not m:
                        raise ValueError("malformed hunk header")
                    old_start = int(m.group(1))
                i += 1
                old_lines: list[str] = []
                new_lines: list[str] = []
                while i < len(lines) and not lines[i].startswith(("@@", "diff --git ", "--- ")):
                    bline = lines[i]
                    if bline == r"\ No newline at end of file":
                        i += 1
                        continue
                    if bline.startswith(" "):
                        old_lines.append(bline[1:])
                        new_lines.append(bline[1:])
                    elif bline.startswith("-"):
                        old_lines.append(bline[1:])
                    elif bline.startswith("+"):
                        new_lines.append(bline[1:])
                    else:
                        raise ValueError("invalid hunk line")
                    i += 1
                hunks.append((old_start, old_lines, new_lines))
            if not hunks:
                raise ValueError("file section has no hunks")
            sections.append((target, hunks))
            continue
        i += 1

    if not sections:
        raise ValueError("no file sections in diff")
    return sections


def verify_patch_applies(diff: str, real_files: dict[str, str]) -> tuple[bool, list[str]]:
    """Verify every hunk applies cleanly (exact context/removed lines) without repairing hunks."""
    if not diff or "+++ " not in diff:
        return False, ["diff does not apply to real file"]

    normalized_files = {_norm_diff_path(k): v for k, v in real_files.items()}
    try:
        sections = _parse_file_hunks(diff)
    except ValueError:
        return False, ["diff does not apply to real file"]

    for target, hunks in sections:
        if target not in normalized_files:
            return False, ["diff does not apply to real file"]
        file_lines = normalized_files[target].splitlines()
        delta = 0
        cursor = 0

        for old_start, old_lines, new_lines in hunks:
            if old_start is not None:
                if old_start == 0:
                    if old_lines or file_lines:
                        return False, ["diff does not apply to real file"]
                    idx = 0
                else:
                    idx = (old_start - 1) + delta
                    if idx < 0 or idx + len(old_lines) > len(file_lines):
                        return False, ["diff does not apply to real file"]
                    if file_lines[idx : idx + len(old_lines)] != old_lines:
                        return False, ["diff does not apply to real file"]
                file_lines[idx : idx + len(old_lines)] = new_lines
                delta += len(new_lines) - len(old_lines)
                cursor = idx + len(new_lines)
            else:
                if not old_lines:
                    if file_lines:
                        return False, ["diff does not apply to real file"]
                    file_lines[:] = new_lines
                    cursor = len(new_lines)
                    continue
                match_idx = None
                for pos in range(cursor, len(file_lines) - len(old_lines) + 1):
                    if file_lines[pos : pos + len(old_lines)] == old_lines:
                        match_idx = pos
                        break
                if match_idx is None:
                    return False, ["diff does not apply to real file"]
                file_lines[match_idx : match_idx + len(old_lines)] = new_lines
                cursor = match_idx + len(new_lines)

    return True, []
