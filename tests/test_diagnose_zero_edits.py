from __future__ import annotations

import json
from pathlib import Path

import httpx

from evals.diagnose_zero_edits import main as diagnose_main, run_diagnose
from evals.schema import EvalCase, MinedGroundTruth, save_case


def test_diagnose_zero_edits_all_categories_fork_404_traceback_and_zero_llm_calls(monkeypatch, tmp_path, capsys):
    # Ensure NO LLM calls are ever attempted
    from eka_core.llm import GroqLLM

    def forbid_llm(*_a, **_k):
        raise AssertionError("LLM must never be called by diagnose_zero_edits.py")

    monkeypatch.setattr(GroqLLM, "_complete", forbid_llm)
    monkeypatch.setattr(GroqLLM, "diagnose", forbid_llm)
    monkeypatch.setattr(GroqLLM, "investigate_step", forbid_llm)

    cases_dir = tmp_path / "cases"
    results_path = tmp_path / "results.json"

    # Case 1: Fork-PR 404 on ground-truth file, NOT mentioned in log -> context failure + unmentioned
    c1 = EvalCase(
        id="c1-fork-404",
        source="github_actions",
        kind="mined",
        repo="acme/forked",
        failing_sha="fork_sha_404",
        run_id="101",
        step="Format check with black",
        category="dependency",
        ground_truth=MinedGroundTruth(
            files=[".github/workflows/lint.yml"],
            changed_line_ranges={".github/workflows/lint.yml": [[10, 12]]},
            summary="disable lint",
        ),
    )
    log1 = (
        "Running black --check\n"
        "Traceback (most recent call last):\n"
        '  File "src/missing.py", line 9, in run\n'
        "would reformat src/app.py\n"
        "ERROR: black failed"
    )
    save_case(c1, log1, {}, cases_dir=cases_dir)

    # Case 2: Ground-truth file read by agent AND mentioned in log, yet model returned edits=[] (model conservative)
    c2 = EvalCase(
        id="c2-conservative",
        source="github_actions",
        kind="mined",
        repo="acme/service",
        failing_sha="sha_200",
        run_id="102",
        step="pytest",
        category="test_failure",
        ground_truth=MinedGroundTruth(
            files=["src/math_mod.py"],
            changed_line_ranges={"src/math_mod.py": [[1, 3]]},
            summary="fix off by one",
        ),
    )
    log2 = (
        "FAILED tests/test_math.py::test_sum\n"
        "Traceback (most recent call last):\n"
        '  File "src/math_mod.py", line 2, in add\n'
        "AssertionError: assert 3 == 2\n"
    )
    save_case(c2, log2, {"src/math_mod.py": "def add(a, b):\n    return a + b + 1\n"}, cases_dir=cases_dir)

    # Case 3: Fix file readable & mentioned in log, NOT read by agent, non-empty edits
    c3 = EvalCase(
        id="c3-nonempty",
        source="github_actions",
        kind="mined",
        repo="acme/service",
        failing_sha="sha_300",
        run_id="103",
        step="pytest",
        category="build_error",
        ground_truth=MinedGroundTruth(
            files=["pom.xml"],
            changed_line_ranges={"pom.xml": [[1, 1]]},
            summary="bump xmx",
        ),
    )
    log3 = "ERROR: OutOfMemoryError while reading pom.xml"
    save_case(c3, log3, {"pom.xml": "<jvm>-Xmx512m</jvm>\n"}, cases_dir=cases_dir)

    results_payload = {
        "valid": True,
        "runbook_hash": "abc",
        "passes": {
            "with_retrieval": {
                "cases": {
                    "c1-fork-404": {
                        "case_id": "c1-fork-404",
                        "kind": "mined",
                        "compacted_log": "Running black --check\nwould reformat src/app.py\nERROR: black failed",
                        "notes": [{"tool": "read_file", "args": {"path": "src/missing.py"}, "out": ""}],
                        "read_files": {},
                        "raw_diagnosis": {"root_cause": "Formatting failed", "edits": []},
                        "reason": "no write target",
                    },
                    "c2-conservative": {
                        "case_id": "c2-conservative",
                        "kind": "mined",
                        "compacted_log": log2,
                        "notes": [{"tool": "read_file", "args": {"path": "src/math_mod.py"}, "out": "def add..."}],
                        "read_files": {"src/math_mod.py": "def add(a, b):\n    return a + b + 1\n"},
                        "raw_diagnosis": {"root_cause": "Wrong add implementation", "edits": []},
                        "reason": "",
                    },
                    "c3-nonempty": {
                        "case_id": "c3-nonempty",
                        "kind": "mined",
                        "compacted_log": log3,
                        "notes": [],
                        "read_files": {},
                        "raw_diagnosis": {
                            "root_cause": "Small heap",
                            "edits": [{"path": "pom.xml", "old": "512m", "new": "2048m"}],
                        },
                        "reason": "",
                    },
                }
            }
        },
    }
    results_path.write_text(json.dumps(results_payload), encoding="utf-8")

    def gh_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/repos/acme/forked/contents/.github/workflows/lint.yml":
            return httpx.Response(404, json={"message": "Not Found"})
        if request.url.path == "/repos/acme/forked/contents/src/app.py":
            return httpx.Response(404, json={"message": "Not Found"})
        if request.url.path == "/repos/acme/service/contents/src/math_mod.py":
            return httpx.Response(200, json={"content": ""})
        if request.url.path == "/repos/acme/service/contents/pom.xml":
            return httpx.Response(200, json={"content": ""})
        return httpx.Response(404, json={})

    client = httpx.Client(transport=httpx.MockTransport(gh_handler), base_url="https://api.github.com")
    rows, summary = run_diagnose(results_path=results_path, cases_dir=cases_dir, http_client=client, offline=False)

    assert len(rows) == 3
    r1, r2, r3 = rows

    # Case 1 assertions: fork 404 detected, first traceback frame stripped by compaction, unmentioned fix file
    assert r1["case_id"] == "c1-fork-404"
    assert r1["edits_empty"] is True
    assert r1["stated_reason"] == "no write target"
    assert r1["root_cause"] == "Formatting failed"
    assert r1["contains_first_traceback_frame"] is False
    assert r1["fix_file_mentioned_in_log"] is False
    assert r1["ground_truth_files"] == [
        {
            "path": ".github/workflows/lint.yml",
            "readable_at_failing_sha": False,
            "http_status": 404,
            "agent_read": False,
        }
    ]
    assert any(err["http_status"] == 404 and err["path"] == ".github/workflows/lint.yml" for err in r1["read_errors"])

    # Case 2 assertions: failing test id & first traceback frame preserved, GT file readable (200) and read, empty edits
    assert r2["case_id"] == "c2-conservative"
    assert r2["failing_test_id"] == "tests/test_math.py::test_sum"
    assert r2["contains_failing_test_id"] is True
    assert r2["contains_first_traceback_frame"] is True
    assert r2["prefetched_files"] == ["src/math_mod.py"]
    assert r2["ground_truth_files"][0]["readable_at_failing_sha"] is True
    assert r2["ground_truth_files"][0]["http_status"] == 200
    assert r2["ground_truth_files"][0]["agent_read"] is True
    assert r2["edits_empty"] is True

    # Case 3 assertions: edits_empty is False, pom.xml not read -> context failure count includes c1 & c3
    assert r3["edits_empty"] is False
    assert r3["fix_file_mentioned_in_log"] is True

    assert summary == {
        "total_cases": 3,
        "empty_edits_cases": 2,
        "no_gt_fix_file_read_context_failure": 2,
        "gt_fix_file_read_but_empty_edits_model_conservative": 1,
        "fix_file_not_mentioned_in_log": 1,
    }

    # CLI test in --offline mode prints one JSON line per case plus SUMMARY line
    assert diagnose_main(["--results", str(results_path), "--cases-dir", str(cases_dir), "--offline"]) == 0
    out_lines = [ln for ln in capsys.readouterr().out.strip().splitlines() if ln.strip()]
    assert len(out_lines) == 4  # 3 JSON case lines + 1 SUMMARY line
    parsed_first = json.loads(out_lines[0])
    assert parsed_first["case_id"] == "c1-fork-404"
    assert out_lines[-1].startswith("SUMMARY: ")
