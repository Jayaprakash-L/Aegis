from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import httpx
import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from eka_core.audit import append_audit, verify_audit_chain
from eka_core.graph import build_graph
from eka_core.ingest import RawFailure
from eka_core.store import (
    SqliteSaver,
    close_store,
    create_run_record,
    init_store,
    save_incident,
    save_normal_log,
    update_run_record,
)
from eka_core.triage import compact_log, fingerprint

TOKEN = "test-aegis-api-token-123"
WEBHOOK_SECRET = "test-webhook-secret-456"
LOG = "ERROR java.lang.OutOfMemoryError: Java heap space\nJVM flags: -Xmx512m"
CHUNK = {
    "id": "runbook:jvm.md#1",
    "text": "# Heap OOM\nWhen a JVM throws OutOfMemoryError: Java heap space, raise -Xmx to at least 2048m.",
    "score": 0.7,
}
GOOD_DX = {
    "root_cause": "heap too small",
    "edits": [{"path": "pom.xml", "old": "<jvm>-Xmx512m</jvm>", "new": "<jvm>-Xmx2048m</jvm>"}],
    "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "raise -Xmx to at least 2048m."}],
    "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
}


def _auth_headers(token: str = TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _sign_webhook(body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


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


def _make_stub_app(
    monkeypatch,
    tmp_path,
    *,
    failures_by_id: dict[str, RawFailure] | None = None,
    real_files: dict[str, str] | None = None,
    t_match: float = 0.85,
    llm_calls_counter: list[int] | None = None,
    purge_interval_seconds: float = 3600.0,
):
    monkeypatch.setenv("AEGIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")

    db_path = str(tmp_path / "aegis.db")
    failures = failures_by_id or {
        "101": RawFailure(
            source="github_actions",
            project="acme/service",
            failure_id="101",
            log=LOG,
            repo="acme/service",
            commit_sha="sha101",
            step="test",
            status="failure",
            workflow_name="CI",
            workflow_id="11",
            job_names=("build",),
        )
    }
    files_map = real_files if real_files is not None else {"pom.xml": "<jvm>-Xmx512m</jvm>\n"}
    calls_tracker = llm_calls_counter if llm_calls_counter is not None else []

    class StubLLM:
        def __init__(self, deps_ref):
            self.deps_ref = deps_ref

        def investigate_step(self, log, chunks, notes):
            calls_tracker.append(1)
            if not notes:
                return {"tool": "read_file", "args": {"path": "pom.xml"}}
            return {"final": "pom.xml sets -Xmx512m"}

        def diagnose(self, log, chunks, notes, feedback):
            calls_tracker.append(1)
            return dict(GOOD_DX)

    def fetch_failure(source: str, repo: str, failure_id: str) -> RawFailure:
        return failures[failure_id]

    def fetch_real_files(repo: str, ref: str, paths: list[str]) -> dict[str, str]:
        return {p: files_map[p] for p in paths if p in files_map}

    def deps_factory(raw: RawFailure, conn):
        from eka_core.audit import append_audit

        gh = NS(
            prs=[],
            create_pr=lambda tenant, run_id, dx, attempt=0: (
                gh.prs.append(attempt)
                or {
                    "url": f"https://example.invalid/pr/{attempt}",
                    "branch": f"aegis/run-{run_id}-{attempt}",
                    "head_sha": f"pr-sha-{attempt}",
                }
            ),
        )
        d = NS(
            sanitize=lambda s: s,
            detect_injection=lambda s: [],
            retrieve=lambda t, l: [CHUNK],
            tools={"read_file": lambda path: files_map[path]},
            max_steps=2,
            llm_calls=0,
            max_llm_calls=6,
            t_match=t_match,
            t_partial=0.5,
            allowed_prefixes=None,
            github=gh,
            audit=lambda tenant, run_id, st, reason: append_audit(
                conn, tenant, "agent", st, f"run={run_id} {reason}".strip()
            ),
        )
        d.llm = StubLLM(d)
        return d

    app = create_app(
        db_path=db_path,
        fetch_failure=fetch_failure,
        fetch_real_files=fetch_real_files,
        deps_factory=deps_factory,
        purge_interval_seconds=purge_interval_seconds,
    )
    return app, db_path


def test_missing_api_token_refuses_to_start_and_wildcard_cors_rejected(monkeypatch, tmp_path):
    monkeypatch.delenv("AEGIS_API_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="AEGIS_API_TOKEN"):
        create_app(db_path=str(tmp_path / "x.db"))

    monkeypatch.setenv("AEGIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "*")
    with pytest.raises(ValueError, match="Wildcard"):
        create_app(db_path=str(tmp_path / "x.db"))


def test_auth_required_on_all_non_webhook_routes(monkeypatch, tmp_path):
    app, _ = _make_stub_app(monkeypatch, tmp_path)
    with TestClient(app) as client:
        assert client.post("/runs", json={"source": "github_actions", "repo": "acme/service", "failure_id": "101"}).status_code == 401
        assert client.get("/runs/nonexistent/events").status_code == 401
        assert client.post("/runs/nonexistent/resume", json={"approved": True}).status_code == 401
        assert client.get("/metrics").status_code == 401
        assert client.get("/metrics", headers=_auth_headers("wrong-token")).status_code == 401
        assert client.get("/metrics", headers=_auth_headers()).status_code == 200


def test_normal_log_ignored_and_makes_zero_llm_calls(monkeypatch, tmp_path):
    llm_calls = []
    app, _ = _make_stub_app(
        monkeypatch,
        tmp_path,
        failures_by_id={
            "pass-1": RawFailure(
                source="github_actions",
                project="acme/service",
                failure_id="pass-1",
                log="All tests passed",
                repo="acme/service",
                commit_sha="sha1",
                step="test",
                status="success",
            )
        },
        llm_calls_counter=llm_calls,
    )
    with TestClient(app) as client:
        resp = client.post(
            "/runs",
            json={"source": "github_actions", "repo": "acme/service", "failure_id": "pass-1"},
            headers=_auth_headers(),
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "ignored"
        assert llm_calls == []


def test_cache_hit_makes_zero_llm_calls(monkeypatch, tmp_path):
    llm_calls = []
    app, db_path = _make_stub_app(monkeypatch, tmp_path, llm_calls_counter=llm_calls)

    # Seed verified incident matching LOG + step="test"
    conn = init_store(db_path)
    fp = fingerprint(LOG, "test")
    save_incident(
        conn,
        fingerprint=fp,
        source="github_actions",
        project="acme/service",
        step="test",
        diagnosis={**GOOD_DX, "chunks": [CHUNK]},
        edits=GOOD_DX["edits"],
        llm_calls=3,
    )
    conn.close()

    with TestClient(app) as client:
        resp = client.post(
            "/runs",
            json={"source": "github_actions", "repo": "acme/service", "failure_id": "101"},
            headers=_auth_headers(),
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "CACHE_HIT"
        assert body["diagnosis"]["root_cause"] == "heap too small"
        assert llm_calls == []

        ev = client.get(f"/runs/{body['thread_id']}/events", headers=_auth_headers())
        assert ev.status_code == 200
        parsed = _parse_sse(ev.text)
        assert parsed == [("done", {"status": "CACHE_HIT", "diagnosis": body["diagnosis"]})]


def test_novel_run_streams_events_resumes_approval_double_resume_409_and_webhook_and_reconnect(monkeypatch, tmp_path):
    llm_calls = []
    app, _ = _make_stub_app(monkeypatch, tmp_path, t_match=0.85, llm_calls_counter=llm_calls)

    with TestClient(app) as client:
        # 1. Start NOVEL run (score=0.7 -> CONFIRM -> approval interrupt)
        r = client.post(
            "/runs",
            json={"source": "github_actions", "repo": "acme/service", "failure_id": "101"},
            headers=_auth_headers(),
        )
        assert r.status_code == 200
        tid = r.json()["thread_id"]

        # 2. Stream SSE events in expected order up to approval interrupt
        sse1 = client.get(f"/runs/{tid}/events", headers=_auth_headers())
        assert sse1.status_code == 200
        events1 = _parse_sse(sse1.text)
        node_names = [data["node"] for ev, data in events1 if ev == "node"]
        assert node_names == [
            "intake_guard",
            "retrieve",
            "gather_context",
            "investigate",
            "diagnose",
            "verify",
            "policy",
        ]
        assert events1[-1][0] == "interrupt"
        assert events1[-1][1]["kind"] == "approval"
        assert len(llm_calls) == 2

        # 3. Resume approval (body 'by' is ignored; actor comes from token)
        res_ok = client.post(
            f"/runs/{tid}/resume",
            json={"approved": True, "by": "spoofed@evil.com"},
            headers=_auth_headers(),
        )
        assert res_ok.status_code == 200
        assert res_ok.json()["by"].startswith("bearer:")
        assert "spoofed" not in res_ok.json()["by"]

        # 4. Double resume immediately returns 409
        res_dup = client.post(
            f"/runs/{tid}/resume",
            json={"approved": True},
            headers=_auth_headers(),
        )
        assert res_dup.status_code == 409

        # 5. Reconnect to SSE -> replays checkpoint history + approval/open_pr + await_ci interrupt
        sse2 = client.get(f"/runs/{tid}/events", headers=_auth_headers())
        events2 = _parse_sse(sse2.text)
        node_names2 = [data["node"] for ev, data in events2 if ev == "node"]
        assert node_names2 == [
            "intake_guard",
            "retrieve",
            "gather_context",
            "investigate",
            "diagnose",
            "verify",
            "policy",
            "approval",
            "open_pr",
        ]
        assert events2[-1][0] == "interrupt"
        assert events2[-1][1]["kind"] == "await_ci"
        branch = events2[-1][1]["payload"]["branch"]

        # Resume on await_ci via /resume must also return 409 (only approval is resumable via /resume)
        assert client.post(f"/runs/{tid}/resume", json={"approved": True}, headers=_auth_headers()).status_code == 409

        # 6. Bad webhook signature rejected
        bad_wh = client.post(
            "/webhooks/github",
            content=b'{"action":"completed"}',
            headers={"X-Hub-Signature-256": "sha256=bad", "X-GitHub-Event": "workflow_run"},
        )
        assert bad_wh.status_code == 401

        # 7. Valid workflow_run completed webhook resumes await_ci -> VERIFIED
        wh_payload = json.dumps(
            {
                "action": "completed",
                "repository": {"full_name": "acme/service"},
                "workflow_run": {
                    "id": 999,
                    "name": "CI",
                    "workflow_id": 11,
                    "head_branch": branch,
                    "head_sha": "pr-sha-0",
                    "conclusion": "success",
                    "jobs": [{"name": "build"}],
                },
            }
        ).encode("utf-8")
        good_wh = client.post(
            "/webhooks/github",
            content=wh_payload,
            headers={
                "X-Hub-Signature-256": _sign_webhook(wh_payload),
                "X-GitHub-Event": "workflow_run",
            },
        )
        assert good_wh.status_code == 200
        assert good_wh.json()["status"] == "resumed"

        # 8. Reconnect after completion replays full history + done VERIFIED
        sse3 = client.get(f"/runs/{tid}/events", headers=_auth_headers())
        events3 = _parse_sse(sse3.text)
        node_names3 = [data["node"] for ev, data in events3 if ev == "node"]
        assert node_names3 == [
            "intake_guard",
            "retrieve",
            "gather_context",
            "investigate",
            "diagnose",
            "verify",
            "policy",
            "approval",
            "open_pr",
            "await_ci",
            "finalize",
        ]
        assert events3[-1] == ("done", {"status": "VERIFIED"})

        # Completed run cannot be resumed -> 409
        assert client.post(f"/runs/{tid}/resume", json={"approved": True}, headers=_auth_headers()).status_code == 409


def test_metrics_match_sqlite_and_startup_purge(monkeypatch, tmp_path):
    app, db_path = _make_stub_app(monkeypatch, tmp_path)

    # Seed expired normal log (should be purged on app startup) and fresh normal log
    conn = init_store(db_path)
    t_old = datetime.now(timezone.utc) - timedelta(hours=30)
    save_normal_log(conn, "github_actions", "acme/service", "old-log", "ok", ttl_hours=24, now=t_old)
    save_normal_log(conn, "github_actions", "acme/service", "fresh-log", "ok", ttl_hours=24)

    fp = fingerprint(LOG, "test")
    save_incident(
        conn,
        fingerprint=fp,
        source="github_actions",
        project="acme/service",
        step="test",
        diagnosis={**GOOD_DX, "chunks": [CHUNK]},
        edits=GOOD_DX["edits"],
        llm_calls=3,
    )
    conn.close()

    with TestClient(app) as client:
        # Trigger 1 CACHE_HIT run
        r_hit = client.post(
            "/runs",
            json={"source": "github_actions", "repo": "acme/service", "failure_id": "101"},
            headers=_auth_headers(),
        )
        assert r_hit.json()["status"] == "CACHE_HIT"

        metrics = client.get("/metrics", headers=_auth_headers()).json()
        assert metrics["runs_by_status"] == {"CACHE_HIT": 1}
        assert metrics["cache_hits"] == 1
        assert metrics["llm_calls_used"] == 0
        assert metrics["llm_calls_saved"] == 3
        assert metrics["normal_logs_purged"] == 1


def test_redacted_log_contract_and_grounding_match(monkeypatch, tmp_path):
    secret = "ghp_secretTokenValue1234567890"
    raw_log = f"ERROR: auth failed near token {secret} during check"
    expected_redacted = "ERROR: auth failed near token [REDACTED_GH_TOKEN] during check"

    seen_llm_logs: list[str] = []
    monkeypatch.setenv("AEGIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")

    class CaptureLLM:
        def investigate_step(self, log, chunks, notes):
            return {"final": "ok"} if notes else {"tool": "read_file", "args": {"path": "pom.xml"}}

        def diagnose(self, log, chunks, notes, feedback):
            seen_llm_logs.append(log)
            return {
                "root_cause": "auth token mismatch",
                "edits": [{"path": "pom.xml", "old": "<jvm>-Xmx512m</jvm>", "new": "<jvm>-Xmx2048m</jvm>"}],
                "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "raise -Xmx to at least 2048m."}],
                "log_evidence": [{"quote": expected_redacted}],
            }

    def fetch_failure(source, repo, failure_id):
        return RawFailure(
            source=source,
            project=repo,
            failure_id=failure_id,
            log=raw_log,
            repo=repo,
            commit_sha="sha1",
            step="test",
            status="failure",
        )

    def deps_factory(raw, conn):
        return NS(
            sanitize=lambda s: s,
            detect_injection=lambda _s: [],
            retrieve=lambda _t, _l: [CHUNK],
            llm=CaptureLLM(),
            tools={"read_file": lambda path: "<jvm>-Xmx512m</jvm>\n"},
            max_steps=2,
            llm_calls=0,
            max_llm_calls=6,
            t_match=0.85,
            t_partial=0.5,
            allowed_prefixes=None,
            github=NS(create_pr=lambda *a, **k: {"url": "", "branch": "aegis/run-1"}),
            audit=lambda *_a: None,
        )

    app = create_app(
        db_path=str(tmp_path / "redacted.db"),
        fetch_failure=fetch_failure,
        deps_factory=deps_factory,
    )
    with TestClient(app) as client:
        r = client.post(
            "/runs",
            json={"source": "github_actions", "repo": "acme/service", "failure_id": "red-1"},
            headers=_auth_headers(),
        )
        tid = r.json()["thread_id"]
        events = _parse_sse(client.get(f"/runs/{tid}/events", headers=_auth_headers()).text)

        assert seen_llm_logs == [expected_redacted]
        assert secret not in seen_llm_logs[0]
        verify_events = [data for ev, data in events if ev == "node" and data["node"] == "verify"]
        assert verify_events and verify_events[0]["kind"] == "ok"


def test_audit_endpoint_chains_state_changes_and_exposes_head_hash(monkeypatch, tmp_path):
    app, db_path = _make_stub_app(monkeypatch, tmp_path, t_match=0.85)
    with TestClient(app) as client:
        assert client.get("/runs/missing/audit").status_code == 401

        r = client.post(
            "/runs",
            json={"source": "github_actions", "repo": "acme/service", "failure_id": "101"},
            headers=_auth_headers(),
        )
        tid = r.json()["thread_id"]
        _ = client.get(f"/runs/{tid}/events", headers=_auth_headers())

        client.post(f"/runs/{tid}/resume", json={"approved": True}, headers=_auth_headers())
        events2 = _parse_sse(client.get(f"/runs/{tid}/events", headers=_auth_headers()).text)
        branch = events2[-1][1]["payload"]["branch"]

        wh_body = json.dumps(
            {
                "action": "completed",
                "repository": {"full_name": "acme/service"},
                "workflow_run": {
                    "id": 999,
                    "name": "CI",
                    "workflow_id": 11,
                    "head_branch": branch,
                    "head_sha": "pr-sha-0",
                    "conclusion": "success",
                    "jobs": [{"name": "build"}],
                },
            }
        ).encode("utf-8")
        client.post(
            "/webhooks/github",
            content=wh_body,
            headers={"X-Hub-Signature-256": _sign_webhook(wh_body), "X-GitHub-Event": "workflow_run"},
        )
        _ = client.get(f"/runs/{tid}/events", headers=_auth_headers())

        audit_resp = client.get(f"/runs/{tid}/audit", headers=_auth_headers())
        assert audit_resp.status_code == 200
        audit_data = audit_resp.json()
        assert audit_data["valid"] is True
        assert audit_data["broken"] == []
        actions = [e["action"] for e in audit_data["entries"]]
        for expected_action in (
            "TRIAGE_NOVEL",
            "DIAGNOSE",
            "VERIFY_PASS",
            "POLICY_CONFIRM",
            "APPROVAL_RESUMED",
            "APPROVAL_APPROVED",
            "WEBHOOK_RESUMED",
            "VERIFIED",
        ):
            assert expected_action in actions

        run_obj = client.get(f"/runs/{tid}", headers=_auth_headers()).json()
        assert run_obj["audit_head"] == audit_data["head_hash"]
        assert run_obj["audit_head"] == audit_data["entries"][-1]["hash"]

        # Tampering an audit row breaks chain verification
        conn = init_store(db_path)
        conn.execute("UPDATE audit_log SET detail = 'TAMPERED' WHERE id = ?", (audit_data["entries"][0]["id"],))
        conn.commit()
        conn.close()
        tampered = client.get(f"/runs/{tid}/audit", headers=_auth_headers()).json()
        assert tampered["valid"] is False
        assert audit_data["entries"][0]["id"] in tampered["broken"]


def test_background_poller_feeds_triage_and_deduplicates_failure_ids(monkeypatch, tmp_path):
    monkeypatch.setenv("AEGIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")
    monkeypatch.setenv("AEGIS_POLL_REPOS", "acme/service")

    poll_batches = [
        [
            RawFailure(
                source="github_actions",
                project="acme/service",
                failure_id="poll-1",
                log="All green",
                repo="acme/service",
                commit_sha="sha1",
                step="test",
                status="success",
            ),
            RawFailure(
                source="github_actions",
                project="acme/service",
                failure_id="poll-2",
                log=LOG,
                repo="acme/service",
                commit_sha="sha2",
                step="test",
                status="failure",
            ),
        ],
        [
            RawFailure(
                source="github_actions",
                project="acme/service",
                failure_id="poll-2",
                log=LOG,
                repo="acme/service",
                commit_sha="sha2",
                step="test",
                status="failure",
            ),
        ],
    ]
    batch_idx = {"i": 0}

    class StubAdapter:
        def fetch_failures(self, since=None):
            idx = batch_idx["i"]
            if idx < len(poll_batches):
                batch_idx["i"] += 1
                return poll_batches[idx]
            return []

    class StubLLM:
        def investigate_step(self, log, chunks, notes):
            return {"final": "ok"} if notes else {"tool": "read_file", "args": {"path": "pom.xml"}}

        def diagnose(self, log, chunks, notes, feedback):
            return dict(GOOD_DX)

    def deps_factory(raw, conn):
        return NS(
            sanitize=lambda s: s,
            detect_injection=lambda _s: [],
            retrieve=lambda _t, _l: [CHUNK],
            llm=StubLLM(),
            tools={"read_file": lambda path: "<jvm>-Xmx512m</jvm>\n"},
            max_steps=2,
            llm_calls=0,
            max_llm_calls=6,
            t_match=0.85,
            t_partial=0.5,
            allowed_prefixes=None,
            github=NS(create_pr=lambda *a, **k: {"url": "", "branch": "aegis/run-poll"}),
            audit=lambda *_a: None,
        )

    app = create_app(
        db_path=str(tmp_path / "poll.db"),
        adapter_factory=lambda _repo: StubAdapter(),
        deps_factory=deps_factory,
        poll_interval_seconds=0.05,
    )
    with TestClient(app) as client:
        for _ in range(20):
            if batch_idx["i"] >= 2:
                break
            time.sleep(0.05)
        time.sleep(0.05)

        metrics = client.get("/metrics", headers=_auth_headers()).json()
        total_runs = sum(metrics["runs_by_status"].values())
        assert total_runs == 1  # poll-1 ignored (normal), poll-2 deduplicated across 2 batches


def test_health_and_empty_runbook_dir_warning(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("AEGIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("LLM_MODE", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("AEGIS_ALLOW_WRITE", raising=False)
    monkeypatch.delenv("AEGIS_WRITE_REPOS", raising=False)

    empty_dir = tmp_path / "empty_runbooks"
    empty_dir.mkdir()
    app = create_app(db_path=str(tmp_path / "h1.db"), runbooks_dir=empty_dir)
    with caplog.at_level(logging.WARNING):
        with TestClient(app) as client:
            h = client.get("/health")
            assert h.status_code == 200
            data = h.json()
            assert data == {
                "status": "ok",
                "retrieval_backend": "in-memory",
                "chunk_count": 0,
                "llm_mode": "replay",
                "model_configured": False,
                "write_enabled": False,
            }
    assert any(rec.levelno == logging.WARNING and "chunk_count=0" in rec.message for rec in caplog.records)

    rb_dir = tmp_path / "runbooks"
    rb_dir.mkdir()
    (rb_dir / "jvm.md").write_text("# Heap\nRaise -Xmx to at least 2048m.\n", encoding="utf-8")
    monkeypatch.setenv("LLM_MODEL", "llama-3.3-70b-versatile")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_never_exposed_in_health")
    app2 = create_app(db_path=str(tmp_path / "h2.db"), runbooks_dir=rb_dir)
    with TestClient(app2) as client2:
        h2 = client2.get("/health").json()
        assert h2["chunk_count"] == 1
        assert h2["llm_mode"] == "live"
        assert h2["model_configured"] is True
        assert "gsk_never_exposed_in_health" not in json.dumps(h2)


def test_compacted_log_contract_and_llm_unavailable_allows_retry_and_not_blocked(monkeypatch, tmp_path):
    monkeypatch.setenv("AEGIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")
    monkeypatch.setenv("LLM_MODEL", "primary-m")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "fallback-m")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_key")

    long_lines = [f"info line {i}" for i in range(120)]
    long_lines[50] = "ERROR: java.lang.OutOfMemoryError: Java heap space"
    full_log = "\n".join(long_lines)
    expected_compacted = compact_log(full_log)

    seen_llm_logs = []
    mode_flag = {"fail": True}

    def transport_handler(request: httpx.Request) -> httpx.Response:
        if mode_flag["fail"]:
            return httpx.Response(
                429,
                headers={"retry-after": "1", "x-ratelimit-remaining-requests": "0"},
                text="rate limit",
            )
        body = json.loads(request.content.decode("utf-8"))
        user_msg = body["messages"][1]["content"]
        # Capture the exact log inside <UNTRUSTED_CI_LOG>...</UNTRUSTED_CI_LOG>
        start = user_msg.index("<UNTRUSTED_CI_LOG>\n") + len("<UNTRUSTED_CI_LOG>\n")
        end = user_msg.index("\n</UNTRUSTED_CI_LOG>")
        seen_llm_logs.append(user_msg[start:end])
        if len(seen_llm_logs) == 1:
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"final": "ok"})}}]})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "root_cause": "heap too small",
                                    "edits": [],
                                    "citations": [
                                        {"chunk_id": "runbook:jvm.md#1", "quote": "raise -Xmx to at least 2048m."}
                                    ],
                                    "log_evidence": [
                                        {"quote": "ERROR: java.lang.OutOfMemoryError: Java heap space"}
                                    ],
                                }
                            )
                        }
                    }
                ]
            },
        )

    from eka_core.llm import GroqLLM

    def fetch_failure(source, repo, failure_id):
        return RawFailure(
            source=source,
            project=repo,
            failure_id=failure_id,
            log=full_log,
            repo=repo,
            commit_sha="sha1",
            step="test",
            status="failure",
        )

    def deps_factory(raw, conn):
        d = NS(
            sanitize=lambda s: s,
            detect_injection=lambda _s: [],
            retrieve=lambda _t, _l: [CHUNK],
            tools={"read_file": lambda path: "<jvm>-Xmx512m</jvm>"},
            max_steps=2,
            llm_calls=0,
            max_llm_calls=6,
            t_match=0.85,
            t_partial=0.5,
            allowed_prefixes=None,
            github=NS(create_pr=lambda *a, **k: {"url": "", "branch": "b"}),
            audit=lambda *_a: None,
        )
        d.llm = GroqLLM(
            mode="live",
            budget_deps=d,
            http_client=httpx.Client(transport=httpx.MockTransport(transport_handler)),
            sleep_fn=lambda _s: None,
        )
        return d

    db_path = str(tmp_path / "unavail.db")
    app = create_app(
        db_path=db_path,
        fetch_failure=fetch_failure,
        deps_factory=deps_factory,
    )
    with TestClient(app) as client:
        # 1. Both primary and fallback 429 -> LLM_UNAVAILABLE, not BLOCKED, no incident created
        r1 = client.post(
            "/runs",
            json={"source": "github_actions", "repo": "acme/service", "failure_id": "f-429"},
            headers=_auth_headers(),
        )
        tid1 = r1.json()["thread_id"]
        ev1 = _parse_sse(client.get(f"/runs/{tid1}/events", headers=_auth_headers()).text)
        assert ev1[-1] == ("done", {"status": "LLM_UNAVAILABLE"})

        m1 = client.get("/metrics", headers=_auth_headers()).json()
        assert m1["llm_unavailable_runs"] == 1
        assert m1["runs_by_status"].get("BLOCKED", 0) == 0
        assert m1["runs_by_status"].get("LLM_UNAVAILABLE") == 1

        conn = init_store(db_path)
        assert conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 0
        stored_full = conn.execute("SELECT redacted_log FROM failures WHERE failure_id = 'f-429'").fetchone()[0]
        assert stored_full == full_log  # full redacted log preserved in DB
        conn.close()

        # 2. Provider recovers -> new POST /runs for the SAME failure_id is allowed and uses compacted log
        mode_flag["fail"] = False
        r2 = client.post(
            "/runs",
            json={"source": "github_actions", "repo": "acme/service", "failure_id": "f-429"},
            headers=_auth_headers(),
        )
        tid2 = r2.json()["thread_id"]
        ev2 = _parse_sse(client.get(f"/runs/{tid2}/events", headers=_auth_headers()).text)
        assert ev2[-1] == ("done", {"status": "ESCALATED"})
        assert seen_llm_logs == [expected_compacted, expected_compacted]


