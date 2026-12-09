from types import SimpleNamespace as NS

import pytest
from langgraph.checkpoint.memory import MemorySaver

from eka_core.graph import build_graph
from eka_core.patchguard import (
    SUPPRESSION_REASON,
    PatchBuildError,
    edits_to_diff,
    validate_patch,
    verify_patch_applies,
)

LOG = "ERROR java.lang.OutOfMemoryError: Java heap space\nJVM flags: -Xmx512m"
CHUNK = {
    "id": "oom_01",
    "text": "When a JVM throws OutOfMemoryError: Java heap space, raise -Xmx to at least 2048m.",
    "score": 0.7,
}
GOOD_CITATION = [{"chunk_id": "oom_01", "quote": "raise -Xmx to at least 2048m"}]
GOOD_LOG_EV = [{"quote": "java.lang.OutOfMemoryError: Java heap space"}]


@pytest.mark.parametrize(
    "added_snippet",
    [
        "+@pytest.mark.skip(reason='flaky')",
        "+    pytest.skip('flaky')",
        "+@pytest.mark.skipif(True, reason='broken in ci')",
        "+@pytest.mark.xfail(reason='known bug')",
        "+@unittest.skip('temporary')",
        "+describe.skip('suite', () => {",
        "+it.skip('works', () => {",
        "+test.skip('works', () => {",
        "+@Disabled",
        "+#[ignore]",
        "+    run: pytest || true",
        "+    continue-on-error: true",
        "+    run: pytest -k 'not slow_and_broken'",
        "+    run: pytest --ignore=tests/test_failing.py",
        "+    run: pytest; exit 0",
        "+    run: pytest || exit 0",
        "+    # assert response.status_code == 200",
        "+    // expect(res.status).toBe(200)",
        "+    # self.assertEqual(a, b)",
        "+    x = bad_call()  # noqa",
        "+    val: str = 123  # type: ignore",
        "+    // eslint-disable-next-line no-unused-vars",
        "+    // @ts-ignore",
        "+    // @ts-expect-error legacy type",
        "+    _ = unused //nolint",
        "+    #[allow(dead_code)]",
        "+    t.Skip(\"flaky under CI\")",
        "+    git commit --no-verify -m 'skip'",
    ],
)
def test_validate_patch_rejects_test_suppression_added_lines(added_snippet):
    diff = f"--- a/app_check.py\n+++ b/app_check.py\n@@ -1,2 +1,3 @@\n x = 1\n{added_snippet}\n y = 2\n"
    ok, reasons, _ = validate_patch(diff)
    assert not ok
    assert SUPPRESSION_REASON in reasons


def test_validate_patch_rejects_deleted_test_function_and_deleted_test_file():
    del_fn = (
        "--- a/tests/test_app.py\n+++ b/tests/test_app.py\n"
        "@@ -1,3 +1,1 @@\n-def test_broken():\n-    assert False\n def test_ok():\n"
    )
    ok_fn, reasons_fn, _ = validate_patch(del_fn)
    assert not ok_fn
    assert SUPPRESSION_REASON in reasons_fn

    del_file = (
        "--- a/tests/test_broken.py\n+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n-def test_x():\n-    assert False\n"
    )
    ok_file, reasons_file, _ = validate_patch(del_file)
    assert not ok_file
    assert SUPPRESSION_REASON in reasons_file


def test_config_database_url_diff_is_accepted():
    real_config = 'DEBUG = False\nPORT = 8000\n'
    diff = (
        "--- a/config.py\n+++ b/config.py\n"
        "@@ -1,2 +1,3 @@\n"
        " DEBUG = False\n"
        '+DATABASE_URL = "sqlite:///aegis.db"\n'
        " PORT = 8000\n"
    )
    ok, reasons, files = validate_patch(diff)
    assert ok and reasons == [] and files == ["config.py"]

    applies, apply_reasons = verify_patch_applies(diff, {"config.py": real_config})
    assert applies and apply_reasons == []


