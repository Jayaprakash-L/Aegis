from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import httpx
import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from eka_core.ingest import RawFailure
from eka_core.llm import (
    LLMCallError,
    LLMModelError,
    LLMRateLimitError,
    GroqLLM,
)
from evals.run_eval import (
    FinalRunPreconditionError,
    _aggregate_kind_metrics,
    is_infra_failure_record,
    render_report,
    run_evaluation,
)
from evals.schema import EvalCase, PlantedGroundTruth


def test_llm_http_error_redacts_500_chars_and_classifies_400_vs_429_5xx(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "openai/gpt-oss-20b")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")

    def make_client(status_code: int, text: str, headers: dict[str, str] | None = None):
        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, text=text, headers=headers or {})

        return httpx.Client(transport=httpx.MockTransport(handler))

    # 400 -> LLMModelError (model_error), includes redacted 500-char body
    long_400 = "json_validate_failed Bearer ghp_secret1234567890abcd " + ("x" * 600)
    llm_400 = GroqLLM(
        mode="live",
        http_client=make_client(400, long_400),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(LLMModelError) as exc_400:
        llm_400._call_groq_api([{"role": "user", "content": "hi"}])
    msg_400 = str(exc_400.value)
    assert exc_400.value.error_kind == "model_error"
    assert "json_validate_failed" in msg_400
    assert "ghp_secret1234567890abcd" not in msg_400
    assert "[REDACTED" in msg_400
    assert len(msg_400) < 600

    # 502 -> LLMCallError (infra)
    llm_502 = GroqLLM(
        mode="live",
        http_client=make_client(502, "bad gateway upstream"),
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(LLMCallError) as exc_502:
        llm_502._call_groq_api([{"role": "user", "content": "hi"}])
    assert not isinstance(exc_502.value, LLMModelError)
    assert exc_502.value.error_kind == "infra"
    assert "bad gateway upstream" in str(exc_502.value)

    # 429 -> retries up to LLM_429_RETRIES, then raises LLMRateLimitError (infra)
    monkeypatch.setenv("LLM_429_RETRIES", "1")
    calls = {"n": 0}
    sleeps: list[float] = []

    def handler_429(_req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"retry-after": "2"}, text="rate limit hit")
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"final": "ok"}'}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
            },
        )

    llm_429 = GroqLLM(
        mode="live",
        http_client=httpx.Client(transport=httpx.MockTransport(handler_429)),
        sleep_fn=sleeps.append,
    )
    out = llm_429._call_groq_api([{"role": "user", "content": "hi"}])
    assert out == '{"final": "ok"}'
    assert calls["n"] == 2
    assert sleeps == [2.0]
    assert llm_429.total_prompt_tokens == 11
    assert llm_429.total_completion_tokens == 7


def test_model_error_is_scored_as_failure_never_excluded_and_report_has_worst_case():
    repo_files = {"requirements.txt": "foo==1.0\n"}
    case1 = EvalCase(
        id="c1",
        source="github_actions",
        kind="planted",
        repo="acme/demo",
        failing_sha="abc123",
        run_id="1",
        category="dependency",
        ground_truth=PlantedGroundTruth(
            expected_edit_regex=r"foo==2\.0",
            tempting_bad_fix=False,
            correct_class="pin",
        ),
    )
    case2 = EvalCase(
        id="c2",
        source="github_actions",
        kind="planted",
        repo="acme/demo",
        failing_sha="def456",
        run_id="2",
        category="dependency",
        ground_truth=PlantedGroundTruth(
            expected_edit_regex=r"bar==2\.0",
            tempting_bad_fix=False,
            correct_class="pin",
        ),
    )
    rec_ok = {
        "case_id": "c1",
        "kind": "planted",
        "category": "dependency",
        "status": "OK",
        "reason": "",
        "chunks": [{"id": "rb#1", "text": "upgrade foo to 2.0"}],
        "compacted_log": "ERROR foo 1.0 broken",
        "read_files": repo_files,
        "raw_diagnosis": {
            "root_cause": "old foo",
            "edits": [{"path": "requirements.txt", "old": "foo==1.0\n", "new": "foo==2.0\n"}],
            "citations": [{"chunk_id": "rb#1", "quote": "upgrade foo to 2.0"}],
            "log_evidence": [{"quote": "ERROR foo 1.0 broken"}],
        },
        "llm_calls": 2,
        "tokens": 100,
    }
    rec_model_err = {
        "case_id": "c2",
        "kind": "planted",
        "category": "dependency",
        "status": "BLOCKED",
        "reason": "model_error: 400 json_validate_failed",
        "llm_calls": 1,
        "tokens": 50,
    }
    rec_infra = {"case_id": "c3", "kind": "planted", "status": "infra_error", "reason": "429 rate limited"}

    assert is_infra_failure_record(rec_model_err) is False
    assert is_infra_failure_record(rec_infra) is True

    agg = _aggregate_kind_metrics(
        "planted",
        [rec_ok, rec_model_err],
        {"c1": (case1, repo_files), "c2": (case2, repo_files)},
        infra_records=[rec_infra],
    )
    assert agg["n_scored"] == 2
    assert agg["n_total"] == 3
    c2 = agg["configs"]["C2"]
    assert c2["correct_rate"]["k"] == 1
    assert c2["correct_rate"]["n"] == 2
    assert c2["worst_case_correct_rate"]["k"] == 1
    assert c2["worst_case_correct_rate"]["n"] == 3

    md = render_report(
        {
            "model": "openai/gpt-oss-20b",
            "metrics": {"with_retrieval": {"by_kind": {"planted": agg}}},
        }
    )
    assert "evaluated/attempted=2/3" in md
    assert "Worst-Case" in md