def test_sqlite_saver_concurrent_update_run_and_audit_no_operational_error(tmp_path):
    import threading

    db_file = str(tmp_path / "test.db")
    conn = init_store(db_file)
    saver = SqliteSaver(conn)
    graph = build_graph(saver)
    tid = "concurrent-tx-thread"
    create_run_record(
        conn,
        thread_id=tid,
        source="github_actions",
        repo="acme/service",
        failure_id="tx-1",
        status="RUNNING",
    )

    class StubLLM:
        def investigate_step(self, log, chunks, notes):
            return {"final": "ok"} if notes else {"tool": "read_file", "args": {"path": "pom.xml"}}

        def diagnose(self, log, chunks, notes, feedback):
            return dict(GOOD_DX)

    deps = NS(
        sanitize=lambda s: s,
        detect_injection=lambda _s: [],
        retrieve=lambda _t, _l: [CHUNK],
        llm=StubLLM(),
        tools={"read_file": lambda path: "<jvm>-Xmx512m</jvm>"},
        max_steps=2,
        llm_calls=0,
        max_llm_calls=6,
        t_match=0.6,
        t_partial=0.5,
        allowed_prefixes=None,
        github=NS(create_pr=lambda *a, **k: {"url": "", "branch": "b"}),
        audit=lambda tenant, run_id, st, reason: append_audit(conn, tenant, "agent", st, f"thread={tid}"),
    )
    errors = []

    def writer_worker():
        try:
            for i in range(25):
                update_run_record(conn, tid, llm_calls=i)
                append_audit(conn, "acme/service", "worker", f"TICK_{i}", f"thread={tid}")
        except Exception as exc:
            errors.append(exc)

    t = threading.Thread(target=writer_worker)
    t.start()
    cfg = {"configurable": {"thread_id": tid, "deps": deps}}
    for _update in graph.stream(
        {"run_id": "tx-1", "tenant": "acme/service", "raw_log": LOG},
        cfg,
        stream_mode="updates",
    ):
        update_run_record(conn, tid, status="STREAMING")
        append_audit(conn, "acme/service", "stream", "UPDATE", f"thread={tid}")
    t.join()

    # Also verify savepoint path when caller already holds an open transaction on conn
    conn.execute("BEGIN")
    assert conn.in_transaction
    update_run_record(conn, tid, status="AWAITING_CI")
    append_audit(conn, "acme/service", "outer", "SAVEPOINT_OK", f"thread={tid}")
    conn.commit()

    assert errors == []
    valid, broken = verify_audit_chain(conn)
    assert valid is True and broken == []
    close_store(conn)


