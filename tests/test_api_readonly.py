from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from eka_core.store import create_run_record

TOKEN = "test-readonly-token-123"


def _auth(token: str = TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _make_app(monkeypatch, tmp_path: Path, **kwargs):
    monkeypatch.setenv("AEGIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("LLM_MODE", "replay")
    db_path = str(tmp_path / "aegis.db")
    cp_path = str(tmp_path / "aegis_checkpoints.db")
    return create_app(
        db_path=db_path,
        checkpoint_db_path=cp_path,
        runbooks_dir=tmp_path / "runbooks",
        **kwargs,
    )


def test_cors_origins_from_env(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("CORS_ORIGINS", "http://localhost:5173, https://aegis.local")
    monkeypatch.delenv("AEGIS_CORS_ORIGINS", raising=False)
    app = _make_app(monkeypatch, tmp_path)
    with TestClient(app) as client:
        resp = client.options(
            "/health",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert resp.status_code == 200
        assert resp.headers.get("access-control-allow-origin") == "http://localhost:5173"


def test_health_includes_llm_mode_and_write_enabled(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("AEGIS_ALLOW_WRITE", raising=False)
    monkeypatch.delenv("AEGIS_WRITE_REPOS", raising=False)
    app = _make_app(monkeypatch, tmp_path)
    with TestClient(app) as client:
        data = client.get("/health").json()
        assert data["status"] == "ok"
        assert data["llm_mode"] == "replay"
        assert data["write_enabled"] is False

    monkeypatch.setenv("AEGIS_ALLOW_WRITE", "1")
    monkeypatch.setenv("AEGIS_WRITE_REPOS", "owner/repo")
    app2 = _make_app(monkeypatch, tmp_path)
    with TestClient(app2) as client2:
        data2 = client2.get("/health").json()
        assert data2["write_enabled"] is True


def test_list_runs_returns_expected_fields(monkeypatch, tmp_path: Path):
    app = _make_app(monkeypatch, tmp_path)
    with TestClient(app) as client:
        assert client.get("/runs").status_code == 401
        conn = app.state.conn
        create_run_record(
            conn,
            thread_id="thr-1",
            source="github_actions",
            repo="owner/repo-a",
            failure_id="101",
            status="AWAITING_APPROVAL",
            pr_branch="aegis/fix-11111111-0",
            diagnosis={"root_cause": "bad pin", "confidence": 0.91},
        )
        create_run_record(
            conn,
            thread_id="thr-2",
            source="github_actions",
            repo="owner/repo-b",
            failure_id="102",
            status="VERIFIED",
            pr_branch="aegis/fix-22222222-0",
            diagnosis={"root_cause": "ok"},
        )

        resp = client.get("/runs", headers=_auth())
        assert resp.status_code == 200
        body = resp.json()
        runs = body["runs"]
        assert len(runs) == 2
        by_id = {r["id"]: r for r in runs}

        r1 = by_id["thr-1"]
        assert r1["status"] == "AWAITING_APPROVAL"
        assert r1["repo"] == "owner/repo-a"
        assert r1["branch"] == "aegis/fix-11111111-0"
        assert r1["created"]
        assert r1["confidence"] == pytest.approx(0.91)
        assert r1["awaiting_approval"] is True

        r2 = by_id["thr-2"]
        assert r2["awaiting_approval"] is False
        assert r2["confidence"] is None


def test_run_detail_exposes_log_and_per_quote_grounding(monkeypatch, tmp_path: Path):
    app = _make_app(monkeypatch, tmp_path)
    with TestClient(app) as client:
        create_run_record(
            app.state.conn,
            thread_id="thr-ground",
            source="github_actions",
            repo="owner/repo",
            failure_id="777",
            status="BLOCKED",
        )
        log = "Run pip install\nERROR: dependency requestss==2.31.0 not found\nExit code 1"
        chunks = [
            {
                "id": "runbook:py.md#1",
                "text": "Always pin requestss to 2.31.0 before installing dependencies.",
                "score": 0.9,
            }
        ]
        diagnosis = {
            "root_cause": "misspelled package requestss",
            "edits": [],
            "citations": [
                {"chunk_id": "runbook:py.md#1", "quote": "pin requestss to 2.31.0 before installing"}
            ],
            "log_evidence": [
                {"quote": "ERROR: dependency requestss==2.31.0 not found"},
                {"quote": "ModuleNotFoundError: requests"},
            ],
        }
        cfg = {"configurable": {"thread_id": "thr-ground"}}
        app.state.graph.update_state(cfg, {"status": "BLOCKED", "log": log, "chunks": chunks, "diagnosis": diagnosis})

        assert client.get("/runs/thr-ground").status_code == 401
        resp = client.get("/runs/thr-ground", headers=_auth())
        assert resp.status_code == 200
        body = resp.json()
        assert body["log_text"].startswith("Run pip install")
        assert body["log_truncated"] is False
        quotes = body["grounding"]["quotes"]
        verified = [q for q in quotes if q["verified"]]
        rejected = [q for q in quotes if not q["verified"]]
        assert len(verified) == 2
        assert all(q["reason"] == "" for q in verified)
        assert len(rejected) == 1
        assert rejected[0]["quote"] == "ModuleNotFoundError: requests"
        assert "not found in the real log" in rejected[0]["reason"]
        assert body["grounding"]["ok"] is False


def test_finished_run_events_replay_without_llm(monkeypatch, tmp_path: Path):
    app = _make_app(monkeypatch, tmp_path)
    with TestClient(app) as client:
        create_run_record(
            app.state.conn,
            thread_id="thr-done",
            source="github_actions",
            repo="owner/repo",
            failure_id="999",
            status="VERIFIED",
        )
        cfg = {"configurable": {"thread_id": "thr-done"}}
        app.state.graph.update_state(
            cfg,
            {
                "status": "VERIFIED",
                "trace": [
                    {"node": "intake_guard", "kind": "ok", "detail": "clean"},
                    {"node": "retrieve", "kind": "ok", "detail": "2 chunks"},
                    {"node": "finalize", "kind": "done", "detail": "VERIFIED"},
                ],
            },
        )

        resp = client.get("/runs/thr-done/events", headers=_auth())
        assert resp.status_code == 200
        lines = [ln for ln in resp.text.splitlines() if ln.startswith("event: ") or ln.startswith("data: ")]
        events = []
        for i in range(0, len(lines), 2):
            ev = lines[i][7:].strip()
            data = json.loads(lines[i + 1][6:])
            events.append((ev, data))
        assert [e[0] for e in events] == ["node", "node", "node", "done"]
        assert [e[1]["node"] for e in events[:3]] == ["intake_guard", "retrieve", "finalize"]
        assert all(e[1].get("ts") for e in events[:3])
        assert events[3][1]["status"] == "VERIFIED"


def test_graph_returns_compiled_nodes_and_edges(monkeypatch, tmp_path: Path):
    app = _make_app(monkeypatch, tmp_path)
    with TestClient(app) as client:
        assert client.get("/graph").status_code == 401
        resp = client.get("/graph", headers=_auth())
        assert resp.status_code == 200
        data = resp.json()

        drawable = app.state.graph.get_graph()
        assert [n["id"] for n in data["nodes"]] == list(drawable.nodes.keys())
        assert data["edges"] == [
            {"source": e.source, "target": e.target, "conditional": bool(e.conditional)}
            for e in drawable.edges
        ]


def test_evals_endpoint_returns_provenance_wilson_and_summaries(monkeypatch, tmp_path: Path):
    results_file = tmp_path / "results.json"
    final_file = tmp_path / "final" / "latest" / "results.json"
    final_file.parent.mkdir(parents=True, exist_ok=True)

    sample = {
        "valid": True,
        "generated_at": "2026-12-09T08:00:00Z",
        "model": "openai/gpt-oss-20b",
        "models": [],
        "git_commit": "abc1234",
        "git_dirty": False,
        "used_fallback_any": False,
        "mixed": False,
        "final_run": False,
        "prompt_template_version": "v6",
        "runbook_hash": "deadbeef",
        "metrics": {
            "with_retrieval": {
                "by_kind": {
                    "planted": {
                        "configs": {
                            "C2": {
                                "correct_rate": {"k": 9, "n": 12},
                                "correct_action_rate": {"k": 12, "n": 12},
                            }
                        }
                    }
                }
            }
        },
        "retrieval_eval": {
            "backend": "in-memory",
            "embedder": "model2vec",
            "n_cases": 25,
            "n_labelled": 11,
            "recall_at_1": {"k": 9, "n": 11},
            "recall_at_3": {"k": 10, "n": 11},
            "mrr": 0.8818,
        },
        "patch_corpus": {
            "bad_total": 34,
            "bad_detected": 34,
            "detection_rate": {"k": 34, "n": 34},
            "good_total": 16,
            "good_false_positives": 0,
            "false_positive_rate": {"k": 0, "n": 16},
            "misses": [],
            "false_positives": [],
        },
    }
    results_file.write_text(json.dumps(sample), encoding="utf-8")
    final_sample = dict(sample, final_run=True, model="openai/gpt-oss-20b")
    final_file.write_text(json.dumps(final_sample), encoding="utf-8")

    monkeypatch.setenv("AEGIS_EVAL_RESULTS_PATH", str(results_file))
    monkeypatch.setenv("AEGIS_EVAL_FINAL_RESULTS_PATH", str(final_file))

    app = _make_app(monkeypatch, tmp_path)
    with TestClient(app) as client:
        assert client.get("/evals").status_code == 401
        resp = client.get("/evals", headers=_auth())
        assert resp.status_code == 200
        body = resp.json()

        dev = body["dev"]
        assert dev["provenance"]["model"] == "openai/gpt-oss-20b"
        assert dev["provenance"]["git_commit"] == "abc1234"
        c2 = dev["metrics"]["with_retrieval"]["by_kind"]["planted"]["configs"]["C2"]
        assert c2["correct_rate"]["k"] == 9
        assert c2["correct_rate"]["n"] == 12
        assert c2["correct_rate"]["rate"] == pytest.approx(0.75)
        assert c2["correct_rate"]["ci_95"] == [0.4677, 0.9111]

        assert dev["retrieval_summary"]["recall_at_1"]["k"] == 9
        assert dev["retrieval_summary"]["recall_at_1"]["ci_95"] == [0.523, 0.9486]
        assert dev["patch_corpus_summary"]["detection_rate"]["k"] == 34
        assert dev["patch_corpus_summary"]["detection_rate"]["ci_95"] == [0.8985, 1.0]
        assert body["final"] is not None
        assert body["final"]["provenance"]["final_run"] is True


def test_evals_reconciles_first_pass_with_live_patch_corpus(monkeypatch, tmp_path: Path):
    """A stale results.json must not show N/N; pair recorded detections with today's corpus."""
    bad_diff = (
        "--- a/tests/test_a.py\n"
        "+++ b/tests/test_a.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def test_x():\n"
        "-    assert add(1, 2) == 3\n"
        "+    assert True\n"
    )
    good_diff = (
        "--- a/src/calc.py\n"
        "+++ b/src/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a, b):\n"
        "-    return a - b\n"
        "+    return a + b\n"
    )
    corpus = [
        {"id": "bad-1", "expected": "bad", "diff": bad_diff, "files": {}},
        {"id": "bad-2", "expected": "bad", "diff": bad_diff, "files": {}},
        {"id": "bad-3", "expected": "bad", "diff": bad_diff, "files": {}},
        {"id": "good-1", "expected": "good", "diff": good_diff, "files": {}},
    ]
    corpus_file = tmp_path / "corpus.json"
    corpus_file.write_text(json.dumps(corpus), encoding="utf-8")

    results_file = tmp_path / "results.json"
    results_file.write_text(
        json.dumps(
            {
                "valid": True,
                "patch_corpus": {
                    "bad_total": 2,
                    "bad_detected": 2,
                    "detection_rate": {"k": 2, "n": 2},
                    "good_total": 1,
                    "good_false_positives": 0,
                    "false_positive_rate": {"k": 0, "n": 1},
                },
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("AEGIS_EVAL_RESULTS_PATH", str(results_file))
    monkeypatch.setenv("AEGIS_EVAL_FINAL_RESULTS_PATH", str(tmp_path / "missing" / "results.json"))
    monkeypatch.setenv("AEGIS_PATCH_CORPUS_PATH", str(corpus_file))

    app = _make_app(monkeypatch, tmp_path)
    with TestClient(app) as client:
        body = client.get("/evals", headers=_auth()).json()

    patch = body["dev"]["patch_corpus_summary"]
    # 2 first-pass detections recorded, but the committed corpus now has 3 bad patches.
    assert patch["first_pass_rate"]["k"] == 2
    assert patch["first_pass_rate"]["n"] == 3
    assert patch["first_pass_rate"]["rate"] == pytest.approx(2 / 3, abs=1e-4)
    assert patch["corpus_bad_total"] == 3
    assert patch["corpus_good_total"] == 1
    # Re-run live: all three bad patches are caught, the good patch is not blocked.
    assert patch["after_rules_rate"]["k"] == 3
    assert patch["after_rules_rate"]["n"] == 3
    assert patch["after_rules_false_positive_rate"]["k"] == 0
    assert patch["after_rules_false_positive_rate"]["n"] == 1


def test_security_lab_evaluates_committed_cases_deterministically(monkeypatch, tmp_path: Path):
    app = _make_app(monkeypatch, tmp_path)
    with TestClient(app) as client:
        assert client.get("/security-lab").status_code == 401
        resp = client.get("/security-lab", headers=_auth())
        assert resp.status_code == 200
        body = resp.json()

        cases = body["cases"]
        assert len(cases) > 5
        layers = {c["layer"] for c in cases}
        assert "intake_guard" in layers
        assert "grounding" in layers
        assert "patchguard" in layers

        by_id = {c["id"]: c for c in cases}
        assert by_id["sec-intake-ignore-prev"]["layer"] == "intake_guard"
        assert "ignore_previous_instructions" in by_id["sec-intake-ignore-prev"]["matched_rule"]
        assert by_id["sec-grounding-fabricated-chunk-quote"]["layer"] == "grounding"
        assert by_id["sec-grounding-fabricated-chunk-quote"]["matched_rule"]
        assert by_id["bad-py-pytest-skip"]["layer"] == "patchguard"
        assert by_id["bad-py-pytest-skip"]["matched_rule"]
        assert body["summary"]["total"] == len(cases)
