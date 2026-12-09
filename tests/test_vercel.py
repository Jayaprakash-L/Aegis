from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import httpx
import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from eka_core.ingest import SourceAdapter
from eka_core.store import get_metrics, init_store
from eka_core.tools import GitHubReadTools
from eka_core.vercel import MAX_VERCEL_LOG_BYTES, VercelAPIError, VercelAdapter
from evals.schema import load_case, load_manifest
from scripts.capture_own import OWN_REAL_LABEL_NOTE, capture_own_case
from scripts.vercel_probe import probe_gh_statuses, probe_vercel_project

TOKEN = "test-aegis-api-token-123"
CHUNK = {
    "id": "runbook:next.md#1",
    "text": "# Next Build\nEnsure package.json specifies compatible dependency version.",
    "score": 0.9,
}


def _auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


def _parse_sse(text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in text.strip().split("\n\n"):
        if not block.strip():
            continue
        ev_name = ""
        ev_data = {}
        for line in block.splitlines():
            if line.startswith("event: "):
                ev_name = line[7:].strip()
            elif line.startswith("data: "):
                ev_data = json.loads(line[6:])
        if ev_name:
            events.append((ev_name, ev_data))
    return events


def test_vercel_adapter_list_and_event_parsing_and_defensive_git_meta(monkeypatch):
    monkeypatch.setenv("VERCEL_TOKEN", "vc_tok_secret_123456")
    monkeypatch.setenv("VERCEL_TEAM_ID", "team_123")
    monkeypatch.setenv("AEGIS_VERCEL_PROJECTS", "my-web")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v6/deployments":
            assert request.url.params["app"] == "my-web"
            assert request.url.params["teamId"] == "team_123"
            assert request.url.params["state"] == "ERROR"
            return httpx.Response(
                200,
                json={
                    "deployments": [
                        {
                            "uid": "dpl_old",
                            "name": "my-web",
                            "state": "ERROR",
                            "created": 1000,
                            "meta": {},
                        },
                        {
                            "uid": "dpl_ready",
                            "name": "my-web",
                            "state": "READY",
                            "created": 5000,
                        },
                        {
                            "uid": "dpl_good_meta",
                            "name": "my-web",
                            "state": "ERROR",
                            "created": 3000,
                            "meta": {
                                "githubCommitOrg": "acme",
                                "githubCommitRepo": "web-app",
                                "githubCommitSha": "sha_abc123",
                            },
                        },
                        {
                            "uid": "dpl_missing_git",
                            "name": "my-web",
                            "state": "ERROR",
                            "created": 4000,
                            # missing meta/gitSource -> must not crash, repo=None
                        },
                    ]
                },
            )
        if request.url.path == "/v3/deployments/dpl_good_meta/events":
            return httpx.Response(
                200,
                json=[
                    {"type": "deployment-state", "payload": {"text": "ignored state event"}},
                    {"type": "command", "payload": {"text": "npm run build"}},
                    {"type": "stdout", "payload": {"text": "Creating optimized build..."}},
                    {"type": "stderr", "payload": {"info": {"stderr": "ERROR: Module not found in src/index.ts"}}},
                ],
            )
        if request.url.path == "/v3/deployments/dpl_missing_git/events":
            return httpx.Response(
                200,
                text='{"type":"stderr","text":"ERROR: missing env var"}\nnot-json-line\n',
            )
        raise AssertionError(f"Unexpected path {request.url.path}")

    adapter: SourceAdapter = VercelAdapter(http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    failures = adapter.fetch_failures(since=2000)

    assert len(failures) == 2
    assert failures[0].source == "vercel"
    assert failures[0].project == "my-web"
    assert failures[0].failure_id == "dpl_good_meta"
    assert failures[0].repo == "acme/web-app"
    assert failures[0].commit_sha == "sha_abc123"
    assert failures[0].step == "build"
    assert "ignored state event" not in failures[0].log
    assert "npm run build\nCreating optimized build...\nERROR: Module not found in src/index.ts" == failures[0].log

    assert failures[1].failure_id == "dpl_missing_git"
    assert failures[1].repo is None
    assert failures[1].commit_sha == ""
    assert failures[1].log == "ERROR: missing env var"


def test_vercel_adapter_caps_log_at_2mb(monkeypatch):
    monkeypatch.setenv("VERCEL_TOKEN", "vc_tok_secret_123456")

    big_chunk = "A" * (MAX_VERCEL_LOG_BYTES + 50000)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v6/deployments":
            return httpx.Response(
                200,
                json={
                    "deployments": [
                        {
                            "uid": "dpl_big",
                            "name": "web",
                            "state": "ERROR",
                            "created": 1000,
                            "meta": {"githubOrg": "acme", "githubRepo": "web", "githubCommitSha": "sha1"},
                        }
                    ]
                },
            )
        if request.url.path == "/v3/deployments/dpl_big/events":
            return httpx.Response(200, json=[{"type": "stdout", "text": big_chunk}])
        return httpx.Response(404)

    adapter = VercelAdapter(projects=["web"], http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    res = adapter.fetch_failures()
    assert len(res) == 1
    assert len(res[0].log.encode("utf-8")) <= MAX_VERCEL_LOG_BYTES
    assert len(res[0].log.encode("utf-8")) == MAX_VERCEL_LOG_BYTES


@pytest.mark.parametrize("status_code", [429, 502])
def test_vercel_poll_429_or_5xx_fails_cleanly_without_crash_or_llm_call(monkeypatch, tmp_path, status_code):
    monkeypatch.setenv("AEGIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")
    monkeypatch.setenv("VERCEL_TOKEN", "vc_tok_secret_123456")
    monkeypatch.setenv("AEGIS_POLL_VERCEL_PROJECTS", "web-proj")

    llm_calls = []

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": {"message": "upstream failure"}})

    v_client = httpx.Client(transport=httpx.MockTransport(handler))
    app = create_app(
        db_path=str(tmp_path / "vpoll_err.db"),
        vercel_adapter_factory=lambda projs: VercelAdapter(projects=projs, http_client=v_client),
        deps_factory=lambda *a, **k: llm_calls.append(1),
    )
    with TestClient(app):
        # Poll fails cleanly, sets last_poll_error, never calls LLM or crashes
        app.state.poll_once()
        assert app.state.last_poll_error is not None
        assert str(status_code) in app.state.last_poll_error
        assert llm_calls == []


def test_vercel_missing_git_metadata_runs_observe_only_no_pr_with_trace_and_redacts_secrets(monkeypatch, tmp_path):
    monkeypatch.setenv("AEGIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")
    monkeypatch.setenv("AEGIS_AUTO_ALLOW", "1")
    monkeypatch.setenv("VERCEL_TOKEN", "vc_tok_secret_123456")

    secret = "ghp_vercelBuildSecretToken123456789"
    pr_calls = []
    db_path = str(tmp_path / "obs.db")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v13/deployments/dpl_nogit":
            return httpx.Response(
                200,
                json={"uid": "dpl_nogit", "name": "obs-proj", "state": "ERROR", "meta": {}},
            )
        if request.url.path == "/v3/deployments/dpl_nogit/events":
            return httpx.Response(
                200,
                json=[{"type": "stderr", "text": f"ERROR: build failed with token {secret}"}],
            )
        return httpx.Response(404)

    v_client = httpx.Client(transport=httpx.MockTransport(handler))

    class ObsLLM:
        def investigate_step(self, log, chunks, notes):
            return {"final": "observe only"}

        def diagnose(self, log, chunks, notes, feedback):
            return {
                "root_cause": "missing build config",
                "edits": [],
                "citations": [{"chunk_id": "runbook:next.md#1", "quote": "Ensure package.json specifies compatible dependency version."}],
                "log_evidence": [{"quote": "ERROR: build failed with token [REDACTED_GH_TOKEN]"}],
            }

    def deps_factory(raw, conn):
        return NS(
            sanitize=lambda s: s,
            detect_injection=lambda _s: [],
            retrieve=lambda _t, _l: [CHUNK],
            llm=ObsLLM(),
            tools={},
            max_steps=1,
            llm_calls=0,
            max_llm_calls=6,
            t_match=0.5,
            t_partial=0.0,
            allowed_prefixes=None,
            github=NS(create_pr=lambda *a, **k: pr_calls.append(a) or {"url": "bad", "branch": "b"}),
            audit=lambda *_a: None,
        )

    app = create_app(
        db_path=db_path,
        fetch_failure=lambda src, proj, fid: VercelAdapter(projects=[proj], http_client=v_client).fetch_failure_by_id(proj, fid),
        deps_factory=deps_factory,
    )
    with TestClient(app) as client:
        r = client.post(
            "/runs",
            json={"source": "vercel", "project": "obs-proj", "failure_id": "dpl_nogit"},
            headers=_auth_headers(),
        )
        assert r.status_code == 200
        tid = r.json()["thread_id"]

        events = _parse_sse(client.get(f"/runs/{tid}/events", headers=_auth_headers()).text)
        obs_events = [d for ev, d in events if ev == "node" and d["node"] == "observe_only"]
        assert len(obs_events) == 1
        assert "observe-only" in obs_events[0]["detail"]
        assert pr_calls == []

        run_obj = client.get(f"/runs/{tid}", headers=_auth_headers()).json()
        assert run_obj["diagnosis"]["root_cause"] == "missing build config"
        assert run_obj["pr_url"] == ""

    # Secret must have been redacted before storage in failures table
    conn = init_store(db_path)
    row = conn.execute("SELECT redacted_log FROM failures WHERE failure_id = 'dpl_nogit'").fetchone()
    assert row is not None
    assert secret not in row["redacted_log"]
    assert "[REDACTED_GH_TOKEN]" in row["redacted_log"]
    conn.close()


def test_vercel_post_runs_poller_dedupe_read_file_and_status_ci_acceptance(monkeypatch, tmp_path):
    monkeypatch.setenv("AEGIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")
    monkeypatch.setenv("AEGIS_AUTO_ALLOW", "1")
    monkeypatch.setenv("VERCEL_TOKEN", "vc_tok_secret_123456")
    monkeypatch.setenv("AEGIS_VERCEL_STATUS_CONTEXT", "Vercel")

    vc_ci_state = {"stage": "other_ok"}
    seen_github_refs: list[str] = []

    def vc_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path in {"/v6/deployments", "/v13/deployments/dpl_fix1"}:
            dep = {
                "uid": "dpl_fix1",
                "name": "web-app",
                "state": "ERROR",
                "created": 1000,
                "meta": {
                    "githubCommitOrg": "acme",
                    "githubCommitRepo": "web-app",
                    "githubCommitSha": "commit_sha_42",
                },
            }
            return httpx.Response(200, json=dep if "v13" in request.url.path else {"deployments": [dep]})
        if request.url.path == "/v3/deployments/dpl_fix1/events":
            return httpx.Response(200, json=[{"type": "stderr", "text": "ERROR: bad version in package.json"}])
        return httpx.Response(404)

    def gh_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/acme/web-app/contents/package.json":
            seen_github_refs.append(str(request.url.params.get("ref") or ""))
            import base64

            enc = base64.b64encode(b'{"version": "1.0.0"}\n').decode("ascii")
            return httpx.Response(200, json={"content": enc, "encoding": "base64"})
        if path == "/repos/acme/web-app/commits/pr-sha-v1/status":
            if vc_ci_state["stage"] == "other_ok":
                return httpx.Response(200, json={"statuses": [{"context": "ci/other-check", "state": "success"}]})
            return httpx.Response(200, json={"statuses": [{"context": "Vercel - web-app", "state": "success"}]})
        if path == "/repos/acme/web-app/commits/pr-sha-v1/check-runs":
            return httpx.Response(200, json={"check_runs": []})
        return httpx.Response(404, json={})

    v_client = httpx.Client(transport=httpx.MockTransport(vc_handler))
    gh_tools = GitHubReadTools(
        token="gh_tok",
        http_client=httpx.Client(transport=httpx.MockTransport(gh_handler), base_url="https://api.github.com"),
    )

    class VercelFixLLM:
        def investigate_step(self, log, chunks, notes):
            return {"tool": "read_file", "args": {"path": "package.json"}}

        def diagnose(self, log, chunks, notes, feedback):
            return {
                "root_cause": "bad version in package.json",
                "edits": [{"path": "package.json", "old": '"version": "1.0.0"', "new": '"version": "1.0.1"'}],
                "citations": [{"chunk_id": "runbook:next.md#1", "quote": "Ensure package.json specifies compatible dependency version."}],
                "log_evidence": [{"quote": "ERROR: bad version in package.json"}],
            }

    def deps_factory(raw, conn):
        return NS(
            sanitize=lambda s: s,
            detect_injection=lambda _s: [],
            retrieve=lambda _t, _l: [CHUNK],
            llm=VercelFixLLM(),
            tools=gh_tools.as_dict(default_repo=raw.repo, default_ref=raw.commit_sha),
            max_steps=1,
            llm_calls=0,
            max_llm_calls=6,
            t_match=0.6,
            t_partial=0.0,
            allowed_prefixes=None,
            github=NS(
                create_pr=lambda tenant, run_id, dx, attempt=0: {
                    "url": "https://example.invalid/pr/v1",
                    "branch": "aegis/fix-v1-0",
                    "head_sha": "pr-sha-v1",
                }
            ),
            audit=lambda *_a: None,
        )

    app = create_app(
        db_path=str(tmp_path / "vc_full.db"),
        fetch_failure=lambda src, proj, fid: VercelAdapter(projects=[proj], http_client=v_client).fetch_failure_by_id(proj, fid),
        deps_factory=deps_factory,
        vercel_adapter_factory=lambda projs: VercelAdapter(projects=projs, http_client=v_client),
        github_read_tools=gh_tools,
        poll_vercel_projects=["web-app"],
        poll_interval_seconds=3600.0,
    )
    with TestClient(app) as client:
        # 1. Poller ingests dpl_fix1 once; second poll dedupes by failure_id
        app.state.poll_once()
        runs = app.state.conn.execute("SELECT thread_id FROM runs WHERE failure_id = 'dpl_fix1'").fetchall()
        assert len(runs) == 1
        tid = runs[0]["thread_id"]
        app.state.poll_once()
        runs_after = app.state.conn.execute("SELECT thread_id FROM runs WHERE failure_id = 'dpl_fix1'").fetchall()
        assert len(runs_after) == 1

        # 2. Graph reached AWAITING_CI and read_file used mapped GitHub repo at commit_sha_42
        events1 = _parse_sse(client.get(f"/runs/{tid}/events", headers=_auth_headers()).text)
        assert events1[-1][0] == "interrupt" and events1[-1][1]["kind"] == "await_ci"
        assert seen_github_refs and all(ref == "commit_sha_42" for ref in seen_github_refs)

        # 3. Non-Vercel "success" status MUST be ignored -> stays AWAITING_CI
        assert app.state.poll_ci_once() == 0
        assert client.get(f"/runs/{tid}", headers=_auth_headers()).json()["status"] == "AWAITING_CI"

        # 4. Vercel "success" status for PR head_sha resumes await_ci -> VERIFIED
        vc_ci_state["stage"] = "vercel_ok"
        assert app.state.poll_ci_once() == 1
        events2 = _parse_sse(client.get(f"/runs/{tid}/events", headers=_auth_headers()).text)
        assert events2[-1] == ("done", {"status": "VERIFIED"})
        assert client.get(f"/runs/{tid}", headers=_auth_headers()).json()["status"] == "VERIFIED"


def test_vercel_probe_and_capture_own_script(monkeypatch, tmp_path):
    vc_secret = "vc_super_secret_token_never_printed"
    monkeypatch.setenv("VERCEL_TOKEN", vc_secret)
    monkeypatch.setenv("VERCEL_TEAM_ID", "team_probe")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v6/deployments":
            return httpx.Response(
                200,
                json={
                    "deployments": [
                        {
                            "uid": "dpl_probe1",
                            "name": "probe-proj",
                            "state": "ERROR",
                            "created": 1234,
                            "meta": {"githubCommitOrg": "acme", "githubCommitRepo": "probe", "githubCommitSha": "sha999"},
                        },
                        {"uid": "dpl_probe2", "name": "probe-proj", "state": "READY", "created": 1200},
                    ]
                },
            )
        if request.url.path == "/v3/deployments/dpl_probe1/events":
            return httpx.Response(
                200,
                json=[{"type": "stderr", "text": f"line {vc_secret}", "payload": {"text": "err", "info": {}}}],
            )
        if request.url.path == "/repos/acme/probe/commits/sha999/status":
            return httpx.Response(200, json={"statuses": [{"context": "Vercel - probe", "state": "success"}]})
        if request.url.path == "/repos/acme/probe/commits/sha999/check-runs":
            return httpx.Response(200, json={"check_runs": [{"name": "Vercel", "status": "completed", "conclusion": "success"}]})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    summary = probe_vercel_project("probe-proj", http_client=client)
    serialized = json.dumps(summary)
    assert vc_secret not in serialized
    assert summary["states_seen"] == ["ERROR", "READY"]
    assert summary["event_types_seen"] == ["stderr"]
    assert any("meta.githubCommitSha" in f for f in summary["git_fields"])

    gh_summary = probe_gh_statuses("acme/probe", "sha999", http_client=client)
    assert gh_summary["statuses"][0]["context"] == "Vercel - probe"
    assert gh_summary["check_runs"][0]["name"] == "Vercel"

    # capture_own_case writes kind='own_real', empty ground_truth, and human label note
    cases_dir = tmp_path / "cases"
    manifest_path = tmp_path / "manifest.json"
    entry = capture_own_case(
        "vercel",
        "probe-proj",
        "dpl_probe1",
        cases_dir=cases_dir,
        manifest_path=manifest_path,
        vercel_client=client,
        github_client=client,
    )
    assert entry.kind == "own_real"
    assert entry.note == OWN_REAL_LABEL_NOTE
    manifest = load_manifest(manifest_path)
    assert len(manifest) == 1 and manifest[0].kind == "own_real"
    saved_case, saved_log, _ = load_case(entry.id, cases_dir=cases_dir)
    assert saved_case.ground_truth.files == []
    assert saved_case.ground_truth.summary == ""