def test_await_ci_ignores_wrong_sha_workflow_and_missing_jobs(monkeypatch, tmp_path):
    app, _db = _make_stub_app(monkeypatch, tmp_path, t_match=0.85)
    with TestClient(app) as client:
        r = client.post(
            "/runs",
            json={"source": "github_actions", "repo": "acme/service", "failure_id": "101"},
            headers=_auth_headers(),
        )
        tid = r.json()["thread_id"]
        _ = client.get(f"/runs/{tid}/events", headers=_auth_headers())
        client.post(f"/runs/{tid}/resume", json={"approved": True}, headers=_auth_headers())
        events = _parse_sse(client.get(f"/runs/{tid}/events", headers=_auth_headers()).text)
        branch = events[-1][1]["payload"]["branch"]

        def post_wh(run_fields):
            payload = json.dumps(
                {
                    "action": "completed",
                    "repository": {"full_name": "acme/service"},
                    "workflow_run": {"id": 900, "head_branch": branch, "conclusion": "success", **run_fields},
                }
            ).encode("utf-8")
            return client.post(
                "/webhooks/github",
                content=payload,
                headers={"X-Hub-Signature-256": _sign_webhook(payload), "X-GitHub-Event": "workflow_run"},
            )

        # 1. Wrong head_sha -> ignored
        resp_sha = post_wh({"head_sha": "wrong-sha", "name": "CI", "workflow_id": 11, "jobs": [{"name": "build"}]})
        assert resp_sha.status_code == 200
        assert resp_sha.json()["status"] == "ignored"
        assert client.get(f"/runs/{tid}", headers=_auth_headers()).json()["status"] == "AWAITING_CI"

        # 2. Wrong workflow -> ignored
        resp_wf = post_wh({"head_sha": "pr-sha-0", "name": "Lint", "workflow_id": 99, "jobs": [{"name": "build"}]})
        assert resp_wf.status_code == 200
        assert resp_wf.json()["status"] == "ignored"
        assert client.get(f"/runs/{tid}", headers=_auth_headers()).json()["status"] == "AWAITING_CI"

        # 3. Missing required original job -> ignored
        resp_jobs = post_wh({"head_sha": "pr-sha-0", "name": "CI", "workflow_id": 11, "jobs": [{"name": "docs"}]})
        assert resp_jobs.status_code == 200
        assert resp_jobs.json()["status"] == "ignored"
        assert client.get(f"/runs/{tid}", headers=_auth_headers()).json()["status"] == "AWAITING_CI"

        # 4. Matching head_sha, workflow, and job -> VERIFIED
        resp_ok = post_wh({"head_sha": "pr-sha-0", "name": "CI", "workflow_id": 11, "jobs": [{"name": "build"}, {"name": "extra"}]})
        assert resp_ok.status_code == 200
        assert resp_ok.json()["status"] == "resumed"
        events_done = _parse_sse(client.get(f"/runs/{tid}/events", headers=_auth_headers()).text)
        assert events_done[-1] == ("done", {"status": "VERIFIED"})
        assert client.get(f"/runs/{tid}", headers=_auth_headers()).json()["status"] == "VERIFIED"