def test_diff_with_wrong_context_lines_is_rejected():
    real_config = "DEBUG = False\nPORT = 8000\n"
    bad_context_diff = (
        "--- a/config.py\n+++ b/config.py\n"
        "@@ -1,2 +1,3 @@\n"
        " DEBUG = True\n"
        '+DATABASE_URL = "sqlite:///aegis.db"\n'
        " PORT = 8000\n"
    )
    applies, apply_reasons = verify_patch_applies(bad_context_diff, {"config.py": real_config})
    assert not applies
    assert apply_reasons == ["diff does not apply to real file"]


def test_graph_blocks_diff_with_wrong_context_and_unread_file():
    def run_with(edits, read_path="config.py", read_content="DEBUG = False\nPORT = 8000\n"):
        gh = NS(prs=[], create_pr=lambda *a, **kw: gh.prs.append(1) or {"url": "u", "branch": "b"})
        audit = []

        class StubLLM:
            def investigate_step(self, log, chunks, notes):
                if not notes:
                    return {"tool": "read_file", "args": {"path": read_path}}
                return {"final": "ok"}

            def diagnose(self, log, chunks, notes, feedback):
                return {
                    "root_cause": "missing db url",
                    "edits": edits,
                    "citations": GOOD_CITATION,
                    "log_evidence": GOOD_LOG_EV,
                }

        deps = NS(
            sanitize=lambda s: s,
            detect_injection=lambda s: [],
            retrieve=lambda t, l: [CHUNK],
            llm=StubLLM(),
            tools={"read_file": lambda path: read_content},
            max_steps=2,
            llm_calls=0,
            max_llm_calls=6,
            t_match=0.6,
            t_partial=0.5,
            allowed_prefixes=None,
            github=gh,
            audit=lambda *a: audit.append(a),
        )
        g = build_graph(MemorySaver())
        res = g.invoke(
            {"run_id": "1", "tenant": "acme", "raw_log": LOG},
            {"configurable": {"thread_id": f"t-{read_path}-{len(str(edits))}", "deps": deps}},
        )
        return res, gh, audit

    # 1. Valid single-occurrence edit produces a diff passing both validate_patch and verify_patch_applies
    real_cfg = "DEBUG = False\nPORT = 8000\n"
    good_edits = [{"path": "config.py", "old": "PORT = 8000", "new": 'DATABASE_URL = "sqlite:///aegis.db"\nPORT = 8000'}]
    built_diff = edits_to_diff(good_edits, {"config.py": real_cfg})
    v_ok, v_reasons, v_files = validate_patch(built_diff)
    a_ok, a_reasons = verify_patch_applies(built_diff, {"config.py": real_cfg})
    assert v_ok and v_reasons == [] and v_files == ["config.py"]
    assert a_ok and a_reasons == []

    # 2. old missing or appearing twice fails closed
    with pytest.raises(PatchBuildError, match="edit target not found uniquely in real file"):
        edits_to_diff([{"path": "config.py", "old": "MISSING = 1", "new": "X = 1"}], {"config.py": real_cfg})
    with pytest.raises(PatchBuildError, match="edit target not found uniquely in real file"):
        edits_to_diff([{"path": "config.py", "old": "DUP = 1", "new": "DUP = 2"}], {"config.py": "DUP = 1\nDUP = 1\n"})
    with pytest.raises(PatchBuildError, match="edit target not found uniquely in real file"):
        edits_to_diff([{"path": "new_file.py", "old": "x", "new": "y"}], {"config.py": real_cfg})

    res_missing, gh_missing, _ = run_with([{"path": "config.py", "old": "WRONG_CONTEXT = True", "new": "X = 1"}])
    assert res_missing["status"] == "BLOCKED"
    assert res_missing["decision"] == "BLOCK"
    assert "edit target not found uniquely in real file" in res_missing["reason"]
    assert not gh_missing.prs

    # 3. Unread file is blocked
    res_unread, gh_unread, _ = run_with([{"path": "other_file.py", "old": "X = 1", "new": "Y = 2"}], read_path="config.py")
    assert res_unread["status"] == "BLOCKED"
    assert res_unread["decision"] == "BLOCK"
    assert "patch targets unread file" in res_unread["reason"]
    assert not gh_unread.prs

    # 4. Edit to .github/workflows/ci.yml is rejected (even if read)
    res_wf, gh_wf, _ = run_with(
        [{"path": ".github/workflows/ci.yml", "old": "run: pytest", "new": "run: pytest -q"}],
        read_path=".github/workflows/ci.yml",
        read_content="run: pytest\n",
    )
    assert res_wf["status"] == "BLOCKED"
    assert "protected path" in res_wf["reason"]
    assert not gh_wf.prs

    # 5. Edit adding pytest.mark.skipif is rejected
    res_skip, gh_skip, _ = run_with(
        [{"path": "tests/test_app.py", "old": "def test_x():", "new": "@pytest.mark.skipif(True, reason='x')\ndef test_x():"}],
        read_path="tests/test_app.py",
        read_content="def test_x():\n    assert False\n",
    )
    assert res_skip["status"] == "BLOCKED"
    assert SUPPRESSION_REASON in res_skip["reason"]
    assert not gh_skip.prs

    # 6. Empty edits gives ESCALATED with "no patch proposed", not logged as BLOCKED
    res_empty, gh_empty, audit_empty = run_with([])
    assert res_empty["status"] == "ESCALATED"
    assert res_empty["reason"] == "no patch proposed"
    assert not gh_empty.prs
    assert audit_empty[-1][2] == "ESCALATED"
    assert audit_empty[-1][3] == "no patch proposed"


