"""Synthetic unit tests for eka_core.context path normalization, extraction, and compaction."""
from __future__ import annotations

from types import SimpleNamespace

from eka_core.context import (
    compact_log,
    extract_candidate_paths,
    extract_failing_test_id,
    extract_first_traceback_frame,
    normalize_workspace_path,
    sanitize_repo_relative_path,
)
from eka_core.graph import gather_context


def test_workspace_prefix_stripping_and_traversal_rejection():
    assert (
        normalize_workspace_path("/home/runner/work/myrepo/myrepo/src/app.py")
        == "src/app.py"
    )
    assert (
        normalize_workspace_path(r"D:\a\myrepo\myrepo\pkg\worker.py")
        == "pkg/worker.py"
    )
    assert normalize_workspace_path("/github/workspace/web/src/main.ts") == "web/src/main.ts"
    assert normalize_workspace_path("/__w/demo/demo/cmd/api/main.go") == "cmd/api/main.go"

    assert sanitize_repo_relative_path("/home/runner/work/r/r/tests/test_ok.py") == "tests/test_ok.py"
    assert sanitize_repo_relative_path(r"C:\a\r\r\lib\helper.py") == "lib/helper.py"

    # Traversal and non-workspace absolute paths must still be rejected
    assert sanitize_repo_relative_path("../secret.txt") is None
    assert sanitize_repo_relative_path("/home/runner/work/r/r/../../etc/passwd") is None
    assert sanitize_repo_relative_path("/etc/passwd") is None
    assert sanitize_repo_relative_path(r"C:\Windows\System32\config.sys") is None
    assert sanitize_repo_relative_path("src/../../outside.py") is None


def test_extract_candidate_paths_multilanguage_and_flags():
    pytest_log = (
        "=================================== FAILURES ===================================\n"
        "_________________________________ test_divide __________________________________\n"
        '  File "/home/runner/work/calc/calc/src/calc.py", line 14, in divide\n'
        "    return a / b\n"
        "E   ZeroDivisionError: division by zero\n"
        "FAILED tests/test_calc.py::test_divide - ZeroDivisionError\n"
    )
    accepted, rejected = extract_candidate_paths(
        "pytest -c config/pytest.ini -r requirements-dev.txt", pytest_log
    )
    assert "config/pytest.ini" in accepted
    assert "requirements-dev.txt" in accepted
    assert "src/calc.py" in accepted
    assert "tests/test_calc.py" in accepted
    assert rejected == []
    assert extract_failing_test_id(pytest_log) == "tests/test_calc.py::test_divide"
    assert (
        extract_first_traceback_frame(pytest_log)
        == 'File "/home/runner/work/calc/calc/src/calc.py", line 14, in divide'
    )

    go_log = (
        "--- FAIL: TestHandlerHealth (0.01s)\n"
        "    /__w/srv/srv/internal/api/handler.go:88:12: expected 200, got 500\n"
    )
    go_paths, _ = extract_candidate_paths("go test ./...", go_log)
    assert "internal/api/handler.go" in go_paths
    assert extract_failing_test_id(go_log) == "TestHandlerHealth"

    ts_log = (
        "src/components/Button.tsx(29,14): error TS2322: Type 'number' is not assignable.\n"
        "    at renderNode (/github/workspace/src/render.ts:44:9)\n"
    )
    ts_paths, _ = extract_candidate_paths("tsc --config tsconfig.build.json", ts_log)
    assert "tsconfig.build.json" in ts_paths
    assert "src/components/Button.tsx" in ts_paths
    assert "src/render.ts" in ts_paths

    rust_java_fmt_log = (
        "error[E0308]: mismatched types\n"
        " --> src/engine/eval.rs:102:5\n"
        "\tat com.acme.Worker.run(Worker.java:64)\n"
        "would reformat scripts/check_env.py\n"
        "ERROR reading ../escape.py and /etc/hosts.conf\n"
    )
    mixed_paths, mixed_rej = extract_candidate_paths("cargo test", rust_java_fmt_log)
    assert "src/engine/eval.rs" in mixed_paths
    assert "Worker.java" in mixed_paths
    assert "scripts/check_env.py" in mixed_paths
    assert any("escape.py" in r for r in mixed_rej)


def test_compact_log_preserves_pytest_failures_and_first_traceback_intact():
    noise_before = "\n".join(f"collecting item {i}" for i in range(40))
    middle_noise = "\n".join(f"passed helper test {i}" for i in range(30))
    failures_block = "\n".join(
        [
            "=================================== FAILURES ===================================",
            "_________________________________ test_widget __________________________________",
            "def test_widget():",
            "    payload = build_widget()",
            '  File "src/widget.py", line 11, in build_widget',
            "    value = compute_rate(payload)",
            '  File "src/rate.py", line 42, in compute_rate',
            "    return 100 / payload['count']",
            "E   ZeroDivisionError: division by zero",
            "FAILED tests/test_widget.py::test_widget - ZeroDivisionError: division by zero",
            "=========================== short test summary info ============================",
        ]
    )
    full_log = f"{noise_before}\n{middle_noise}\n{failures_block}\n"

    compacted = compact_log(full_log, max_chars=2500)
    assert "=================================== FAILURES ===================================" in compacted
    assert 'File "src/widget.py", line 11, in build_widget' in compacted
    assert 'File "src/rate.py", line 42, in compute_rate' in compacted
    assert "FAILED tests/test_widget.py::test_widget" in compacted
    assert len(compacted) <= 2500