def test_await_ci_failure_redacts_log_retries_once_and_escalates_on_second_failure(monkeypatch, tmp_path):
    import httpx
    from eka_core.tools import GitHubReadTools

    monkeypatch.setenv("AEGIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("AEGIS_AUTO_ALLOW", "1")

    seen_diagnose_inputs: list[dict] = []
    secret = "ghp_ciSecretToken9876543210"

    def transport_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/acme/service/actions/runs/7001/jobs":
            return httpx.Response(200, json={"jobs": [{"id": 8801, "name": "build", "conclusion": "failure"}]})
        if path == "/repos/acme/service/actions/jobs/8801/logs":
            return httpx.Response(200, text=f"CI failed with token {secret} at step verify")
        if path == "/repos/acme/service/actions/runs/7002/jobs":
            return httpx.Response(200, json={"jobs": [{"id": 8802, "name": "build", "conclusion": "failure"}]})
        if path == "/repos/acme/service/actions/jobs/8802/logs":
            return httpx.Response(200, text=f"Second CI failure with token {secret}")
        return httpx.Response(404, json={"message": "not found"})

    gh_read = GitHubReadTools(
        http_client=httpx.Client(transport=httpx.MockTransport(transport_handler), base_url="https://api.github.com")
    )

    class RetryLLM:
        def investigate_step(self, log, chunks, notes):
            return {"final": "ok"} if notes else {"tool": "read_file", "args": {"path": "pom.xml"}}

        def diagnose(self, log, chunks, notes, feedback):
            seen_diagnose_inputs.append({"log": log, "feedback": feedback})
            if not feedback:
                return dict(GOOD_DX)
            return {
                "root_cause": "follow-up heap fix",
                "edits": [{"path": "pom.xml", "old": "<jvm>-Xmx512m</jvm>", "new": "<jvm>-Xmx4096m</jvm>"}],
                "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "raise -Xmx to at least 2048m."}],
                "log_evidence": [{"quote": "java.lang.OutOfMemoryError: Java heap space"}],
            }

    def fetch_failure(source, repo, failure_id):
        return RawFailure(
            source=source,
            project=repo,
            failure_id=failure_id,
            log=LOG,
            repo=repo,
            commit_sha="sha-retry",
            step="test",
            status="failure",
            workflow_name="CI",
            workflow_id="11",
            job_names=("build",),
        )

    def deps_factory(raw, conn):
        from eka_core.audit import append_audit

        gh = NS(
            prs=[],
            create_pr=lambda tenant, run_id, dx, attempt=0: (
                gh.prs.append(attempt)
                or {
                    "url": f"https://example.invalid/pr/{attempt}",
                    "branch": f"aegis/fix-retry-{attempt}",
                    "head_sha": f"retry-sha-{attempt}",
                }
            ),
        )
        return NS(
            sanitize=lambda s: s,
            detect_injection=lambda _s: [],
            retrieve=lambda _t, _l: [CHUNK],
            llm=RetryLLM(),
            tools={"read_file": lambda path: "<jvm>-Xmx512m</jvm>\n"},
            max_steps=2,
            llm_calls=0,
            max_llm_calls=6,
            t_match=0.6,
            t_partial=0.5,
            allowed_prefixes=None,
            github=gh,
            audit=lambda tenant, run_id, st, reason: append_audit(conn, tenant, "agent", st, f"run={run_id} {reason}".strip()),
        )

    app = create_app(
        db_path=str(tmp_path / "retry.db"),
        fetch_failure=fetch_failure,
        fetch_real_files=lambda repo, ref, paths: {"pom.xml": "<jvm>-Xmx512m</jvm>\n"},
        deps_factory=deps_factory,
        github_read_tools=gh_read,
    )
    with TestClient(app) as client:
        r = client.post(
            "/runs",
            json={"source": "github_actions", "repo": "acme/service", "failure_id": "retry-1"},
            headers=_auth_headers(),
        )
        tid = r.json()["thread_id"]
        events1 = _parse_sse(client.get(f"/runs/{tid}/events", headers=_auth_headers()).text)
        assert events1[-1][0] == "interrupt"
        assert events1[-1][1]["kind"] == "await_ci"
        branch0 = events1[-1][1]["payload"]["branch"]

        # First CI failure (no log in webhook payload -> fetched via github_read_tools + redacted)
        wh1 = json.dumps(
            {
                "action": "completed",
                "repository": {"full_name": "acme/service"},
                "workflow_run": {
                    "id": 7001,
                    "name": "CI",
                    "workflow_id": 11,
                    "head_branch": branch0,
                    "head_sha": "retry-sha-0",
                    "conclusion": "failure",
                },
            }
        ).encode("utf-8")
        res1 = client.post(
            "/webhooks/github",
            content=wh1,
            headers={"X-Hub-Signature-256": _sign_webhook(wh1), "X-GitHub-Event": "workflow_run"},
        )
        assert res1.status_code == 200
        assert res1.json()["status"] == "resumed"

        events2 = _parse_sse(client.get(f"/runs/{tid}/events", headers=_auth_headers()).text)
        assert events2[-1][0] == "interrupt"
        assert events2[-1][1]["kind"] == "await_ci"
        branch1 = events2[-1][1]["payload"]["branch"]
        assert branch1 != branch0
        assert len(seen_diagnose_inputs) == 2
        feedback = seen_diagnose_inputs[1]["feedback"]
        assert "CI failed on your patch. Log tail:" in feedback
        assert "[REDACTED_GH_TOKEN]" in feedback
        assert secret not in feedback

        # Second CI failure -> ESCALATED_CI_FAILED
        wh2 = json.dumps(
            {
                "action": "completed",
                "repository": {"full_name": "acme/service"},
                "workflow_run": {
                    "id": 7002,
                    "name": "CI",
                    "workflow_id": 11,
                    "head_branch": branch1,
                    "head_sha": "retry-sha-1",
                    "conclusion": "failure",
                },
            }
        ).encode("utf-8")
        res2 = client.post(
            "/webhooks/github",
            content=wh2,
            headers={"X-Hub-Signature-256": _sign_webhook(wh2), "X-GitHub-Event": "workflow_run"},
        )
        assert res2.status_code == 200
        assert res2.json()["status"] == "resumed"

        events3 = _parse_sse(client.get(f"/runs/{tid}/events", headers=_auth_headers()).text)
        assert events3[-1] == ("done", {"status": "ESCALATED_CI_FAILED"})
        assert client.get(f"/runs/{tid}", headers=_auth_headers()).json()["status"] == "ESCALATED_CI_FAILED"


def test_ci_polling_fallback_resumes_await_ci_without_webhook(monkeypatch, tmp_path):
    import httpx
    from eka_core.tools import GitHubReadTools

    monkeypatch.setenv("AEGIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")
    monkeypatch.setenv("AEGIS_AUTO_ALLOW", "1")

    poll_state = {"ready": False, "branch": "", "head_sha": ""}

    def transport_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/acme/service/actions/runs":
            if not poll_state["ready"]:
                return httpx.Response(200, json={"workflow_runs": []})
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {
                            "id": 8080,
                            "name": "CI",
                            "workflow_id": 11,
                            "status": "completed",
                            "conclusion": "success",
                            "head_branch": poll_state["branch"],
                            "head_sha": poll_state["head_sha"],
                        }
                    ]
                },
            )
        if path == "/repos/acme/service/actions/runs/8080/jobs":
            return httpx.Response(200, json={"jobs": [{"id": 91, "name": "build", "conclusion": "success"}]})
        return httpx.Response(404, json={"message": "not found"})

    gh_read = GitHubReadTools(
        http_client=httpx.Client(transport=httpx.MockTransport(transport_handler), base_url="https://api.github.com")
    )

    def fetch_failure(source, repo, failure_id):
        return RawFailure(
            source=source,
            project=repo,
            failure_id=failure_id,
            log=LOG,
            repo=repo,
            commit_sha="sha-poll",
            step="test",
            status="failure",
            workflow_name="CI",
            workflow_id="11",
            job_names=("build",),
        )

    class StubLLM:
        def investigate_step(self, log, chunks, notes):
            return {"final": "ok"} if notes else {"tool": "read_file", "args": {"path": "pom.xml"}}

        def diagnose(self, log, chunks, notes, feedback):
            return dict(GOOD_DX)

    def deps_factory(raw, conn):
        from eka_core.audit import append_audit

        return NS(
            sanitize=lambda s: s,
            detect_injection=lambda _s: [],
            retrieve=lambda _t, _l: [CHUNK],
            llm=StubLLM(),
            tools={"read_file": lambda path: "<jvm>-Xmx512m</jvm>\n"},
            max_steps=2,
            llm_calls=0,
            max_llm_calls=6,
            t_match=0.6,
            t_partial=0.5,
            allowed_prefixes=None,
            github=NS(
                create_pr=lambda tenant, run_id, dx, attempt=0: {
                    "url": "https://example.invalid/pr/poll",
                    "branch": f"aegis/fix-poll-{attempt}",
                    "head_sha": f"poll-sha-{attempt}",
                }
            ),
            audit=lambda tenant, run_id, st, reason: append_audit(conn, tenant, "agent", st, f"run={run_id} {reason}".strip()),
        )

    app = create_app(
        db_path=str(tmp_path / "poll_ci.db"),
        fetch_failure=fetch_failure,
        fetch_real_files=lambda repo, ref, paths: {"pom.xml": "<jvm>-Xmx512m</jvm>\n"},
        deps_factory=deps_factory,
        github_read_tools=gh_read,
    )
    with TestClient(app) as client:
        r = client.post(
            "/runs",
            json={"source": "github_actions", "repo": "acme/service", "failure_id": "poll-ci-1"},
            headers=_auth_headers(),
        )
        tid = r.json()["thread_id"]
        events1 = _parse_sse(client.get(f"/runs/{tid}/events", headers=_auth_headers()).text)
        assert events1[-1][0] == "interrupt"
        assert events1[-1][1]["kind"] == "await_ci"
        run_obj = client.get(f"/runs/{tid}", headers=_auth_headers()).json()
        poll_state["branch"] = run_obj["pr_branch"]
        poll_state["head_sha"] = run_obj["pr_head_sha"]

        assert app.state.poll_ci_once() == 0
        assert client.get(f"/runs/{tid}", headers=_auth_headers()).json()["status"] == "AWAITING_CI"

        poll_state["ready"] = True
        assert app.state.poll_ci_once() == 1
        events2 = _parse_sse(client.get(f"/runs/{tid}/events", headers=_auth_headers()).text)
        assert events2[-1] == ("done", {"status": "VERIFIED"})
        assert client.get(f"/runs/{tid}", headers=_auth_headers()).json()["status"] == "VERIFIED"
        audit_actions = [e["action"] for e in client.get(f"/runs/{tid}/audit", headers=_auth_headers()).json()["entries"]]
        assert "CI_RESUMED" in audit_actions


