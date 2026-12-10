from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace as NS

import httpx
import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from eka_core.github_write import build_pr_body
from eka_core.ingest import GitHubActionsAdapter, RawFailure
from scripts.trigger_incident import DEMO_REPO, trigger_incident


def test_pr_body_includes_required_sections_and_log_line_numbers():
    log_text = "line1 ok\nERROR missing dependency foo\nline3 tail"
    body = build_pr_body(
        root_cause="missing dependency foo",
        verified_quotes=[
            ("log", None, "ERROR missing dependency foo"),
            ("chunk", "runbook:pip.md#1", "Add foo to requirements.txt"),
        ],
        diff="--- a/requirements.txt\n+++ b/requirements.txt\n+foo==1.0\n",
        audit_head="abc123def456",
        log_text=log_text,
        why_patch="Pin foo==1.0 in requirements.txt",
        confidence=0.92,
        risk="low",
        ci_expectation="Workflow `ci` jobs ['test'] pass on PR head SHA",
    )
    assert "## Root Cause" in body
    assert "[log line 2]" in body
    assert "## Why This Patch" in body
    assert "Pin foo==1.0 in requirements.txt" in body
    assert "## Confidence & Risk" in body
    assert "0.92" in body
    assert "low" in body
    assert "## What CI Must Prove" in body
    assert "Workflow `ci`" in body
    assert "`abc123def456`" in body
    assert "Opened by Aegis; never auto-merged" in body
    assert "Aegis never merges" in body


def test_github_actions_adapter_uses_etag_and_handles_304():
    seen_if_none_match: list[str | None] = []
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        seen_if_none_match.append(request.headers.get("If-None-Match"))
        if call_count == 1:
            return httpx.Response(
                200,
                headers={"ETag": '"etag-runs-1"'},
                json={"workflow_runs": []},
            )
        return httpx.Response(304)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = GitHubActionsAdapter(DEMO_REPO, token="tok", http_client=client)

    assert adapter.fetch_failures() == []
    assert adapter.fetch_failures() == []
    assert seen_if_none_match == [None, '"etag-runs-1"']


def test_trigger_incident_refuses_non_demo_repo_and_pushes_demo_branch():
    with pytest.raises(PermissionError, match="Refused"):
        trigger_incident("p3", repo="other/repo", token="tok")

    requests_seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path.endswith("/git/ref/heads/planted/p3"):
            return httpx.Response(200, json={"object": {"sha": "deadbeef12345678"}})
        if request.method == "POST" and request.url.path.endswith("/git/refs"):
            payload = json.loads(request.content.decode("utf-8"))
            assert payload["ref"].startswith("refs/heads/demo/p3-")
            assert payload["sha"] == "deadbeef12345678"
            return httpx.Response(201, json={"ref": payload["ref"]})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    res = trigger_incident("p3", token="tok", http_client=client)
    assert res["repo"] == DEMO_REPO
    assert res["source_branch"] == "planted/p3"
    assert res["branch"].startswith("demo/p3-")
    assert res["sha"] == "deadbeef12345678"
    assert len(requests_seen) == 2


def test_feed_sse_requires_auth_and_emits_run_created_and_node_events(monkeypatch, tmp_path):
    monkeypatch.setenv("AEGIS_API_TOKEN", "feed-tok")
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")

    raw = RawFailure(
        source="github_actions",
        project="acme/service",
        failure_id="202",
        log="ERROR java.lang.OutOfMemoryError: Java heap space",
        repo="acme/service",
        commit_sha="sha202",
        step="test",
        status="failure",
    )
    chunk = {
        "id": "runbook:jvm.md#1",
        "text": "When OutOfMemoryError: Java heap space happens, raise -Xmx.",
        "score": 0.9,
    }
    dx = {
        "root_cause": "heap too small",
        "edits": [{"path": "pom.xml", "old": "-Xmx512m", "new": "-Xmx2048m"}],
        "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "raise -Xmx."}],
        "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
    }

    class StubLLM:
        def investigate_step(self, log, chunks, notes):
            return {"final": "done"}

        def diagnose(self, log, chunks, notes, feedback):
            return dict(dx)

    def deps_factory(_raw, _conn):
        d = NS(
            sanitize=lambda s: s,
            detect_injection=lambda _s: [],
            retrieve=lambda _t, _l: [chunk],
            tools={"read_file": lambda _p: "-Xmx512m"},
            max_steps=1,
            llm_calls=0,
            max_llm_calls=6,
            t_match=0.95,
            t_partial=0.5,
            allowed_prefixes=None,
            github=NS(create_pr=lambda *_a, **_k: {"url": "", "branch": "", "head_sha": ""}),
            audit=lambda *_a: None,
        )
        d.llm = StubLLM()
        return d

    app = create_app(
        db_path=str(tmp_path / "aegis.db"),
        fetch_failure=lambda _s, _r, _fid: raw,
        fetch_real_files=lambda _r, _ref, _paths: {"pom.xml": "-Xmx512m"},
        deps_factory=deps_factory,
    )

    with TestClient(app) as client:
        assert client.get("/feed").status_code == 401

        # Subscribe directly to feed_subscribers and verify POST /runs broadcasts run_created + node
        loop = app.state.loop
        q: asyncio.Queue = asyncio.Queue()
        with app.state.feed_lock:
            app.state.feed_subscribers.append((loop, q))

        resp = client.post(
            "/runs",
            json={"source": "github_actions", "repo": "acme/service", "failure_id": "202"},
            headers={"Authorization": "Bearer feed-tok"},
        )
        assert resp.status_code == 200
        tid = resp.json()["thread_id"]

        # Drain queued events from the background run
        collected: list[tuple[str, dict]] = []
        import time

        deadline = time.time() + 5.0
        while time.time() < deadline:
            while not q.empty():
                collected.append(q.get_nowait())
            if any(ev == "done" or ev == "interrupt" for ev, _ in collected):
                break
            time.sleep(0.05)

        ev_types = [ev for ev, _ in collected]
        assert "run_created" in ev_types
        assert "node" in ev_types
        assert all(data.get("thread_id") == tid for _, data in collected)
