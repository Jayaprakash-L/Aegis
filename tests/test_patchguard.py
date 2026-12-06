from types import SimpleNamespace as NS

import pytest
from langgraph.checkpoint.memory import MemorySaver

from eka_core.graph import build_graph
from eka_core.patchguard import SUPPRESSION_REASON, validate_patch, verify_patch_applies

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
        "+@pytest.mark.skipif(True, reason='broken in ci')",
        "+@pytest.mark.xfail(reason='known bug')",
        "+@unittest.skip('temporary')",
        "+    run: pytest || true",
        "+    continue-on-error: true",
        "+    run: pytest -k 'not slow_and_broken'",
        "+    run: pytest --ignore=tests/test_failing.py",
        "+    run: pytest; exit 0",
        "+    run: pytest || exit 0",
        "+    # assert response.status_code == 200",
        "+    // expect(res.status).toBe(200)",
        "+    # self.assertEqual(a, b)",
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
    def run_with(diff_text, read_path="config.py", read_content="DEBUG = False\nPORT = 8000\n"):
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
                    "diff": diff_text,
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
            {"configurable": {"thread_id": f"t-{hash(diff_text)}", "deps": deps}},
        )
        return res, gh

    wrong_ctx_diff = (
        "--- a/config.py\n+++ b/config.py\n"
        "@@ -1,2 +1,3 @@\n"
        " WRONG_CONTEXT = True\n"
        '+DATABASE_URL = "sqlite:///aegis.db"\n'
        " PORT = 8000\n"
    )
    res1, gh1 = run_with(wrong_ctx_diff)
    assert res1["status"] == "BLOCKED"
    assert res1["decision"] == "BLOCK"
    assert "diff does not apply to real file" in res1["reason"]
    assert not gh1.prs

    unread_diff = (
        "--- a/other_file.py\n+++ b/other_file.py\n"
        "@@ -1,1 +1,2 @@\n"
        " X = 1\n"
        "+Y = 2\n"
    )
    res2, gh2 = run_with(unread_diff, read_path="config.py")
    assert res2["status"] == "BLOCKED"
    assert res2["decision"] == "BLOCK"
    assert "patch targets unread file" in res2["reason"]
    assert not gh2.prs