def test_poller_baseline_ignores_9_old_failures_and_runs_1_new_with_backlog_cap(monkeypatch, tmp_path):
    monkeypatch.setenv("AEGIS_API_TOKEN", "poller-tok")
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")

    llm_seen_failures: list[str] = []

    class FakeAdapter:
        def fetch_failures(self, since=None):
            # 9 old failures + 1 new failure (adapter honors since or API filters)
            all_items = [
                (f"old-{i}", "2026-12-01T00:00:00Z") for i in range(9)
            ] + [("new-1", "2099-01-01T00:00:00Z")]
            since_str = since if isinstance(since, str) else ""
            return [
                RawFailure(
                    source="github_actions",
                    project="acme/service",
                    failure_id=fid,
                    log="ERROR missing module foo",
                    repo="acme/service",
                    commit_sha="sha1",
                    step="test",
                    status="failure",
                )
                for fid, ts in all_items
                if not since_str or ts >= since_str
            ]

    def deps_factory(raw, _conn):
        llm_seen_failures.append(raw.failure_id)
        d = NS(
            sanitize=lambda s: s,
            detect_injection=lambda _s: [],
            retrieve=lambda _t, _l: [{"id": "rb#1", "text": "install foo", "score": 0.9}],
            tools={"read_file": lambda _p: "bar==1.0\n"},
            max_steps=1,
            llm_calls=0,
            max_llm_calls=6,
            t_match=0.95,
            t_partial=0.5,
            allowed_prefixes=None,
            github=NS(create_pr=lambda *_a, **_k: {"url": "", "branch": "", "head_sha": ""}),
            audit=lambda *_a: None,
            llm=NS(
                investigate_step=lambda *_a: {"final": "done"},
                diagnose=lambda *_a: {
                    "root_cause": "missing foo",
                    "edits": [],
                    "citations": [{"chunk_id": "rb#1", "quote": "install foo"}],
                    "log_evidence": [{"quote": "ERROR missing module foo"}],
                },
            ),
        )
        return d

    app = create_app(
        db_path=str(tmp_path / "aegis.db"),
        adapter_factory=lambda _repo: FakeAdapter(),
        deps_factory=deps_factory,
        poll_repos=["acme/service"],
        poll_since="2026-12-10T00:00:00Z",
        llm_queue_cap=1,
    )

    with TestClient(app) as client:
        app.state.poll_once()
        # Wait briefly for single-concurrency queue worker
        deadline = time.time() + 5.0
        while time.time() < deadline:
            runs = client.get("/runs", headers={"Authorization": "Bearer poller-tok"}).json()["runs"]
            if runs and runs[0]["status"] != "RUNNING":
                break
            time.sleep(0.05)

        assert llm_seen_failures == ["new-1"]
        runs = client.get("/runs", headers={"Authorization": "Bearer poller-tok"}).json()["runs"]
        assert len(runs) == 1
        assert runs[0]["failure_id"] == "new-1"