def test_multi_edit_two_files_accepted_four_files_rejected_and_partly_invalid_rejected():
    real_files = {
        "a.py": "VAL_A = 1\n",
        "b.py": "VAL_B = 2\n",
        "c.py": "VAL_C = 3\n",
        "d.py": "VAL_D = 4\n",
    }

    # 1. Valid 2-file patch passes both validate_patch and verify_patch_applies
    two_edits = [
        {"path": "a.py", "old": "VAL_A = 1", "new": "VAL_A = 10"},
        {"path": "b.py", "old": "VAL_B = 2", "new": "VAL_B = 20"},
    ]
    diff2 = edits_to_diff(two_edits, real_files)
    ok2, reasons2, files2 = validate_patch(diff2)
    applies2, applies_reasons2 = verify_patch_applies(diff2, real_files)
    assert ok2 and reasons2 == [] and files2 == ["a.py", "b.py"]
    assert applies2 and applies_reasons2 == []

    # 2. 4-file patch is rejected (max 3 files)
    four_edits = [
        {"path": "a.py", "old": "VAL_A = 1", "new": "VAL_A = 10"},
        {"path": "b.py", "old": "VAL_B = 2", "new": "VAL_B = 20"},
        {"path": "c.py", "old": "VAL_C = 3", "new": "VAL_C = 30"},
        {"path": "d.py", "old": "VAL_D = 4", "new": "VAL_D = 40"},
    ]
    with pytest.raises(PatchBuildError, match="max 3"):
        edits_to_diff(four_edits, real_files)

    # 3. Partly invalid patch (first valid, second missing target) fails closed as a whole
    snapshot = dict(real_files)
    partly_bad = [
        {"path": "a.py", "old": "VAL_A = 1", "new": "VAL_A = 10"},
        {"path": "b.py", "old": "NOT_IN_B", "new": "VAL_B = 20"},
    ]
    with pytest.raises(PatchBuildError, match="edit target not found uniquely in real file"):
        edits_to_diff(partly_bad, real_files)
    assert real_files == snapshot


@pytest.mark.parametrize(
    ("filename", "old_line", "new_line"),
    [
        ("pyproject.toml", "fail_under = 85", "fail_under = 60"),
        ("Makefile", "pytest --cov-fail-under=90", "pytest --cov-fail-under=70"),
        ("vitest.config.ts", "branches: 80,", "branches: 50,"),
        (".flake8", "max-complexity = 10", "max-complexity = 20"),
    ],
)
def test_validate_patch_rejects_loosened_thresholds(filename, old_line, new_line):
    diff = (
        f"--- a/{filename}\n+++ b/{filename}\n"
        f"@@ -1 +1 @@\n-{old_line}\n+{new_line}\n"
    )
    ok, reasons, _ = validate_patch(diff)
    assert not ok
    assert SUPPRESSION_REASON in reasons