def test_separate_checkpoint_db_wal_and_concurrent_runs(monkeypatch, tmp_path):
    cp_db = tmp_path / "custom_cp.db"
    store_db = tmp_path / "main_store.db"
    monkeypatch.setenv("AEGIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")
    monkeypatch.setenv("AEGIS_CHECKPOINT_DB", str(cp_db))

    failures = {
        f"conc-{i}": RawFailure(
            source="github_actions",
            project="acme/service",
            failure_id=f"conc-{i}",
            log=LOG,
            repo="acme/service",
            commit_sha=f"sha-{i}",
            step="test",
            status="failure",
        )
        for i in (1, 2)
    }

    class SlowStubLLM:
        def investigate_step(self, log, chunks, notes):
            time.sleep(0.02)
            return {"tool": "read_file", "args": {"path": "pom.xml"}}

        def diagnose(self, log, chunks, notes, feedback):
            time.sleep(0.02)
            return dict(GOOD_DX)

    def deps_factory(raw, conn):
        from eka_core.audit import append_audit

        return NS(
            sanitize=lambda s: s,
            detect_injection=lambda _s: [],
            retrieve=lambda _t, _l: [CHUNK],
            llm=SlowStubLLM(),
            tools={"read_file": lambda path: "<jvm>-Xmx512m</jvm>\n"},
            max_steps=1,
            llm_calls=0,
            max_llm_calls=6,
            t_match=1.01,
            t_partial=0.0,
            allowed_prefixes=None,
            github=NS(create_pr=lambda *a, **k: {"url": "u", "branch": "b"}),
            audit=lambda tenant, run_id, st, reason: append_audit(conn, tenant, "agent", st, f"run={run_id} {reason}"),
        )

    app = create_app(
        db_path=str(store_db),
        fetch_failure=lambda _s, _r, fid: failures[fid],
        deps_factory=deps_factory,
    )
    with TestClient(app) as client:
        assert cp_db.exists()
        assert store_db.exists()
        assert app.state.conn is not app.state.audit_conn
        assert app.state.conn is not app.state.checkpoint_conn
        assert app.state.audit_conn is not app.state.checkpoint_conn

        for c in (app.state.conn, app.state.audit_conn, app.state.checkpoint_conn):
            mode = c.execute("PRAGMA journal_mode;").fetchone()[0]
            busy = c.execute("PRAGMA busy_timeout;").fetchone()[0]
            assert str(mode).lower() == "wal"
            assert int(busy) == 5000

        # Start both runs together concurrently before waiting on either
        r1 = client.post("/runs", json={"source": "github_actions", "repo": "acme/service", "failure_id": "conc-1"}, headers=_auth_headers())
        r2 = client.post("/runs", json={"source": "github_actions", "repo": "acme/service", "failure_id": "conc-2"}, headers=_auth_headers())
        assert r1.status_code == 200 and r2.status_code == 200
        t1, t2 = r1.json()["thread_id"], r2.json()["thread_id"]

        ev1 = _parse_sse(client.get(f"/runs/{t1}/events", headers=_auth_headers()).text)
        ev2 = _parse_sse(client.get(f"/runs/{t2}/events", headers=_auth_headers()).text)
        assert ev1[-1][0] == "interrupt" and ev1[-1][1]["kind"] == "approval"
        assert ev2[-1][0] == "interrupt" and ev2[-1][1]["kind"] == "approval"

        valid, broken = verify_audit_chain(app.state.audit_conn)
        assert valid is True and broken == []