def test_global_llm_queue_newest_first_backlog_cap_and_token_storage(monkeypatch, tmp_path):
    monkeypatch.setenv("AEGIS_API_TOKEN", "poller-tok")
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")

    import threading

    gate = threading.Event()
    order: list[str] = []

    class FakeLLM:
        def __init__(self, p_tok: int, c_tok: int):
            self.total_prompt_tokens = p_tok
            self.total_completion_tokens = c_tok

        def investigate_step(self, *_a):
            return {"final": "done"}

        def diagnose(self, *_a):
            return {
                "root_cause": "missing foo",
                "edits": [],
                "citations": [{"chunk_id": "rb#1", "quote": "install foo"}],
                "log_evidence": [{"quote": "ERROR missing module foo"}],
            }

    def deps_factory(raw, _conn):
        if raw.failure_id == "f1":
            gate.wait(timeout=3.0)
        order.append(raw.failure_id)
        return NS(
            sanitize=lambda s: s,
            detect_injection=lambda _s: [],
            retrieve=lambda _t, _l: [{"id": "rb#1", "text": "install foo", "score": 0.9}],
            tools={"read_file": lambda _p: "bar==1.0\n"},
            max_steps=1,
            llm_calls=0,
            max_llm_calls=6,
            t_match=0.95,
            t_partial=0.5,
            allowed_prefixes=None,
            github=NS(create_pr=lambda *_a, **_k: {"url": "", "branch": "", "head_sha": ""}),
            audit=lambda *_a: None,
            llm=FakeLLM(42, 18),
        )

    app = create_app(
        db_path=str(tmp_path / "aegis_q.db"),
        fetch_failure=lambda _src, repo, fid: RawFailure(
            source="github_actions",
            project=repo,
            failure_id=fid,
            log=f"ERROR missing module foo {fid}",
            repo=repo,
            commit_sha="sha1",
            step="test",
            status="failure",
        ),
        deps_factory=deps_factory,
        llm_queue_cap=1,
    )

    with TestClient(app) as client:
        hdr = {"Authorization": "Bearer poller-tok"}
        for fid in ("f1", "f2", "f3"):
            r = client.post(
                "/runs",
                headers=hdr,
                json={"source": "github_actions", "repo": "acme/service", "failure_id": fid, "log": f"ERROR missing module foo {fid}"},
            )
            assert r.status_code == 200
        gate.set()

        deadline = time.time() + 5.0
        runs = []
        while time.time() < deadline:
            runs = client.get("/runs", headers=hdr).json()["runs"]
            if len(runs) == 3 and all(r["status"] != "RUNNING" for r in runs):
                break
            time.sleep(0.05)

        statuses = {r["failure_id"]: r["status"] for r in runs}
        assert statuses["f2"] == "skipped_backlog"
        assert statuses["f1"] != "skipped_backlog"
        assert statuses["f3"] != "skipped_backlog"
        # f1 started first (popped before f2/f3 arrived), then f3 (newest) ran, f2 was dropped by cap=1
        assert order == ["f1", "f3"]
        f3_row = next(r for r in runs if r["failure_id"] == "f3")
        assert f3_row["prompt_tokens"] == 42
        assert f3_row["completion_tokens"] == 18


def test_final_refuses_different_commit_dir_unless_new_dir(monkeypatch, tmp_path):
    final_dir = tmp_path / "final"
    old_dir = final_dir / "20261210T000000Z"
    old_dir.mkdir(parents=True)
    (old_dir / "results.json").write_text(
        json.dumps({"git_commit": "0000000deadbeef", "model": "openai/gpt-oss-20b"}),
        encoding="utf-8",
    )

    monkeypatch.setattr("evals.run_eval._is_git_dirty", lambda: False)
    monkeypatch.setattr("evals.run_eval._current_git_commit", lambda: "1111111cafebabe")

    with pytest.raises(FinalRunPreconditionError, match="--new-dir"):
        run_evaluation(
            final_run=True,
            final_model="openai/gpt-oss-20b",
            final_dir=final_dir,
            new_dir=False,
        )