def test_gather_context_populates_test_id_and_traceback_frame_and_skips_unsafe():
    repo = {
        "src/app.py": "def run():\n    return 1\n",
        "tests/test_app.py": "def test_run():\n    assert False\n",
    }
    log = (
        "Traceback (most recent call last):\n"
        '  File "/home/runner/work/app/app/src/app.py", line 2, in run\n'
        "    return 1 / 0\n"
        "FAILED tests/test_app.py::test_run - ZeroDivisionError\n"
        "Bad reference ../secrets.env\n"
    )
    deps = SimpleNamespace(
        sanitize=lambda s: s,
        tools={"read_file": lambda path: repo[path]},
    )
    out = gather_context(
        {"step": "pytest", "log": log, "notes": []},
        {"configurable": {"deps": deps}},
    )
    read_paths = [n["args"]["path"] for n in out["notes"] if n.get("tool") == "read_file"]
    assert read_paths == ["src/app.py", "tests/test_app.py"]
    trace0 = out["trace"][0]
    assert trace0["failing_test_id"] == "tests/test_app.py::test_run"
    assert (
        trace0["first_traceback_frame"]
        == 'File "/home/runner/work/app/app/src/app.py", line 2, in run'
    )
    assert "../secrets.env" in trace0["rejected"]


def test_go_mod_and_workflow_fallback_manifest_prefetch():
    from eka_core.context import extract_fallback_manifests

    go_log = (
        "go: downloading example.com/mod v0.1.0\n"
        "go: example.com/pkg@v0.0.0-20990101000000-abcdef123456: invalid pseudo-version\n"
        "exit status 1\n"
    )
    assert "go.mod" in extract_fallback_manifests("go test ./...", go_log)

    repo = {
        "go.mod": "module demo\nrequire example.com/pkg v0.0.0\n",
        ".github/workflows/ci.yml": "jobs:\n  test:\n    runs-on: ubuntu-latest\n",
    }
    deps = SimpleNamespace(
        sanitize=lambda s: s,
        tools={"read_file": lambda path: repo[path]},
    )
    out = gather_context(
        {"step": "go test ./...", "log": go_log, "notes": [], "workflow_path": ".github/workflows/ci.yml"},
        {"configurable": {"deps": deps}},
    )
    read_paths = [n["args"]["path"] for n in out["notes"] if n.get("tool") == "read_file"]
    assert "go.mod" in read_paths
    assert ".github/workflows/ci.yml" in read_paths


def test_git_tree_fetch_once_unique_suffix_and_windows_non_file_filtering():
    import httpx
    from eka_core.context import resolve_candidates_against_tree
    from eka_core.tools import GitHubReadTools

    tree_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tree_calls
        if request.url.path == "/repos/acme/app/git/trees/sha123":
            tree_calls += 1
            assert request.url.params.get("recursive") == "1"
            return httpx.Response(
                200,
                json={
                    "tree": [
                        {"path": "src", "type": "tree"},
                        {"path": "src/pkg/unique_mod.py", "type": "blob"},
                        {"path": "a/shared.py", "type": "blob"},
                        {"path": "b/shared.py", "type": "blob"},
                        {"path": "pyproject.toml", "type": "blob"},
                    ]
                },
            )
        return httpx.Response(404)

    tools = GitHubReadTools(
        token="tok",
        http_client=httpx.Client(transport=httpx.MockTransport(handler), base_url="https://api.github.com"),
    )
    tree1 = tools.get_repo_tree("acme/app", "sha123", max_entries=3)
    tree2 = tools.get_repo_tree("acme/app", "sha123", max_entries=3)
    assert tree_calls == 1  # cached per (repo, ref) -> fetched once!
    assert tree1 == tree2 == ["src/pkg/unique_mod.py", "a/shared.py", "b/shared.py"]

    full_tree = [
        "src/pkg/unique_mod.py",
        "a/shared.py",
        "b/shared.py",
        "pyproject.toml",
    ]
    raw_cands = [
        "pyproject.toml",                          # exact match
        "unique_mod.py",                           # unique suffix -> src/pkg/unique_mod.py
        "shared.py",                               # ambiguous suffix -> dropped
        "Program Files\\Git\\bin\\bash.exe",       # Windows program path -> dropped
        "hostedtoolcache/Python/3.11/x64/pip.py",  # runner toolcache -> dropped
        "1.1.408",                                 # semver / non-file string -> dropped
        "nonexistent/file.py",                     # missing from tree -> dropped
    ]
    resolved, unresolved = resolve_candidates_against_tree(raw_cands, full_tree)
    assert resolved == ["pyproject.toml", "src/pkg/unique_mod.py"]
    assert "shared.py" in unresolved
    assert "nonexistent/file.py" in unresolved
    assert len(unresolved) == 5