def test_unexpected_run_exception_records_failed_class_name_only_and_done_event(monkeypatch, tmp_path):
    monkeypatch.setenv("AEGIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")
    secret_msg = "secret-internal-message-never-in-audit-xyz"

    class BoomError(RuntimeError):
        pass

    def exploding_deps_factory(raw, conn):
        raise BoomError(secret_msg)

    app = create_app(
        db_path=str(tmp_path / "boom.db"),
        fetch_failure=lambda s, r, fid: RawFailure(
            source=s,
            project=r,
            failure_id=fid,
            log=LOG,
            repo=r,
            commit_sha="sha1",
            step="test",
            status="failure",
        ),
        deps_factory=exploding_deps_factory,
    )
    with TestClient(app) as client:
        r = client.post(
            "/runs",
            json={"source": "github_actions", "repo": "acme/service", "failure_id": "boom-1"},
            headers=_auth_headers(),
        )
        assert r.status_code == 200
        tid = r.json()["thread_id"]

        events = _parse_sse(client.get(f"/runs/{tid}/events", headers=_auth_headers()).text)
        assert events[-1][0] == "done"
        assert events[-1][1]["status"] == "FAILED"

        run_obj = client.get(f"/runs/{tid}", headers=_auth_headers()).json()
        assert run_obj["status"] == "FAILED"

        audit_resp = client.get(f"/runs/{tid}/audit", headers=_auth_headers()).json()
        assert audit_resp["valid"] is True
        failed_entries = [e for e in audit_resp["entries"] if e["action"] == "RUN_FAILED"]
        assert len(failed_entries) == 1
        assert "BoomError" in failed_entries[0]["detail"]
        assert secret_msg not in failed_entries[0]["detail"]


