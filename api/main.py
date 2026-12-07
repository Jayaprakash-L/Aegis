"""FastAPI server for Aegis: triage funnel, SSE graph streaming, approval resume, GitHub webhook, and metrics."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import threading
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from langgraph.types import Command
from pydantic import BaseModel

from eka_core.audit import append_audit, get_audit_entries, get_audit_head, verify_audit_chain
from eka_core.github import verify_github_signature
from eka_core.graph import build_graph
from eka_core.ingest import GitHubActionsAdapter, RawFailure, SourceAdapter
from eka_core.llm import GroqLLM, resolve_llm_mode
from eka_core.retrieval import HybridRetriever
from eka_core.store import (
    SqliteSaver,
    close_store,
    create_run_record,
    get_incident_by_fingerprint,
    get_metrics,
    get_run_record,
    has_seen_failure,
    init_store,
    list_runs_by_status,
    purge_expired_normal_logs,
    save_incident,
    update_run_record,
)
from eka_core.tools import GitHubReadTools, sanitize_tool_output
from eka_core.triage import compact_log, fingerprint, is_candidate, redact_secrets, triage_for_diagnosis

logger = logging.getLogger(__name__)
_DEFAULT_PURGE_INTERVAL_SECONDS = 3600.0
_DEFAULT_POLL_INTERVAL_SECONDS = 45.0
_DEFAULT_RUNBOOK_DIR = "./runbooks"


class RunCreateRequest(BaseModel):
    source: str
    repo: str
    failure_id: str


class ResumeRequest(BaseModel):
    approved: bool


@dataclass
class _RunCoordinator:
    lock: threading.RLock = field(default_factory=threading.RLock)
    running: bool = False
    events_log: list[dict[str, Any]] = field(default_factory=list)
    resumed_interrupt_ids: set[str] = field(default_factory=set)
    subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[Any]]] = field(default_factory=list)


def _format_sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _parse_cors_origins(raw: str | None = None) -> list[str]:
    val = os.environ.get("AEGIS_CORS_ORIGINS", "") if raw is None else raw
    origins = [item.strip() for item in val.split(",") if item.strip()]
    if "*" in origins:
        raise ValueError("Wildcard '*' is not allowed in AEGIS_CORS_ORIGINS")
    return origins


def _token_actor(token: str) -> str:
    return f"bearer:{hashlib.sha256(token.encode('utf-8')).hexdigest()[:12]}"


def _extract_interrupt_payload(intr: Any) -> tuple[str, dict[str, Any]]:
    val = getattr(intr, "value", intr)
    if isinstance(val, dict):
        kind = str(val.get("kind", "unknown"))
        payload = {k: v for k, v in val.items() if k != "kind"}
        return kind, payload
    return "unknown", {"value": val}


def _default_fetch_failure(source: str, repo: str, failure_id: str) -> RawFailure:
    if source != "github_actions":
        raise HTTPException(status_code=400, detail=f"Unsupported source: {source!r}")
    adapter = GitHubActionsAdapter(repo)
    for item in adapter.fetch_failures():
        if item.failure_id == failure_id or item.failure_id.startswith(f"{failure_id}:"):
            return item
    raise HTTPException(status_code=404, detail=f"Failure {failure_id!r} not found for {repo!r}")


def _default_fetch_real_files(repo: str, ref: str, paths: list[str]) -> dict[str, str]:
    tools = GitHubReadTools()
    out: dict[str, str] = {}
    for p in paths:
        if p:
            out[p] = tools.read_file(repo, p, ref=ref or None)
    return out


def _default_deps_factory(
    raw: RawFailure,
    conn: sqlite3.Connection,
    *,
    retriever: HybridRetriever | None = None,
    runbooks_dir: str | Path | None = None,
    llm_calls: int = 0,
) -> Any:
    active_retriever = retriever or HybridRetriever(runbooks_dir=runbooks_dir)
    gh_tools = GitHubReadTools()

    class _NoOpPRGitHub:
        def create_pr(self, tenant: str, run_id: str, diagnosis: dict[str, Any], attempt: int = 0) -> dict[str, Any]:
            return {"url": "", "branch": f"aegis/run-{run_id}-{attempt}", "dry_run": True}

    deps = SimpleNamespace(
        sanitize=lambda s: sanitize_tool_output(s, max_len=max(len(str(s)), 4000)),
        detect_injection=lambda _s: [],
        retrieve=active_retriever.as_retriever(top_k=5),
        tools=gh_tools.as_dict(default_repo=raw.repo, default_ref=raw.commit_sha or None),
        max_steps=2,
        llm_calls=llm_calls,
        max_llm_calls=6,
        t_match=0.85,
        t_partial=0.5,
        allowed_prefixes=None,
        github=_NoOpPRGitHub(),
        audit=lambda *_a: None,
    )
    deps.llm = GroqLLM(budget_deps=deps)
    return deps


def _parse_poll_repos(raw: str | None = None) -> list[str]:
    val = os.environ.get("AEGIS_POLL_REPOS", "") if raw is None else raw
    return [item.strip() for item in val.split(",") if item.strip()]


def create_app(
    *,
    db_path: str | None = None,
    runbooks_dir: str | Path | None = None,
    fetch_failure: Callable[[str, str, str], RawFailure] | None = None,
    fetch_real_files: Callable[[str, str, list[str]], dict[str, str]] | None = None,
    deps_factory: Callable[[RawFailure, sqlite3.Connection], Any] | None = None,
    adapter_factory: Callable[[str], SourceAdapter] | None = None,
    poll_repos: list[str] | None = None,
    poll_interval_seconds: float | None = None,
    purge_interval_seconds: float = _DEFAULT_PURGE_INTERVAL_SECONDS,
    require_token_on_create: bool = True,
) -> FastAPI:
    """Create and configure the Aegis FastAPI application."""
    if require_token_on_create and not os.environ.get("AEGIS_API_TOKEN", ""):
        raise RuntimeError("AEGIS_API_TOKEN environment variable is required")

    cors_origins = _parse_cors_origins()
    resolved_db = db_path if db_path is not None else os.environ.get("AEGIS_DB_PATH", "aegis.db")
    resolved_runbook_dir = (
        Path(runbooks_dir)
        if runbooks_dir is not None
        else Path(os.environ.get("AEGIS_RUNBOOK_DIR", _DEFAULT_RUNBOOK_DIR))
    )
    resolved_poll_repos = poll_repos if poll_repos is not None else _parse_poll_repos()
    resolved_poll_interval = (
        poll_interval_seconds
        if poll_interval_seconds is not None
        else float(os.environ.get("AEGIS_POLL_INTERVAL_SECONDS", str(_DEFAULT_POLL_INTERVAL_SECONDS)))
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if not os.environ.get("AEGIS_API_TOKEN", ""):
            raise RuntimeError("AEGIS_API_TOKEN environment variable is required")

        conn = init_store(resolved_db)
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                tenant TEXT NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '',
                prev_hash TEXT NOT NULL,
                hash TEXT NOT NULL
            )
            """
        )
        conn.commit()
        purge_expired_normal_logs(conn)

        retriever = HybridRetriever(runbooks_dir=resolved_runbook_dir)
        chunk_count = len(retriever.chunks)
        logger.info(
            "Ingested %d runbook chunks using backend=%s from %s",
            chunk_count,
            retriever.backend,
            resolved_runbook_dir,
        )
        if chunk_count == 0:
            logger.warning(
                "No runbook chunks ingested from %s (chunk_count=0)",
                resolved_runbook_dir,
            )

        checkpointer = SqliteSaver(conn)
        app.state.conn = conn
        app.state.retriever = retriever
        app.state.chunk_count = chunk_count
        app.state.retrieval_backend = retriever.backend
        app.state.checkpointer = checkpointer
        app.state.graph = build_graph(checkpointer)
        app.state.coords = {}
        app.state.raw_by_thread = {}
        app.state.bg_tasks = set()

        async def _purge_loop() -> None:
            while True:
                await asyncio.sleep(purge_interval_seconds)
                purge_expired_normal_logs(conn)

        async def _poll_loop() -> None:
            loop = asyncio.get_running_loop()
            while True:
                await asyncio.to_thread(_poll_once_sync, loop)
                await asyncio.sleep(resolved_poll_interval)

        purge_task = asyncio.create_task(_purge_loop())
        poll_task = asyncio.create_task(_poll_loop()) if resolved_poll_repos else None
        try:
            yield
        finally:
            purge_task.cancel()
            await asyncio.gather(purge_task, return_exceptions=True)
            if poll_task is not None:
                poll_task.cancel()
                await asyncio.gather(poll_task, return_exceptions=True)
            if app.state.bg_tasks:
                await asyncio.gather(*list(app.state.bg_tasks), return_exceptions=True)
            close_store(conn)

    app = FastAPI(title="Aegis CI-Failure Agent", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type"],
    )

    failure_fetcher = fetch_failure or _default_fetch_failure
    real_files_fetcher = fetch_real_files or _default_fetch_real_files
    make_deps = deps_factory or (
        lambda raw, conn: _default_deps_factory(raw, conn, retriever=app.state.retriever)
    )
    make_adapter = adapter_factory or (lambda repo: GitHubActionsAdapter(repo))

    def _record_audit(
        conn: sqlite3.Connection,
        tenant: str,
        actor: str,
        action: str,
        detail: str,
        *,
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        entry = append_audit(conn, tenant, actor, action, detail)
        if thread_id:
            update_run_record(conn, thread_id, audit_head=entry["hash"])
        return entry

    def _get_coord(thread_id: str) -> _RunCoordinator:
        coords: dict[str, _RunCoordinator] = app.state.coords
        if thread_id not in coords:
            coords[thread_id] = _RunCoordinator()
        return coords[thread_id]

    def _broadcast(coord: _RunCoordinator, ev_idx: int | None, ev_type: str | None, data: dict[str, Any] | None) -> None:
        with coord.lock:
            subs = list(coord.subscribers)
        item = None if ev_type is None else (ev_idx, ev_type, data)
        for loop, queue in subs:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, item)
            except RuntimeError:
                pass

    def _run_graph_sync(
        thread_id: str,
        graph_input: Any,
        raw: RawFailure,
        fp: str,
        initial_llm_calls: int = 0,
    ) -> None:
        conn: sqlite3.Connection = app.state.conn
        graph = app.state.graph
        coord = _get_coord(thread_id)
        deps = make_deps(raw, conn)
        deps.llm_calls = initial_llm_calls
        if not hasattr(deps, "max_llm_calls"):
            deps.max_llm_calls = 6
        cfg = {"configurable": {"thread_id": thread_id, "deps": deps}}
        pre_state = graph.get_state(cfg)
        with coord.lock:
            if not coord.events_log:
                coord.events_log = list((pre_state.values or {}).get("trace", []))

        def _audit_node_delta(node_name: str, node_delta: dict[str, Any]) -> None:
            if node_name == "intake_guard" and node_delta.get("status") == "BLOCKED":
                _record_audit(
                    conn,
                    raw.repo,
                    "agent",
                    "INTAKE_BLOCKED",
                    f"thread={thread_id} {node_delta.get('reason', '')}".strip(),
                    thread_id=thread_id,
                )
            elif node_name == "diagnose":
                if node_delta.get("status") == "LLM_UNAVAILABLE":
                    _record_audit(
                        conn,
                        raw.repo,
                        "agent",
                        "LLM_UNAVAILABLE",
                        f"thread={thread_id} {node_delta.get('reason', '')}".strip(),
                        thread_id=thread_id,
                    )
                else:
                    _record_audit(
                        conn,
                        raw.repo,
                        "agent",
                        "DIAGNOSE",
                        f"thread={thread_id} attempt={node_delta.get('diag_attempts', 1)}",
                        thread_id=thread_id,
                    )
            elif node_name == "verify":
                if node_delta.get("status") == "ESCALATED":
                    _record_audit(
                        conn,
                        raw.repo,
                        "agent",
                        "VERIFY_ESCALATED",
                        f"thread={thread_id} {node_delta.get('reason', '')}".strip(),
                        thread_id=thread_id,
                    )
                else:
                    g_ok = (node_delta.get("grounding") or {}).get("ok", False)
                    p_ok = bool(node_delta.get("patch_ok", False))
                    act = "VERIFY_PASS" if (g_ok and p_ok) else "VERIFY_FAIL"
                    _record_audit(
                        conn,
                        raw.repo,
                        "agent",
                        act,
                        f"thread={thread_id} g_ok={g_ok} p_ok={p_ok}",
                        thread_id=thread_id,
                    )
                    if node_delta.get("status") == "BLOCKED":
                        _record_audit(
                            conn,
                            raw.repo,
                            "agent",
                            "BLOCKED",
                            f"thread={thread_id} {node_delta.get('reason', '')}".strip(),
                            thread_id=thread_id,
                        )
            elif node_name == "policy":
                dec = node_delta.get("decision", "")
                _record_audit(
                    conn,
                    raw.repo,
                    "agent",
                    f"POLICY_{dec}",
                    f"thread={thread_id} {node_delta.get('reason', '')}".strip(),
                    thread_id=thread_id,
                )
            elif node_name == "approval":
                appr = node_delta.get("approval") or {}
                by = str(appr.get("by", "?"))
                act = "APPROVAL_APPROVED" if appr.get("approved") else "APPROVAL_REJECTED"
                _record_audit(
                    conn,
                    raw.repo,
                    by,
                    act,
                    f"thread={thread_id}",
                    thread_id=thread_id,
                )
            elif node_name == "finalize":
                st_val = str(node_delta.get("status", ""))
                if st_val:
                    _record_audit(
                        conn,
                        raw.repo,
                        "agent",
                        st_val,
                        f"thread={thread_id}",
                        thread_id=thread_id,
                    )

        pending_terminal: tuple[str, dict[str, Any]] | None = None
        try:
            for update in graph.stream(graph_input, cfg, stream_mode="updates"):
                if "__interrupt__" in update:
                    intr = update["__interrupt__"][0]
                    kind, payload = _extract_interrupt_payload(intr)
                    new_status = "AWAITING_CI" if kind == "await_ci" else "AWAITING_APPROVAL"
                    pr_branch = str(payload.get("branch", "")) if kind == "await_ci" else None
                    update_run_record(
                        conn,
                        thread_id,
                        status=new_status,
                        llm_calls=int(getattr(deps, "llm_calls", 0)),
                        pr_branch=pr_branch,
                    )
                    pending_terminal = ("interrupt", {"kind": kind, "payload": payload})
                else:
                    for node_name, node_delta in update.items():
                        if not isinstance(node_delta, dict):
                            continue
                        _audit_node_delta(node_name, node_delta)
                        for trace_item in node_delta.get("trace", []):
                            with coord.lock:
                                idx = len(coord.events_log)
                                coord.events_log.append(trace_item)
                                subs = list(coord.subscribers)
                            for loop, queue in subs:
                                try:
                                    loop.call_soon_threadsafe(queue.put_nowait, (idx, "node", trace_item))
                                except RuntimeError:
                                    pass

            st = graph.get_state(cfg)
            values = st.values or {}
            used_calls = int(getattr(deps, "llm_calls", 0))
            dx = values.get("diagnosis")
            pr_info = values.get("pr") or {}
            if not st.interrupts:
                final_status = str(values.get("status") or "DONE")
                update_run_record(
                    conn,
                    thread_id,
                    status=final_status,
                    llm_calls=used_calls,
                    diagnosis=dx,
                    pr_branch=str(pr_info.get("branch", "")),
                )
                if final_status == "VERIFIED" and fp and dx:
                    save_incident(
                        conn,
                        fingerprint=fp,
                        source=raw.source,
                        project=raw.repo,
                        step=raw.step,
                        diagnosis={**dx, "chunks": values.get("chunks", [])},
                        edits=dx.get("edits", []),
                        chunks=values.get("chunks", []),
                        llm_calls=used_calls,
                    )
                pending_terminal = ("done", {"status": final_status})
            else:
                update_run_record(
                    conn,
                    thread_id,
                    llm_calls=used_calls,
                    diagnosis=dx,
                    pr_branch=str(pr_info.get("branch", "")),
                )
        except Exception as exc:
            update_run_record(conn, thread_id, status="FAILED")
            pending_terminal = ("done", {"status": "FAILED", "error": str(exc)})
        finally:
            with coord.lock:
                coord.running = False
            if pending_terminal is not None:
                _broadcast(coord, None, pending_terminal[0], pending_terminal[1])
            _broadcast(coord, None, None, None)

    def _spawn_graph_task(
        thread_id: str,
        graph_input: Any,
        raw: RawFailure,
        fp: str,
        initial_llm_calls: int = 0,
    ) -> None:
        task = asyncio.create_task(
            asyncio.to_thread(_run_graph_sync, thread_id, graph_input, raw, fp, initial_llm_calls)
        )
        app.state.bg_tasks.add(task)
        task.add_done_callback(app.state.bg_tasks.discard)

    def require_bearer_auth(authorization: str | None = Header(default=None)) -> str:
        expected = os.environ.get("AEGIS_API_TOKEN", "")
        if not expected:
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Server token not configured")
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing bearer token")
        provided = authorization[len("Bearer ") :].strip()
        if not provided or not hmac.compare_digest(provided, expected):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid bearer token")
        return _token_actor(provided)

    def _ingest_and_route(
        raw: RawFailure,
        actor: str,
        *,
        dedupe: bool = False,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> dict[str, Any] | None:
        conn: sqlite3.Connection = app.state.conn
        if dedupe and has_seen_failure(conn, raw.source, raw.repo, raw.failure_id):
            return None

        redacted_log = redact_secrets(raw.log)
        fp = fingerprint(redacted_log, raw.step) if is_candidate(raw) else ""
        real_files: dict[str, str] | None = None
        cached_chunks: list[dict[str, Any]] | None = None
        if fp:
            existing = get_incident_by_fingerprint(conn, fp)
            if existing is not None:
                cached_chunks = existing.get("chunks")
                edit_paths = [str(e.get("path", "")) for e in existing.get("edits", []) if e.get("path")]
                real_files = real_files_fetcher(raw.repo, raw.commit_sha, edit_paths)

        decision, reason, incident, clean_log = triage_for_diagnosis(
            raw,
            conn,
            real_files=real_files,
            chunks=cached_chunks,
        )

        if decision == "IGNORE_NORMAL":
            _record_audit(
                conn,
                raw.repo,
                actor,
                "TRIAGE_IGNORE_NORMAL",
                f"run={raw.failure_id} {reason}",
            )
            return {"status": "ignored", "reason": reason}

        thread_id = uuid.uuid4().hex
        if decision == "CACHE_HIT" and incident is not None:
            saved_calls = int(incident.get("llm_calls") or 0)
            create_run_record(
                conn,
                thread_id=thread_id,
                source=raw.source,
                repo=raw.repo,
                failure_id=raw.failure_id,
                fingerprint=fp,
                status="CACHE_HIT",
                llm_calls=0,
                saved_llm_calls=saved_calls,
                diagnosis=incident["diagnosis"],
            )
            entry = _record_audit(
                conn,
                raw.repo,
                actor,
                "TRIAGE_CACHE_HIT",
                f"thread={thread_id} run={raw.failure_id} fp={fp[:12]}",
                thread_id=thread_id,
            )
            return {
                "status": "CACHE_HIT",
                "thread_id": thread_id,
                "reason": reason,
                "incident": incident,
                "diagnosis": incident["diagnosis"],
                "edits": incident["edits"],
                "audit_head": entry["hash"],
            }

        create_run_record(
            conn,
            thread_id=thread_id,
            source=raw.source,
            repo=raw.repo,
            failure_id=raw.failure_id,
            fingerprint=fp,
            status="RUNNING",
        )
        entry = _record_audit(
            conn,
            raw.repo,
            actor,
            "TRIAGE_NOVEL",
            f"thread={thread_id} run={raw.failure_id} fp={fp[:12]}",
            thread_id=thread_id,
        )
        compacted_log = compact_log(clean_log)
        raw_clean = RawFailure(
            source=raw.source,
            project=raw.project,
            failure_id=raw.failure_id,
            log=compacted_log,
            repo=raw.repo,
            commit_sha=raw.commit_sha,
            step=raw.step,
            status=raw.status,
        )
        app.state.raw_by_thread[thread_id] = (raw_clean, fp)
        coord = _get_coord(thread_id)
        with coord.lock:
            coord.running = True
        graph_input = {"run_id": raw.failure_id, "tenant": raw.repo, "raw_log": compacted_log}
        if loop is not None:
            loop.call_soon_threadsafe(_spawn_graph_task, thread_id, graph_input, raw_clean, fp, 0)
        else:
            _spawn_graph_task(thread_id, graph_input, raw_clean, fp, initial_llm_calls=0)
        return {"thread_id": thread_id, "status": "RUNNING", "audit_head": entry["hash"]}

    def _poll_once_sync(loop: asyncio.AbstractEventLoop | None = None) -> None:
        for repo in resolved_poll_repos:
            adapter = make_adapter(repo)
            for raw in adapter.fetch_failures():
                _ingest_and_route(raw, "poller", dedupe=True, loop=loop)

    app.state.poll_once = _poll_once_sync

    @app.post("/runs")
    async def create_run(
        req: RunCreateRequest,
        actor: str = Depends(require_bearer_auth),
    ) -> dict[str, Any]:
        raw = failure_fetcher(req.source, req.repo, req.failure_id)
        result = _ingest_and_route(raw, actor, dedupe=False)
        assert result is not None
        return result

    @app.get("/runs/{thread_id}")
    async def get_run(
        thread_id: str,
        _actor: str = Depends(require_bearer_auth),
    ) -> dict[str, Any]:
        run_row = get_run_record(app.state.conn, thread_id)
        if run_row is None:
            raise HTTPException(status_code=404, detail="Run not found")
        return {
            **run_row,
            "diagnosis": json.loads(run_row["diagnosis_json"] or "{}"),
        }

    @app.get("/runs/{thread_id}/audit")
    async def get_run_audit(
        thread_id: str,
        _actor: str = Depends(require_bearer_auth),
    ) -> dict[str, Any]:
        conn: sqlite3.Connection = app.state.conn
        run_row = get_run_record(conn, thread_id)
        if run_row is None:
            raise HTTPException(status_code=404, detail="Run not found")
        valid, broken = verify_audit_chain(conn)
        entries = get_audit_entries(conn, thread_id=thread_id)
        return {
            "thread_id": thread_id,
            "valid": valid,
            "broken": broken,
            "head_hash": run_row.get("audit_head") or get_audit_head(conn),
            "entries": entries,
        }

    @app.get("/runs/{thread_id}/events")
    async def stream_run_events(
        thread_id: str,
        _actor: str = Depends(require_bearer_auth),
    ) -> StreamingResponse:
        conn: sqlite3.Connection = app.state.conn
        run_row = get_run_record(conn, thread_id)
        if run_row is None:
            raise HTTPException(status_code=404, detail="Run not found")

        async def _event_gen():
            if run_row["status"] == "CACHE_HIT":
                yield _format_sse(
                    "done",
                    {
                        "status": "CACHE_HIT",
                        "diagnosis": json.loads(run_row["diagnosis_json"]),
                    },
                )
                return

            coord = _get_coord(thread_id)
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue[Any] = asyncio.Queue()
            cfg = {"configurable": {"thread_id": thread_id}}

            with coord.lock:
                st = app.state.graph.get_state(cfg)
                if coord.events_log:
                    history_trace = list(coord.events_log)
                else:
                    history_trace = list((st.values or {}).get("trace", []))
                is_running = coord.running
                min_live_idx = len(history_trace)
                if is_running:
                    coord.subscribers.append((loop, queue))

            try:
                for trace_item in history_trace:
                    yield _format_sse("node", trace_item)

                if not is_running:
                    if st.interrupts:
                        kind, payload = _extract_interrupt_payload(st.interrupts[0])
                        yield _format_sse("interrupt", {"kind": kind, "payload": payload})
                    else:
                        final_status = str((st.values or {}).get("status") or run_row["status"])
                        yield _format_sse("done", {"status": final_status})
                    return

                while True:
                    msg = await queue.get()
                    if msg is None:
                        break
                    ev_idx, ev_type, ev_data = msg
                    if ev_type == "node":
                        if ev_idx is not None and ev_idx < min_live_idx:
                            continue
                        yield _format_sse("node", ev_data)
                    elif ev_type in {"interrupt", "done"}:
                        yield _format_sse(ev_type, ev_data)
                        break
            finally:
                with coord.lock:
                    coord.subscribers = [(lp, q) for lp, q in coord.subscribers if q is not queue]

        return StreamingResponse(_event_gen(), media_type="text/event-stream")

    def _get_raw_for_thread(thread_id: str, run_row: dict[str, Any]) -> tuple[RawFailure, str]:
        if thread_id in app.state.raw_by_thread:
            return app.state.raw_by_thread[thread_id]
        raw = RawFailure(
            source=run_row["source"],
            project=run_row["repo"],
            failure_id=run_row["failure_id"],
            log="",
            repo=run_row["repo"],
            commit_sha="",
            step="",
        )
        return raw, str(run_row.get("fingerprint", ""))

    @app.post("/runs/{thread_id}/resume")
    async def resume_run(
        thread_id: str,
        body: ResumeRequest,
        actor: str = Depends(require_bearer_auth),
    ) -> dict[str, Any]:
        conn: sqlite3.Connection = app.state.conn
        run_row = get_run_record(conn, thread_id)
        if run_row is None:
            raise HTTPException(status_code=404, detail="Run not found")

        coord = _get_coord(thread_id)
        cfg = {"configurable": {"thread_id": thread_id}}
        with coord.lock:
            if coord.running:
                raise HTTPException(status_code=409, detail="Run is currently executing")
            st = app.state.graph.get_state(cfg)
            if not st.interrupts:
                raise HTTPException(status_code=409, detail="Run is not waiting on an interrupt")
            intr = st.interrupts[0]
            kind, _payload = _extract_interrupt_payload(intr)
            if kind != "approval":
                raise HTTPException(status_code=409, detail=f"Cannot resume interrupt kind {kind!r}")
            intr_id = str(getattr(intr, "id", "") or f"approval:{len((st.values or {}).get('trace', []))}")
            if intr_id in coord.resumed_interrupt_ids:
                raise HTTPException(status_code=409, detail="Interrupt already resumed")
            coord.resumed_interrupt_ids.add(intr_id)
            coord.running = True

        _record_audit(
            conn,
            run_row["repo"],
            actor,
            "APPROVAL_RESUMED",
            f"thread={thread_id} approved={body.approved}",
            thread_id=thread_id,
        )
        raw, fp = _get_raw_for_thread(thread_id, run_row)
        update_run_record(conn, thread_id, status="RUNNING")
        _spawn_graph_task(
            thread_id,
            Command(resume={"approved": body.approved, "by": actor}),
            raw,
            fp,
            initial_llm_calls=int(run_row["llm_calls"]),
        )
        return {
            "status": "resuming",
            "thread_id": thread_id,
            "approved": body.approved,
            "by": actor,
        }

    @app.post("/webhooks/github")
    async def github_webhook(
        request: Request,
        x_hub_signature_256: str | None = Header(default=None),
        x_github_event: str | None = Header(default=None),
    ) -> dict[str, Any]:
        raw_body = await request.body()
        if not verify_github_signature(raw_body, x_hub_signature_256):
            raise HTTPException(status_code=401, detail="Invalid webhook signature")

        if x_github_event and x_github_event != "workflow_run":
            return {"status": "ignored", "event": x_github_event}

        payload = json.loads(raw_body.decode("utf-8"))
        wf = payload.get("workflow_run") or {}
        action = payload.get("action") or wf.get("status")
        if action != "completed":
            return {"status": "ignored", "action": action}

        branch = str(wf.get("head_branch") or "")
        conclusion = str(wf.get("conclusion") or "failure")
        repo = str((payload.get("repository") or {}).get("full_name") or "")
        ci_log = str(payload.get("log") or "")

        conn: sqlite3.Connection = app.state.conn
        candidates = list_runs_by_status(conn, "AWAITING_CI")
        matched_thread: str | None = None
        matched_row: dict[str, Any] | None = None
        for row in candidates:
            if row["pr_branch"] != branch:
                continue
            if repo and row["repo"] != repo:
                continue
            tid = row["thread_id"]
            coord = _get_coord(tid)
            cfg = {"configurable": {"thread_id": tid}}
            with coord.lock:
                if coord.running:
                    continue
                st = app.state.graph.get_state(cfg)
                if not st.interrupts:
                    continue
                intr = st.interrupts[0]
                kind, intr_payload = _extract_interrupt_payload(intr)
                if kind != "await_ci" or intr_payload.get("branch") != branch:
                    continue
                intr_id = str(getattr(intr, "id", "") or f"await_ci:{len((st.values or {}).get('trace', []))}")
                if intr_id in coord.resumed_interrupt_ids:
                    continue
                coord.resumed_interrupt_ids.add(intr_id)
                coord.running = True
                matched_thread = tid
                matched_row = row
                break

        if matched_thread is None or matched_row is None:
            return {"status": "ignored", "reason": "no matching thread awaiting CI"}

        _record_audit(
            conn,
            matched_row["repo"],
            "github_webhook",
            "WEBHOOK_RESUMED",
            f"thread={matched_thread} conclusion={conclusion}",
            thread_id=matched_thread,
        )
        raw, fp = _get_raw_for_thread(matched_thread, matched_row)
        update_run_record(conn, matched_thread, status="RUNNING")
        _spawn_graph_task(
            matched_thread,
            Command(resume={"conclusion": conclusion, "log": ci_log}),
            raw,
            fp,
            initial_llm_calls=int(matched_row["llm_calls"]),
        )
        return {
            "status": "resumed",
            "thread_id": matched_thread,
            "conclusion": conclusion,
        }

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "retrieval_backend": app.state.retrieval_backend,
            "chunk_count": app.state.chunk_count,
            "llm_mode": resolve_llm_mode(),
            "model_configured": bool(os.environ.get("LLM_MODEL", "").strip()),
        }

    @app.get("/metrics")
    async def metrics(_actor: str = Depends(require_bearer_auth)) -> dict[str, Any]:
        return get_metrics(app.state.conn)

    return app


app = create_app(require_token_on_create=False)