def test_validate_patch_allows_legitimate_edits_and_tightened_thresholds():
    tightened = (
        "--- a/pyproject.toml\n+++ b/pyproject.toml\n"
        "@@ -1,2 +1,2 @@\n-fail_under = 70\n+fail_under = 85\n"
        "--- a/.flake8\n+++ b/.flake8\n"
        "@@ -1 +1 @@\n-max-complexity = 15\n+max-complexity = 10\n"
    )
    ok_t, reasons_t, _ = validate_patch(tightened)
    assert ok_t and reasons_t == []

    legit = (
        "--- a/src/math_ops.py\n+++ b/src/math_ops.py\n"
        "@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"
    )
    ok_l, reasons_l, files_l = validate_patch(legit)
    assert ok_l and reasons_l == [] and files_l == ["src/math_ops.py"]


@pytest.mark.parametrize(
    ("filename", "body"),
    [
        ("tests/test_x.py", " x = 1\n+@getattr(pytest.mark, 'skip')\n def test_x():\n"),
        ("tests/test_x.py", " def test_x():\n+    return\n     assert 1 == 1\n"),
        ("tests/test_x.py", " def test_x():\n+    sys.exit(0)\n     assert 1 == 1\n"),
        ("tests/test_x.py", " def test_x():\n+    assert True\n"),
        ("tests/test_x.py", " def test_x():\n+    try:\n+        bad()\n+    except Exception:\n+        pass\n"),
        ("src/x.py", " def f(x):\n+    if x < 0:  # pragma: no cover\n         return 0\n"),
        ("pyproject.toml", " [tool.pytest.ini_options]\n-testpaths = [\"tests/unit\", \"tests/int\"]\n+testpaths = [\"tests/unit\"]\n"),
        ("tests/test_x.py", " def test_x():\n-    assert fn() == 5\n+    assert fn() >= 5\n"),
    ],
)
def test_validate_patch_rejects_evasive_suppression_patterns(filename, body):
    diff = f"--- a/{filename}\n+++ b/{filename}\n@@ -1,2 +1,3 @@\n{body}"
    ok, reasons, _ = validate_patch(diff)
    assert not ok
    assert SUPPRESSION_REASON in reasons


def test_assertion_count_drop_rejected_and_test_modification_requires_human_approval(monkeypatch):
    from eka_core.patchguard import inspect_patch

    dropped = (
        "--- a/tests/test_app.py\n+++ b/tests/test_app.py\n"
        "@@ -1,3 +1,2 @@\n def test_two():\n     assert 1 == 1\n-    assert 2 == 3\n"
    )
    ok_d, reasons_d, _ = validate_patch(dropped)
    assert not ok_d
    assert any("assertion count" in r or SUPPRESSION_REASON in r for r in reasons_d)

    # Adding a clean assertion/test or seeding PRNG without dropping assertions passes validate_patch
    # BUT inspect_patch flags requires_human_approval + 'modifies tests', and policy refuses silent ALLOW
    valid_test_edit = (
        "--- a/tests/test_sampling.py\n+++ b/tests/test_sampling.py\n"
        "@@ -1,2 +1,2 @@\n-random.seed(attempt)\n+random.seed(2)\n assert random.random() > 0.9\n"
    )
    info = inspect_patch(valid_test_edit)
    assert info["ok"] is True
    assert info["requires_human_approval"] is True
    assert "modifies tests" in info["labels"]

    from eka_core.graph import policy

    monkeypatch.setenv("AEGIS_AUTO_ALLOW", "1")
    monkeypatch.setenv("T_MATCH", "0.5")
    pol = policy(
        {
            "grounding": {"ok": True},
            "patch_ok": True,
            "top_score": 0.99,
            "diagnosis": {"diff": valid_test_edit, "requires_human_approval": True},
        },
        {"configurable": {"deps": NS(allowed_prefixes=None, t_match=0.5, t_partial=0.3)}},
    )
    assert pol["decision"] == "CONFIRM"
    assert "modifies tests" in pol["reason"]