def test_default_policy_thresholds_never_auto_open_pr(monkeypatch, tmp_path):
    monkeypatch.setenv("AEGIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")
    monkeypatch.setenv("LLM_MODEL", "llama-3.3-70b-versatile")
    monkeypatch.setenv("LLM_MODE", "replay")
    monkeypatch.delenv("AEGIS_AUTO_ALLOW", raising=False)
    monkeypatch.delenv("T_MATCH", raising=False)
    monkeypatch.delenv("T_PARTIAL", raising=False)
    monkeypatch.delenv("AEGIS_ALLOW_WRITE", raising=False)

    from api.main import _default_deps_factory
    from eka_core.llm import GroqLLM

    pr_calls = []

    def default_style_deps(raw, conn):
        deps = _default_deps_factory(raw, conn, runbooks_dir=tmp_path)
        deps.retrieve = lambda _t, _l: [{**CHUNK, "score": 1.0}]
        deps.tools = {"read_file": lambda path: "<jvm>-Xmx512m</jvm>\n"}
        deps.github = NS(create_pr=lambda *a, **k: pr_calls.append(a) or {"url": "u", "branch": "b"})

        class ReplayMatchLLM:
            def investigate_step(self, log, chunks, notes):
                return {"tool": "read_file", "args": {"path": "pom.xml"}}

            def diagnose(self, log, chunks, notes, feedback):
                return dict(GOOD_DX)

        deps.llm = ReplayMatchLLM()
        return deps

    app = create_app(
        db_path=str(tmp_path / "defaults.db"),
        runbooks_dir=tmp_path,
        fetch_failure=lambda s, r, fid: RawFailure(
            source=s,
            project=r,
            failure_id=fid,
            log=LOG,
            repo=r,
            commit_sha="sha1",
            step="test",
            status="failure",
        ),
        deps_factory=default_style_deps,
    )
    with TestClient(app) as client:
        r = client.post(
            "/runs",
            json={"source": "github_actions", "repo": "acme/service", "failure_id": "def-1"},
            headers=_auth_headers(),
        )
        tid = r.json()["thread_id"]
        events = _parse_sse(client.get(f"/runs/{tid}/events", headers=_auth_headers()).text)
        assert events[-1][0] == "interrupt"
        assert events[-1][1]["kind"] == "approval"
        assert pr_calls == []
        assert client.get(f"/runs/{tid}", headers=_auth_headers()).json()["status"] == "AWAITING_APPROVAL"


def test_ansi_bom_crlf_normalized_once_at_ingest_for_fingerprint_gather_and_grounding(monkeypatch, tmp_path):
    monkeypatch.setenv("AEGIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")

    seen_llm_logs: list[str] = []
    seen_reads: list[str] = []
    dirty_log = (
        "\ufeff"
        "ERROR: pip install -r requirements.txt\x1b[0m failed\r\n"
        "\x1b[31mERROR:\x1b[0m could not resolve dependency"
    )

    class InspectLLM:
        def investigate_step(self, log, chunks, notes):
            return {"final": "prefetched requirements.txt"}

        def diagnose(self, log, chunks, notes, feedback):
            seen_llm_logs.append(log)
            return {
                "root_cause": "bad dependency pin",
                "edits": [{"path": "requirements.txt", "old": "foo==1.0", "new": "foo==2.0"}],
                "citations": [{"chunk_id": "runbook:jvm.md#1", "quote": "raise -Xmx to at least 2048m."}],
                "log_evidence": [{"quote": "ERROR: could not resolve dependency"}],
            }

    def read_file(path: str) -> str:
        seen_reads.append(path)
        return "foo==1.0\n"

    def deps_factory(raw, conn):
        return NS(
            sanitize=lambda s: s,
            detect_injection=lambda _s: [],
            retrieve=lambda _t, _l: [CHUNK],
            llm=InspectLLM(),
            tools={"read_file": read_file},
            max_steps=1,
            llm_calls=0,
            max_llm_calls=6,
            t_match=1.01,
            t_partial=0.0,
            allowed_prefixes=None,
            github=NS(create_pr=lambda *a, **k: {"url": "", "branch": "b"}),
            audit=lambda *_a: None,
        )

    app = create_app(
        db_path=str(tmp_path / "norm.db"),
        fetch_failure=lambda s, r, fid: RawFailure(
            source=s,
            project=r,
            failure_id=fid,
            log=dirty_log,
            repo=r,
            commit_sha="sha1",
            step="test",
            status="failure",
        ),
        deps_factory=deps_factory,
    )
    with TestClient(app) as client:
        r = client.post(
            "/runs",
            json={"source": "github_actions", "repo": "acme/service", "failure_id": "norm-1"},
            headers=_auth_headers(),
        )
        tid = r.json()["thread_id"]
        events = _parse_sse(client.get(f"/runs/{tid}/events", headers=_auth_headers()).text)
        assert events[-1][0] == "interrupt" and events[-1][1]["kind"] == "approval"
        assert seen_reads == ["requirements.txt"]
        assert len(seen_llm_logs) == 1
        assert "\x1b" not in seen_llm_logs[0]
        assert "\ufeff" not in seen_llm_logs[0]
        assert "\r" not in seen_llm_logs[0]
        verify_events = [data for ev, data in events if ev == "node" and data["node"] == "verify"]
        assert verify_events and verify_events[0]["kind"] == "ok"


def test_await_ci_background_poller_resumes_without_webhook_or_poll_repos_env(monkeypatch, tmp_path):
    from eka_core.tools import GitHubReadTools

    monkeypatch.setenv("AEGIS_API_TOKEN", TOKEN)
    monkeypatch.setenv("AEGIS_CORS_ORIGINS", "http://localhost:5173")
    monkeypatch.setenv("AEGIS_AUTO_ALLOW", "1")
    monkeypatch.delenv("AEGIS_POLL_REPOS", raising=False)
    monkeypatch.delenv("AEGIS_POLL_CI", raising=False)

    poll_state = {"phase": "wrong_sha", "branch": "", "head_sha": ""}

    def transport_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/repos/acme/service/actions/runs":
            if poll_state["phase"] == "wrong_sha":
                return httpx.Response(
                    200,
                    json={
                        "workflow_runs": [
                            {
                                "id": 9101,
                                "name": "CI",
                                "workflow_id": 11,
                                "status": "completed",
                                "conclusion": "success",
                                "head_branch": poll_state["branch"],
                                "head_sha": "unrelated-sha",
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "workflow_runs": [
                        {
                            "id": 9102,
                            "name": "CI",
                            "workflow_id": 11,
                            "status": "completed",
                            "conclusion": "success",
                            "head_branch": poll_state["branch"],
                            "head_sha": poll_state["head_sha"],
                        }
                    ]
                },
            )
        if path in {"/repos/acme/service/actions/runs/9101/jobs", "/repos/acme/service/actions/runs/9102/jobs"}:
            return httpx.Response(200, json={"jobs": [{"id": 91, "name": "build", "conclusion": "success"}]})
        return httpx.Response(404, json={"message": "not found"})

    gh_read = GitHubReadTools(
        http_client=httpx.Client(transport=httpx.MockTransport(transport_handler), base_url="https://api.github.com")
    )

    class StubLLM:
        def investigate_step(self, log, chunks, notes):
            return {"tool": "read_file", "args": {"path": "pom.xml"}}

        def diagnose(self, log, chunks, notes, feedback):
            return dict(GOOD_DX)

    def deps_factory(raw, conn):
        return NS(
            sanitize=lambda s: s,
            detect_injection=lambda _s: [],
            retrieve=lambda _t, _l: [CHUNK],
            llm=StubLLM(),
            tools={"read_file": lambda path: "<jvm>-Xmx512m</jvm>\n"},
            max_steps=1,
            llm_calls=0,
            max_llm_calls=6,
            t_match=0.6,
            t_partial=0.0,
            allowed_prefixes=None,
            github=NS(
                create_pr=lambda tenant, run_id, dx, attempt=0: {
                    "url": "https://example.invalid/pr/bgpoll",
                    "branch": f"aegis/fix-bg-{attempt}",
                    "head_sha": f"bg-sha-{attempt}",
                }
            ),
            audit=lambda *_a: None,
        )

    app = create_app(
        db_path=str(tmp_path / "bg_ci_poll.db"),
        fetch_failure=lambda s, r, fid: RawFailure(
            source=s,
            project=r,
            failure_id=fid,
            log=LOG,
            repo=r,
            commit_sha="sha-bg",
            step="test",
            status="failure",
            workflow_name="CI",
            workflow_id="11",
            job_names=("build",),
        ),
        deps_factory=deps_factory,
        github_read_tools=gh_read,
        poll_interval_seconds=0.05,
    )
    with TestClient(app) as client:
        r = client.post(
            "/runs",
            json={"source": "github_actions", "repo": "acme/service", "failure_id": "bg-1"},
            headers=_auth_headers(),
        )
        tid = r.json()["thread_id"]
        events1 = _parse_sse(client.get(f"/runs/{tid}/events", headers=_auth_headers()).text)
        assert events1[-1][0] == "interrupt" and events1[-1][1]["kind"] == "await_ci"
        run_obj = client.get(f"/runs/{tid}", headers=_auth_headers()).json()
        poll_state["branch"] = run_obj["pr_branch"]
        poll_state["head_sha"] = run_obj["pr_head_sha"]

        # Background task polls on its own schedule: mismatched head_sha must be ignored
        time.sleep(0.15)
        assert client.get(f"/runs/{tid}", headers=_auth_headers()).json()["status"] == "AWAITING_CI"

        # Now return matching head_sha + workflow + job: background task resumes without webhook
        poll_state["phase"] = "match"
        for _ in range(30):
            if client.get(f"/runs/{tid}", headers=_auth_headers()).json()["status"] == "VERIFIED":
                break
            time.sleep(0.05)

        assert client.get(f"/runs/{tid}", headers=_auth_headers()).json()["status"] == "VERIFIED"
        events2 = _parse_sse(client.get(f"/runs/{tid}/events", headers=_auth_headers()).text)
        assert events2[-1] == ("done", {"status": "VERIFIED"})




