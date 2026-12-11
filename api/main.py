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
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from langgraph.types import Command
from pydantic import BaseModel

from eka_core.audit import (
    append_audit,
    close_audit_db,
    get_audit_entries,
    get_audit_head,
    init_audit_db,
    verify_audit_chain,
)
from api.readonly import build_evals_payload, build_security_lab_payload
from eka_core.github import verify_github_signature
from eka_core.github_write import GitHubPRClient, _allowed_write_repos, ci_run_matches_expected
from eka_core.graph import build_graph, get_t_match, get_t_partial
from eka_core.grounding import verify_grounding
from eka_core.ingest import GitHubActionsAdapter, RawFailure, SourceAdapter, _decode_log_bytes
from eka_core.llm import GroqLLM, resolve_llm_mode
from eka_core.retrieval import HybridRetriever
from eka_core.store import (
    SqliteSaver,
    close_checkpoint_db,
    close_store,
    create_run_record,
    get_incident_by_fingerprint,
    get_metrics,
    get_run_record,
    has_seen_failure,
    init_checkpoint_db,
    init_store,
    list_runs,
    list_runs_by_status,
    purge_expired_normal_logs,
    save_incident,
    update_run_record,
)
from eka_core.tools import GitHubReadTools, sanitize_tool_output
from eka_core.triage import compact_log, fingerprint, is_candidate, normalize_log, redact_secrets, triage_for_diagnosis
from eka_core.vercel import (
    VercelAPIError,
    VercelAdapter,
    parse_vercel_projects_env,
    vercel_status_matches_expected,
)

logger = logging.getLogger(__name__)
_DEFAULT_PURGE_INTERVAL_SECONDS = 3600.0
_DEFAULT_POLL_INTERVAL_SECONDS = 10.0
_DEFAULT_RUNBOOK_DIR = "./runbooks"


class RunCreateRequest(BaseModel):
    source: str
    failure_id: str
    repo: str | None = None
    project: str | None = None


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
    if raw is None:
        val = os.environ.get("CORS_ORIGINS") or os.environ.get("AEGIS_CORS_ORIGINS", "")
    else:
        val = raw
    origins = [item.strip() for item in val.split(",") if item.strip()]
    if "*" in origins:
        raise ValueError("Wildcard '*' is not allowed in CORS_ORIGINS")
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


def _stamp_history_trace(graph: Any, cfg: dict[str, Any], fallback: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach real checkpoint timestamps to replayed trace items that predate live timestamping."""
    try:
        snapshots = list(graph.get_state_history(cfg))
    except Exception:
        snapshots = []
    if not snapshots:
        return [dict(item) for item in fallback]

    snapshots.reverse()  # oldest checkpoint first
    stamped: list[dict[str, Any]] = []
    seen = 0
    for snap in snapshots:
        values = getattr(snap, "values", None) or {}
        trace = list(values.get("trace") or [])
        ts = str(getattr(snap, "created_at", "") or "")
        for item in trace[seen:]:
            ev = dict(item)
            if ts and "ts" not in ev:
                ev["ts"] = ts
            stamped.append(ev)
        seen = max(seen, len(trace))

    for item in fallback[seen:]:
        stamped.append(dict(item))
    return stamped or [dict(item) for item in fallback]


def _default_fetch_failure(source: str, target: str, failure_id: str) -> RawFailure:
    if source == "github_actions":
        adapter = GitHubActionsAdapter(target)
        for item in adapter.fetch_failures():
            if item.failure_id == failure_id or item.failure_id.startswith(f"{failure_id}:"):
                return item
        raise HTTPException(status_code=404, detail=f"Failure {failure_id!r} not found for {target!r}")
    if source == "vercel":
        adapter_v = VercelAdapter(projects=[target])
        item = adapter_v.fetch_failure_by_id(target, failure_id)
        if item is None:
            raise HTTPException(status_code=404, detail=f"Vercel deployment {failure_id!r} not found for {target!r}")
        return item
    raise HTTPException(status_code=400, detail=f"Unsupported source: {source!r}")


def _default_fetch_real_files(repo: str, ref: str, paths: list[str]) -> dict[str, str]:
    tools = GitHubReadTools()
    out: dict[str, str] = {}
    for p in paths:
        if p:
            out[p] = tools.read_file(repo, p, ref=ref or None)
    return out


def _default_ci_runs_fetcher(
    repo: str,
    head_sha: str,
    tools: GitHubReadTools | None = None,
) -> list[dict[str, Any]]:
    resp = (tools or GitHubReadTools())._get(
        f"/repos/{repo}/actions/runs",
        params={"head_sha": head_sha, "status": "completed", "per_page": 20},
    )
    return list(resp.json().get("workflow_runs") or [])


def _default_ci_jobs_fetcher(
    repo: str,
    run_id: int | str,
    tools: GitHubReadTools | None = None,
) -> list[dict[str, Any]]:
    resp = (tools or GitHubReadTools())._get(f"/repos/{repo}/actions/runs/{run_id}/jobs")
    return list(resp.json().get("jobs") or [])


def _default_ci_log_fetcher(
    repo: str,
    job_id: int | str,
    tools: GitHubReadTools | None = None,
) -> str:
    resp = (tools or GitHubReadTools())._get(f"/repos/{repo}/actions/jobs/{job_id}/logs")
    return _decode_log_bytes(resp.content)


def _default_vercel_ci_fetcher(
    repo: str,
    head_sha: str,
    tools: GitHubReadTools | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    reader = tools or GitHubReadTools()
    statuses_resp = reader._get(f"/repos/{repo}/commits/{head_sha}/status")
    check_runs_resp = reader._get(f"/repos/{repo}/commits/{head_sha}/check-runs")
    statuses = list(statuses_resp.json().get("statuses") or [])
    check_runs = list(check_runs_resp.json().get("check_runs") or [])
    return statuses, check_runs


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
    observe_only = (raw.repo is None) or (not str(raw.commit_sha or "").strip())

    def _forbid_pr(*_a, **_k):
        raise RuntimeError("observe-only run cannot create PR")

    deps = SimpleNamespace(
        sanitize=lambda s: sanitize_tool_output(s, max_len=max(len(str(s)), 4000)),
        detect_injection=lambda _s: [],
        retrieve=active_retriever.as_retriever(top_k=5),
        tools={} if observe_only else gh_tools.as_dict(default_repo=raw.repo, default_ref=raw.commit_sha),
        max_steps=1,
        llm_calls=llm_calls,
        max_llm_calls=6,
        t_match=2.0 if observe_only else get_t_match(),
        t_partial=2.0 if observe_only else get_t_partial(),
        allowed_prefixes=None,
        github=SimpleNamespace(create_pr=_forbid_pr) if observe_only else GitHubPRClient(),
        audit=lambda *_a: None,
    )
    deps.llm = GroqLLM(budget_deps=deps)
    return deps


def _parse_poll_repos(raw: str | None = None) -> list[str]:
    val = os.environ.get("AEGIS_POLL_REPOS", "") if raw is None else raw
    return [item.strip() for item in val.split(",") if item.strip()]


def _resolve_checkpoint_db_path(
    db_path: str | None,
    resolved_db: str,
    checkpoint_db_path: str | None,
) -> str:
    if checkpoint_db_path is not None:
        return checkpoint_db_path
    env_cp = os.environ.get("AEGIS_CHECKPOINT_DB", "").strip()
    if env_cp:
        return env_cp
    if db_path is not None:
        if resolved_db == ":memory:":
            return ":memory:"
        db_p = Path(resolved_db)
        return str(db_p.with_name(f"{db_p.stem}_checkpoints.db"))
    return "aegis_checkpoints.db"


def create_app(
    *,
    db_path: str | None = None,
    checkpoint_db_path: str | None = None,
    runbooks_dir: str | Path | None = None,
    fetch_failure: Callable[[str, str, str], RawFailure] | None = None,
    fetch_real_files: Callable[[str, str, list[str]], dict[str, str]] | None = None,
    deps_factory: Callable[[RawFailure, sqlite3.Connection], Any] | None = None,
    adapter_factory: Callable[[str], SourceAdapter] | None = None,
    vercel_adapter_factory: Callable[[list[str]], SourceAdapter] | None = None,
    ci_runs_fetcher: Callable[[str, str], list[dict[str, Any]]] | None = None,
    ci_jobs_fetcher: Callable[[str, int | str], list[dict[str, Any]]] | None = None,
    ci_log_fetcher: Callable[[str, int | str], str] | None = None,
    vercel_ci_fetcher: Callable[[str, str], tuple[list[dict[str, Any]], list[dict[str, Any]]]] | None = None,
    github_read_tools: GitHubReadTools | None = None,
    poll_repos: list[str] | None = None,
    poll_vercel_projects: list[str] | None = None,
    poll_interval_seconds: float | None = None,
    poll_since: str | None = None,
    llm_queue_cap: int | None = None,
    purge_interval_seconds: float = _DEFAULT_PURGE_INTERVAL_SECONDS,
    require_token_on_create: bool = True,
) -> FastAPI:
    """Create and configure the Aegis FastAPI application."""
    if require_token_on_create and not os.environ.get("AEGIS_API_TOKEN", ""):
        raise RuntimeError("AEGIS_API_TOKEN environment variable is required")

    cors_origins = _parse_cors_origins()
    resolved_db = db_path if db_path is not None else os.environ.get("AEGIS_DB_PATH", "aegis.db")
    resolved_checkpoint_db = _resolve_checkpoint_db_path(db_path, resolved_db, checkpoint_db_path)
    resolved_runbook_dir = (
        Path(runbooks_dir)
        if runbooks_dir is not None
        else Path(os.environ.get("AEGIS_RUNBOOK_DIR", _DEFAULT_RUNBOOK_DIR))
    )
    resolved_poll_repos = poll_repos if poll_repos is not None else _parse_poll_repos()
    resolved_poll_vercel = (
        poll_vercel_projects
        if poll_vercel_projects is not None
        else parse_vercel_projects_env(os.environ.get("AEGIS_POLL_VERCEL_PROJECTS", ""))
    )
    resolved_poll_interval = (
        poll_interval_seconds
        if poll_interval_seconds is not None
        else float(os.environ.get("AEGIS_POLL_INTERVAL_SECONDS", str(_DEFAULT_POLL_INTERVAL_SECONDS)))
    )
    resolved_poll_since = (
        poll_since.strip()
        if poll_since is not None
        else os.environ.get("AEGIS_POLL_SINCE", "").strip()
    ) or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    resolved_queue_cap = max(
        1,
        int(
            llm_queue_cap
            if llm_queue_cap is not None
            else os.environ.get("AEGIS_LLM_QUEUE_CAP", "10")
        ),
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if not os.environ.get("AEGIS_API_TOKEN", ""):
            raise RuntimeError("AEGIS_API_TOKEN environment variable is required")

        conn = init_store(resolved_db)
        audit_conn = conn if resolved_db == ":memory:" else init_audit_db(resolved_db)
        checkpoint_conn = init_checkpoint_db(resolved_checkpoint_db)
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

        checkpointer = SqliteSaver(checkpoint_conn)
        app.state.conn = conn
        app.state.audit_conn = audit_conn
        app.state.checkpoint_conn = checkpoint_conn
        app.state.retriever = retriever
        app.state.chunk_count = chunk_count
        app.state.retrieval_backend = retriever.backend
        app.state.checkpointer = checkpointer
        app.state.graph = build_graph(checkpointer)
        app.state.coords = {}
        app.state.raw_by_thread = {}
        app.state.bg_tasks = set()
        app.state.feed_subscribers = []
        app.state.feed_lock = threading.Lock()
        app.state.poll_adapters = {}
        app.state.poll_since = resolved_poll_since
        app.state.llm_queue_lock = threading.Lock()
        app.state.llm_queue_cond = threading.Condition(app.state.llm_queue_lock)
        app.state.llm_queue = []
        app.state.llm_worker_stop = False
        app.state.loop = asyncio.get_running_loop()

        def _llm_worker_loop() -> None:
            while True:
                with app.state.llm_queue_cond:
                    while not app.state.llm_queue and not app.state.llm_worker_stop:
                        app.state.llm_queue_cond.wait(timeout=0.5)
                    if app.state.llm_worker_stop and not app.state.llm_queue:
                        break
                    # Newest first (LIFO)
                    item = app.state.llm_queue.pop()
                tid_w, g_in_w, raw_w, fp_w, init_calls_w = item
                _run_graph_sync(tid_w, g_in_w, raw_w, fp_w, initial_llm_calls=init_calls_w)

        llm_worker_thread = threading.Thread(target=_llm_worker_loop, name="aegis-llm-worker", daemon=True)
        llm_worker_thread.start()

        async def _purge_loop() -> None:
            while True:
                await asyncio.sleep(purge_interval_seconds)
                purge_expired_normal_logs(conn)

        async def _poll_loop() -> None:
            loop = asyncio.get_running_loop()
            while True:
                try:
                    await asyncio.to_thread(_poll_once_sync, loop)
                except Exception:
                    logger.exception("Error in background poll loop")
                await asyncio.sleep(resolved_poll_interval)

        async def _ci_poll_loop() -> None:
            loop = asyncio.get_running_loop()
            while True:
                await asyncio.sleep(resolved_poll_interval)
                try:
                    await asyncio.to_thread(_poll_ci_once_sync, loop)
                except Exception:
                    logger.exception("Error in background CI poll loop")

        purge_task = asyncio.create_task(_purge_loop())
        poll_task = (
            asyncio.create_task(_poll_loop())
            if (resolved_poll_repos or resolved_poll_vercel)
            else None
        )
        ci_poll_task = asyncio.create_task(_ci_poll_loop())
        try:
            yield
        finally:
            purge_task.cancel()
            await asyncio.gather(purge_task, return_exceptions=True)
            ci_poll_task.cancel()
            await asyncio.gather(ci_poll_task, return_exceptions=True)
            if poll_task is not None:
                poll_task.cancel()
                await asyncio.gather(poll_task, return_exceptions=True)
            if app.state.bg_tasks:
                await asyncio.gather(*list(app.state.bg_tasks), return_exceptions=True)
            with app.state.llm_queue_cond:
                app.state.llm_worker_stop = True
                app.state.llm_queue_cond.notify_all()
            await asyncio.to_thread(llm_worker_thread.join, 5.0)
            with app.state.feed_lock:
                feed_subs = list(app.state.feed_subscribers)
            for _lp, q in feed_subs:
                try:
                    _lp.call_soon_threadsafe(q.put_nowait, None)
                except RuntimeError:
                    pass
            close_checkpoint_db(checkpoint_conn)
            if audit_conn is not conn:
                close_audit_db(audit_conn)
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
    make_vercel_adapter = vercel_adapter_factory or (lambda projs: VercelAdapter(projects=projs))
    fetch_ci_runs = ci_runs_fetcher or (
        lambda repo, head_sha: _default_ci_runs_fetcher(repo, head_sha, tools=github_read_tools)
    )
    fetch_ci_jobs = ci_jobs_fetcher or (
        lambda repo, run_id: _default_ci_jobs_fetcher(repo, run_id, tools=github_read_tools)
    )
    fetch_ci_log = ci_log_fetcher or (
        lambda repo, job_id: _default_ci_log_fetcher(repo, job_id, tools=github_read_tools)
    )
    fetch_vercel_ci = vercel_ci_fetcher or (
        lambda repo, head_sha: _default_vercel_ci_fetcher(repo, head_sha, tools=github_read_tools)
    )

    def _record_audit(
        tenant: str,
        actor: str,
        action: str,
        detail: str,
        *,
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        entry = append_audit(app.state.audit_conn, tenant, actor, action, detail)
        if thread_id:
            update_run_record(app.state.conn, thread_id, audit_head=entry["hash"])
        return entry

    def _get_coord(thread_id: str) -> _RunCoordinator:
        coords: dict[str, _RunCoordinator] = app.state.coords
        if thread_id not in coords:
            coords[thread_id] = _RunCoordinator()
        return coords[thread_id]

    def _broadcast_feed(event_type: str, data: dict[str, Any]) -> None:
        feed_lock: threading.Lock = app.state.feed_lock
        with feed_lock:
            subs = list(app.state.feed_subscribers)
        payload = dict(data)
        for loop, queue in subs:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, (event_type, payload))
            except RuntimeError:
                pass

    def _broadcast(
        coord: _RunCoordinator,
        ev_idx: int | None,
        ev_type: str | None,
        data: dict[str, Any] | None,
        *,
        thread_id: str | None = None,
    ) -> None:
        with coord.lock:
            subs = list(coord.subscribers)
        item = None if ev_type is None else (ev_idx, ev_type, data)
        for loop, queue in subs:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, item)
            except RuntimeError:
                pass
        if ev_type is not None and data is not None and thread_id is not None:
            _broadcast_feed(ev_type, {"thread_id": thread_id, **data})

    def _run_graph_sync(
        thread_id: str,
        graph_input: Any,
        raw: RawFailure,
        fp: str,
        initial_llm_calls: int = 0,
    ) -> None:
        conn: sqlite3.Connection = app.state.conn
        audit_conn: sqlite3.Connection = app.state.audit_conn
        graph = app.state.graph
        coord = _get_coord(thread_id)
        pending_terminal: tuple[str, dict[str, Any]] | None = None
        audit_tenant = raw.repo or raw.project
        observe_only = (raw.repo is None) or (not str(raw.commit_sha or "").strip())
        try:
            deps = make_deps(raw, audit_conn)
            deps.llm_calls = initial_llm_calls
            if not hasattr(deps, "max_llm_calls"):
                deps.max_llm_calls = 6
            if observe_only:
                deps.t_match = 2.0
                deps.t_partial = 2.0
                deps.tools = {}

                def _forbid_obs_pr(*_a, **_k):
                    raise RuntimeError("observe-only run cannot create PR")

                deps.github = SimpleNamespace(create_pr=_forbid_obs_pr)
            cfg = {"configurable": {"thread_id": thread_id, "deps": deps}}
            if hasattr(deps.github, "context_provider") and getattr(deps.github, "context_provider") is None:
                def _pr_ctx() -> dict[str, Any]:
                    cur_state = graph.get_state(cfg)
                    cur_vals = cur_state.values or {}
                    dx_cur = cur_vals.get("diagnosis") or {}
                    chunks_cur = cur_vals.get("chunks") or []
                    log_cur = cur_vals.get("log") or ""
                    verified_quotes = verify_grounding(dx_cur, chunks_cur, log_cur).verified if dx_cur else []
                    notes_files = {}
                    for note in cur_vals.get("notes") or []:
                        if isinstance(note, dict) and note.get("tool") == "read_file":
                            p = (note.get("args") or {}).get("path", "")
                            if p:
                                notes_files[p] = str(note.get("out", ""))
                    run_now = get_run_record(conn, thread_id) or {}
                    policy_cur = cur_vals.get("policy") or {}
                    risk_str = str(
                        policy_cur.get("tier")
                        or ("requires_human_approval" if policy_cur.get("requires_human_approval") else "auto")
                    )
                    orig_wf = str(run_now.get("orig_workflow") or "")
                    orig_jobs = json.loads(run_now.get("orig_jobs_json") or "[]")
                    ci_exp = (
                        f"Workflow `{orig_wf}` jobs {orig_jobs} pass on PR head SHA"
                        if orig_wf or orig_jobs
                        else "All original workflow jobs pass on PR head SHA"
                    )
                    return {
                        "fingerprint": fp,
                        "audit_head": run_now.get("audit_head") or get_audit_head(audit_conn),
                        "verified_quotes": verified_quotes,
                        "real_files": notes_files,
                        "allowed_prefixes": getattr(deps, "allowed_prefixes", None),
                        "base_branch": str(raw.head_branch or "").strip() or None,
                        "base_sha": str(raw.commit_sha or "").strip() or None,
                        "log_text": log_cur,
                        "confidence": dx_cur.get("confidence") if isinstance(dx_cur, dict) else None,
                        "risk": risk_str,
                        "ci_expectation": ci_exp,
                    }

                deps.github.context_provider = _pr_ctx
            pre_state = graph.get_state(cfg)
            with coord.lock:
                if not coord.events_log:
                    coord.events_log = list((pre_state.values or {}).get("trace", []))
            if observe_only and isinstance(graph_input, dict):
                obs_trace = {
                    "node": "observe_only",
                    "kind": "info",
                    "detail": "observe-only run (diagnose only, no PR): missing git repo or commit_sha",
                }
                with coord.lock:
                    obs_idx = len(coord.events_log)
                    coord.events_log.append(obs_trace)
                _broadcast(coord, obs_idx, "node", obs_trace)
                _record_audit(
                    audit_tenant,
                    "agent",
                    "OBSERVE_ONLY",
                    f"thread={thread_id} missing git repo or commit_sha",
                    thread_id=thread_id,
                )

            def _audit_node_delta(node_name: str, node_delta: dict[str, Any]) -> None:
                if node_name == "intake_guard" and node_delta.get("status") == "BLOCKED":
                    _record_audit(
                        audit_tenant,
                        "agent",
                        "INTAKE_BLOCKED",
                        f"thread={thread_id} {node_delta.get('reason', '')}".strip(),
                        thread_id=thread_id,
                    )
                elif node_name == "diagnose":
                    if node_delta.get("status") == "LLM_UNAVAILABLE":
                        err_reason = str(node_delta.get("reason") or "")[:500]
                        update_run_record(conn, thread_id, error_detail=err_reason)
                        _record_audit(
                            audit_tenant,
                            "agent",
                            "LLM_UNAVAILABLE",
                            f"thread={thread_id} {err_reason}".strip(),
                            thread_id=thread_id,
                        )
                    else:
                        _record_audit(
                            audit_tenant,
                            "agent",
                            "DIAGNOSE",
                            f"thread={thread_id} attempt={node_delta.get('diag_attempts', 1)}",
                            thread_id=thread_id,
                        )
                elif node_name == "verify":
                    if node_delta.get("status") == "ESCALATED":
                        _record_audit(
                            audit_tenant,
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
                            audit_tenant,
                            "agent",
                            act,
                            f"thread={thread_id} g_ok={g_ok} p_ok={p_ok}",
                            thread_id=thread_id,
                        )
                        if node_delta.get("status") == "BLOCKED":
                            _record_audit(
                                audit_tenant,
                                "agent",
                                "BLOCKED",
                                f"thread={thread_id} {node_delta.get('reason', '')}".strip(),
                                thread_id=thread_id,
                            )
                elif node_name == "policy":
                    dec = node_delta.get("decision", "")
                    _record_audit(
                        audit_tenant,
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
                        audit_tenant,
                        by,
                        act,
                        f"thread={thread_id}",
                        thread_id=thread_id,
                    )
                elif node_name == "open_pr":
                    pr_data = node_delta.get("pr") or {}
                    update_run_record(
                        conn,
                        thread_id,
                        pr_branch=str(pr_data.get("branch", "")),
                        pr_head_sha=str(pr_data.get("head_sha", "")),
                        pr_url=str(pr_data.get("url", "")),
                    )
                    _record_audit(
                        audit_tenant,
                        "agent",
                        "OPEN_PR",
                        f"thread={thread_id} branch={pr_data.get('branch', '')} dry_run={bool(pr_data.get('dry_run'))}",
                        thread_id=thread_id,
                    )
                elif node_name == "finalize":
                    st_val = str(node_delta.get("status", ""))
                    if st_val:
                        _record_audit(
                            audit_tenant,
                            "agent",
                            st_val,
                            f"thread={thread_id}",
                            thread_id=thread_id,
                        )

            last_step_perf = time.perf_counter()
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
                            now_perf = time.perf_counter()
                            item_ev = dict(trace_item)
                            if "ts" not in item_ev:
                                item_ev["ts"] = datetime.now(timezone.utc).isoformat()
                            if "elapsed_ms" not in item_ev:
                                item_ev["elapsed_ms"] = round((now_perf - last_step_perf) * 1000.0, 1)
                            last_step_perf = now_perf
                            with coord.lock:
                                idx = len(coord.events_log)
                                coord.events_log.append(item_ev)
                                subs = list(coord.subscribers)
                            for loop, queue in subs:
                                try:
                                    loop.call_soon_threadsafe(queue.put_nowait, (idx, "node", item_ev))
                                except RuntimeError:
                                    pass
                            _broadcast_feed("node", {"thread_id": thread_id, **item_ev})

            st = graph.get_state(cfg)
            values = st.values or {}
            used_calls = int(getattr(deps, "llm_calls", 0))
            p_tokens = int(getattr(getattr(deps, "llm", None), "total_prompt_tokens", 0) or 0)
            c_tokens = int(getattr(getattr(deps, "llm", None), "total_completion_tokens", 0) or 0)
            dx = values.get("diagnosis")
            pr_info = values.get("pr") or {}
            if not st.interrupts:
                final_status = str(values.get("status") or "DONE")
                update_run_record(
                    conn,
                    thread_id,
                    status=final_status,
                    llm_calls=used_calls,
                    prompt_tokens=p_tokens,
                    completion_tokens=c_tokens,
                    diagnosis=dx,
                    pr_branch=str(pr_info.get("branch", "")),
                    pr_head_sha=str(pr_info.get("head_sha", "")),
                    pr_url=str(pr_info.get("url", "")),
                )
                if final_status == "VERIFIED" and fp and dx and not observe_only and raw.repo:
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
                    prompt_tokens=p_tokens,
                    completion_tokens=c_tokens,
                    diagnosis=dx,
                    pr_branch=str(pr_info.get("branch", "")),
                    pr_head_sha=str(pr_info.get("head_sha", "")),
                    pr_url=str(pr_info.get("url", "")),
                )
        except Exception as exc:
            exc_name = type(exc).__name__
            err_msg = str(exc)[:500]
            logger.exception("Unhandled exception in run thread=%s (%s)", thread_id, exc_name)
            try:
                update_run_record(conn, thread_id, status="FAILED", error_detail=f"{exc_name}: {err_msg}"[:500])
                _record_audit(
                    audit_tenant,
                    "agent",
                    "RUN_FAILED",
                    f"thread={thread_id} {exc_name}",
                    thread_id=thread_id,
                )
            except Exception:
                logger.exception("Failed persisting failure state for thread=%s", thread_id)
            pending_terminal = ("done", {"status": "FAILED", "error": exc_name})
        finally:
            with coord.lock:
                coord.running = False
            if pending_terminal is not None:
                _broadcast(coord, None, pending_terminal[0], pending_terminal[1], thread_id=thread_id)
            _broadcast(coord, None, None, None)

    def _spawn_graph_task(
        thread_id: str,
        graph_input: Any,
        raw: RawFailure,
        fp: str,
        initial_llm_calls: int = 0,
    ) -> None:
        dropped: list[tuple[str, RawFailure]] = []
        with app.state.llm_queue_cond:
            app.state.llm_queue.append((thread_id, graph_input, raw, fp, initial_llm_calls))
            while len(app.state.llm_queue) > resolved_queue_cap:
                drop_idx = next(
                    (i for i, it in enumerate(app.state.llm_queue) if isinstance(it[1], dict)),
                    None,
                )
                if drop_idx is None:
                    break
                dropped_item = app.state.llm_queue.pop(drop_idx)
                dropped.append((dropped_item[0], dropped_item[2]))
            app.state.llm_queue_cond.notify()

        for drop_tid, drop_raw in dropped:
            update_run_record(
                app.state.conn,
                drop_tid,
                status="skipped_backlog",
                error_detail="skipped due to global LLM backlog cap",
            )
            _record_audit(
                drop_raw.repo or drop_raw.project,
                "poller",
                "SKIPPED_BACKLOG",
                f"thread={drop_tid} run={drop_raw.failure_id}",
                thread_id=drop_tid,
            )
            coord = _get_coord(drop_tid)
            with coord.lock:
                coord.running = False
            _broadcast(coord, None, "done", {"status": "skipped_backlog"}, thread_id=drop_tid)
            _broadcast(coord, None, None, None)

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
        repo_key = raw.repo or ""
        audit_tenant = raw.repo or raw.project
        if dedupe and has_seen_failure(conn, raw.source, repo_key, raw.failure_id):
            return None

        normalized_log = normalize_log(raw.log)
        raw_norm = replace(raw, log=normalized_log)
        redacted_log = redact_secrets(normalized_log)
        fp = fingerprint(redacted_log, raw_norm.step) if is_candidate(raw_norm) else ""
        real_files: dict[str, str] | None = None
        cached_chunks: list[dict[str, Any]] | None = None
        if fp and raw_norm.repo:
            existing = get_incident_by_fingerprint(conn, fp)
            if existing is not None:
                cached_chunks = existing.get("chunks")
                edit_paths = [str(e.get("path", "")) for e in existing.get("edits", []) if e.get("path")]
                real_files = real_files_fetcher(raw_norm.repo, raw_norm.commit_sha, edit_paths)

        decision, reason, incident, clean_log = triage_for_diagnosis(
            raw_norm,
            conn,
            real_files=real_files,
            chunks=cached_chunks,
        )

        if decision == "IGNORE_NORMAL":
            _record_audit(
                audit_tenant,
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
                repo=repo_key,
                failure_id=raw.failure_id,
                fingerprint=fp,
                status="CACHE_HIT",
                llm_calls=0,
                saved_llm_calls=saved_calls,
                diagnosis=incident["diagnosis"],
            )
            entry = _record_audit(
                audit_tenant,
                actor,
                "TRIAGE_CACHE_HIT",
                f"thread={thread_id} run={raw.failure_id} fp={fp[:12]}",
                thread_id=thread_id,
            )
            _broadcast_feed(
                "run_created",
                {
                    "thread_id": thread_id,
                    "source": raw.source,
                    "repo": repo_key,
                    "failure_id": raw.failure_id,
                    "status": "CACHE_HIT",
                },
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
            repo=repo_key,
            failure_id=raw.failure_id,
            fingerprint=fp,
            status="RUNNING",
            orig_workflow=raw.workflow_id or raw.workflow_name or raw.step,
            orig_jobs=list(raw.job_names),
        )
        entry = _record_audit(
            audit_tenant,
            actor,
            "TRIAGE_NOVEL",
            f"thread={thread_id} run={raw.failure_id} fp={fp[:12]}",
            thread_id=thread_id,
        )
        _broadcast_feed(
            "run_created",
            {
                "thread_id": thread_id,
                "source": raw.source,
                "repo": repo_key,
                "failure_id": raw.failure_id,
                "status": "RUNNING",
            },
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
        graph_input = {
            "run_id": raw.failure_id,
            "tenant": audit_tenant,
            "step": raw.step,
            "raw_log": compacted_log,
        }
        if loop is not None:
            loop.call_soon_threadsafe(_spawn_graph_task, thread_id, graph_input, raw_clean, fp, 0)
        else:
            _spawn_graph_task(thread_id, graph_input, raw_clean, fp, initial_llm_calls=0)
        return {"thread_id": thread_id, "status": "RUNNING", "audit_head": entry["hash"]}

    def _try_resume_await_ci(
        row: dict[str, Any],
        candidate_run: dict[str, Any],
        candidate_jobs: list[dict[str, Any]],
        *,
        inline_log: str = "",
        actor: str = "ci",
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> tuple[bool, str]:
        tid = row["thread_id"]
        cand_sha = str(candidate_run.get("head_sha") or "")
        cand_wf_name = str(candidate_run.get("name") or "")
        cand_wf_id = str(candidate_run.get("workflow_id") or "")
        cand_conclusion = str(candidate_run.get("conclusion") or "failure").lower()
        cand_job_names = [str(j.get("name") or "") for j in candidate_jobs if j.get("name")]

        matched, reason = ci_run_matches_expected(
            expected_head_sha=str(row.get("pr_head_sha") or ""),
            expected_workflow=str(row.get("orig_workflow") or ""),
            expected_jobs=json.loads(row.get("orig_jobs_json") or "[]"),
            candidate_head_sha=cand_sha,
            candidate_workflow_name=cand_wf_name,
            candidate_workflow_id=cand_wf_id,
            candidate_job_names=cand_job_names,
        )
        if not matched:
            logger.info("Ignoring CI run for thread=%s: %s", tid, reason)
            return False, reason

        coord = _get_coord(tid)
        cfg = {"configurable": {"thread_id": tid}}
        with coord.lock:
            if coord.running:
                return False, "run is currently executing"
            st = app.state.graph.get_state(cfg)
            if not st.interrupts:
                return False, "run is not interrupted"
            intr = st.interrupts[0]
            kind, intr_payload = _extract_interrupt_payload(intr)
            if kind != "await_ci" or intr_payload.get("branch") != row["pr_branch"]:
                return False, "branch or interrupt kind mismatch"
            intr_id = str(getattr(intr, "id", "") or f"await_ci:{len((st.values or {}).get('trace', []))}")
            if intr_id in coord.resumed_interrupt_ids:
                return False, "interrupt already resumed"
            coord.resumed_interrupt_ids.add(intr_id)
            coord.running = True

        ci_log_tail = ""
        if cand_conclusion != "success":
            raw_ci_log = inline_log
            if not raw_ci_log:
                failing_job = next(
                    (
                        j
                        for j in candidate_jobs
                        if str(j.get("conclusion") or "").lower() in {"failure", "timed_out", "startup_failure"}
                        and j.get("id") is not None
                    ),
                    None,
                )
                if failing_job is not None:
                    raw_ci_log = fetch_ci_log(row["repo"], failing_job["id"])
            ci_log_tail = redact_secrets(normalize_log(raw_ci_log))[-1500:]

        conn: sqlite3.Connection = app.state.conn
        audit_action = "WEBHOOK_RESUMED" if actor == "github_webhook" else "CI_RESUMED"
        _record_audit(
            row["repo"],
            actor,
            audit_action,
            f"thread={tid} conclusion={cand_conclusion} sha={cand_sha[:12]}",
            thread_id=tid,
        )
        raw, fp = _get_raw_for_thread(tid, row)
        update_run_record(conn, tid, status="RUNNING")
        cmd = Command(resume={"conclusion": cand_conclusion, "log": ci_log_tail})
        if loop is not None:
            loop.call_soon_threadsafe(_spawn_graph_task, tid, cmd, raw, fp, int(row["llm_calls"]))
        else:
            _spawn_graph_task(tid, cmd, raw, fp, initial_llm_calls=int(row["llm_calls"]))
        return True, cand_conclusion

    def _try_resume_vercel_ci(
        row: dict[str, Any],
        head_sha: str,
        *,
        statuses: list[dict[str, Any]] = (),  # type: ignore[assignment]
        check_runs: list[dict[str, Any]] = (),  # type: ignore[assignment]
        inline_log: str = "",
        actor: str = "ci",
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> tuple[bool, str]:
        tid = row["thread_id"]
        if str(row.get("source") or "") != "vercel":
            return False, "source is not vercel"
        expected_sha = str(row.get("pr_head_sha") or "")
        if not expected_sha or head_sha != expected_sha:
            return False, f"head_sha mismatch: expected {expected_sha!r}, got {head_sha!r}"
        matched, conclusion = vercel_status_matches_expected(
            statuses=statuses,
            check_runs=check_runs,
        )
        if not matched:
            return False, conclusion

        coord = _get_coord(tid)
        cfg = {"configurable": {"thread_id": tid}}
        with coord.lock:
            if coord.running:
                return False, "run is currently executing"
            st = app.state.graph.get_state(cfg)
            if not st.interrupts:
                return False, "run is not interrupted"
            intr = st.interrupts[0]
            kind, intr_payload = _extract_interrupt_payload(intr)
            if kind != "await_ci" or intr_payload.get("branch") != row["pr_branch"]:
                return False, "branch or interrupt kind mismatch"
            intr_id = str(getattr(intr, "id", "") or f"await_ci:{len((st.values or {}).get('trace', []))}")
            if intr_id in coord.resumed_interrupt_ids:
                return False, "interrupt already resumed"
            coord.resumed_interrupt_ids.add(intr_id)
            coord.running = True

        ci_log_tail = "" if conclusion == "success" else redact_secrets(normalize_log(inline_log))[-1500:]
        conn: sqlite3.Connection = app.state.conn
        audit_action = "WEBHOOK_RESUMED" if actor == "github_webhook" else "CI_RESUMED"
        _record_audit(
            row["repo"],
            actor,
            audit_action,
            f"thread={tid} source=vercel conclusion={conclusion} sha={head_sha[:12]}",
            thread_id=tid,
        )
        raw, fp = _get_raw_for_thread(tid, row)
        update_run_record(conn, tid, status="RUNNING")
        cmd = Command(resume={"conclusion": conclusion, "log": ci_log_tail})
        if loop is not None:
            loop.call_soon_threadsafe(_spawn_graph_task, tid, cmd, raw, fp, int(row["llm_calls"]))
        else:
            _spawn_graph_task(tid, cmd, raw, fp, initial_llm_calls=int(row["llm_calls"]))
        return True, conclusion

    def _poll_ci_once_sync(loop: asyncio.AbstractEventLoop | None = None) -> int:
        conn: sqlite3.Connection = app.state.conn
        resumed = 0
        for row in list_runs_by_status(conn, "AWAITING_CI"):
            head_sha = str(row.get("pr_head_sha") or "")
            if not head_sha or not row.get("repo"):
                continue
            if str(row.get("source") or "") == "vercel":
                try:
                    statuses, check_runs = fetch_vercel_ci(row["repo"], head_sha)
                except Exception as exc:
                    logger.info("Failed fetching Vercel CI status for thread=%s: %s", row["thread_id"], exc)
                    continue
                ok, _reason = _try_resume_vercel_ci(
                    row,
                    head_sha,
                    statuses=statuses,
                    check_runs=check_runs,
                    actor="ci_poller",
                    loop=loop,
                )
                if ok:
                    resumed += 1
                continue

            for run in fetch_ci_runs(row["repo"], head_sha):
                if str(run.get("status") or "completed").lower() != "completed":
                    continue
                run_id = run.get("id")
                jobs = fetch_ci_jobs(row["repo"], run_id) if run_id is not None else []
                ok, _reason = _try_resume_await_ci(
                    row,
                    run,
                    jobs,
                    actor="ci_poller",
                    loop=loop,
                )
                if ok:
                    resumed += 1
                    break
        return resumed

    _poll_lock = threading.Lock()

    def _poll_once_sync(loop: asyncio.AbstractEventLoop | None = None) -> None:
        with _poll_lock:
            app.state.last_poll_error = None
            for repo in resolved_poll_repos:
                try:
                    adapter = app.state.poll_adapters.get(repo)
                    if adapter is None:
                        adapter = make_adapter(repo)
                        app.state.poll_adapters[repo] = adapter
                    for raw in adapter.fetch_failures(since=app.state.poll_since):
                        _ingest_and_route(raw, "poller", dedupe=True, loop=loop)
                except Exception as exc:
                    app.state.last_poll_error = str(exc)
                    logger.warning("GitHub poll failed for %s: %s", repo, exc)
            if resolved_poll_vercel:
                try:
                    v_adapter = make_vercel_adapter(resolved_poll_vercel)
                    for raw in v_adapter.fetch_failures():
                        _ingest_and_route(raw, "poller", dedupe=True, loop=loop)
                except VercelAPIError as exc:
                    app.state.last_poll_error = str(exc)
                    logger.warning("Vercel poll failed cleanly (no LLM call): %s", exc)
                except Exception as exc:
                    app.state.last_poll_error = str(exc)
                    logger.warning("Vercel poll error: %s", exc)
            if resolved_poll_repos or resolved_poll_vercel:
                _poll_ci_once_sync(loop=loop)

    app.state.poll_once = _poll_once_sync
    app.state.poll_ci_once = _poll_ci_once_sync

    @app.post("/runs")
    async def create_run(
        req: RunCreateRequest,
        actor: str = Depends(require_bearer_auth),
    ) -> dict[str, Any]:
        target = (req.project if req.source == "vercel" else req.repo) or req.repo or req.project
        if not target:
            raise HTTPException(status_code=422, detail="repo or project is required")
        try:
            raw = failure_fetcher(req.source, target, req.failure_id)
        except VercelAPIError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        result = _ingest_and_route(raw, actor, dedupe=False)
        assert result is not None
        return result

    @app.get("/runs")
    async def get_runs(
        _actor: str = Depends(require_bearer_auth),
    ) -> dict[str, Any]:
        rows = list_runs(app.state.conn)
        items: list[dict[str, Any]] = []
        for row in rows:
            dx = json.loads(row.get("diagnosis_json") or "{}")
            conf = dx.get("confidence")
            if conf is None:
                try:
                    st = app.state.graph.get_state({"configurable": {"thread_id": row["thread_id"]}})
                    conf = (st.values or {}).get("top_score")
                except Exception:
                    conf = None
            items.append(
                {
                    "id": row["thread_id"],
                    "failure_id": row["failure_id"],
                    "status": row["status"],
                    "repo": row["repo"],
                    "branch": row.get("pr_branch") or "",
                    "created": row["created_at"],
                    "confidence": conf,
                    "awaiting_approval": row["status"] == "AWAITING_APPROVAL",
                    "prompt_tokens": int(row.get("prompt_tokens") or 0),
                    "completion_tokens": int(row.get("completion_tokens") or 0),
                    "error_detail": row.get("error_detail") or "",
                }
            )
        return {"runs": items}

    @app.get("/runs/{thread_id}")
    async def get_run(
        thread_id: str,
        _actor: str = Depends(require_bearer_auth),
    ) -> dict[str, Any]:
        run_row = get_run_record(app.state.conn, thread_id)
        if run_row is None:
            raise HTTPException(status_code=404, detail="Run not found")
        diagnosis = json.loads(run_row["diagnosis_json"] or "{}")
        log_text = ""
        grounding: dict[str, Any] | None = None
        try:
            st = app.state.graph.get_state({"configurable": {"thread_id": thread_id}})
            values = st.values or {}
        except Exception:
            values = {}
        if values:
            if not diagnosis and isinstance(values.get("diagnosis"), dict):
                diagnosis = values["diagnosis"]
            full_log = str(values.get("log") or "")
            chunks = list(values.get("chunks") or [])
            max_log_chars = 120_000
            log_text = full_log[:max_log_chars]
            if diagnosis:
                gr = verify_grounding(diagnosis, chunks, full_log)
                verified = [
                    {"source": src, "chunk_id": cid, "quote": q, "verified": True, "reason": ""}
                    for src, cid, q in gr.verified
                ]
                verified_keys = {(src, cid, q) for src, cid, q in gr.verified}
                quotes = list(verified)
                for citation in diagnosis.get("citations") or []:
                    if not isinstance(citation, dict):
                        continue
                    quote = str(citation.get("quote") or "")
                    cid = citation.get("chunk_id")
                    if ("runbook", cid, quote) in verified_keys:
                        continue
                    single = verify_grounding({"citations": [citation]}, chunks, full_log)
                    reasons = single.failed or single.dropped
                    quotes.append(
                        {
                            "source": "runbook",
                            "chunk_id": cid,
                            "quote": quote,
                            "verified": False,
                            "reason": str(reasons[0]) if reasons else "not verified",
                        }
                    )
                for item in diagnosis.get("log_evidence") or []:
                    if not isinstance(item, dict):
                        continue
                    quote = str(item.get("quote") or "")
                    if ("log", None, quote) in verified_keys:
                        continue
                    single = verify_grounding({"log_evidence": [item]}, chunks, full_log)
                    reasons = single.failed or single.dropped
                    quotes.append(
                        {
                            "source": "log",
                            "chunk_id": None,
                            "quote": quote,
                            "verified": False,
                            "reason": str(reasons[0]) if reasons else "not verified",
                        }
                    )
                grounding = {
                    "ok": gr.ok,
                    "verified": len(gr.verified),
                    "failed": list(gr.failed),
                    "dropped": list(gr.dropped),
                    "quotes": quotes,
                }
        return {
            **run_row,
            "diagnosis": diagnosis,
            "log_text": log_text,
            "log_truncated": bool(values and len(str(values.get("log") or "")) > len(log_text)),
            "grounding": grounding,
        }

    @app.get("/runs/{thread_id}/audit")
    async def get_run_audit(
        thread_id: str,
        _actor: str = Depends(require_bearer_auth),
    ) -> dict[str, Any]:
        conn: sqlite3.Connection = app.state.conn
        audit_conn: sqlite3.Connection = app.state.audit_conn
        run_row = get_run_record(conn, thread_id)
        if run_row is None:
            raise HTTPException(status_code=404, detail="Run not found")
        valid, broken = verify_audit_chain(audit_conn)
        entries = get_audit_entries(audit_conn, thread_id=thread_id)
        return {
            "thread_id": thread_id,
            "valid": valid,
            "broken": broken,
            "head_hash": run_row.get("audit_head") or get_audit_head(audit_conn),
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
                    history_trace = _stamp_history_trace(
                        app.state.graph, cfg, list((st.values or {}).get("trace", []))
                    )
                is_running = coord.running
                min_live_idx = len(history_trace)
                if is_running:
                    coord.subscribers.append((loop, queue))

            try:
                for trace_item in history_trace:
                    yield _format_sse("node", trace_item)

                if not is_running:
                    latest_row = get_run_record(conn, thread_id) or run_row
                    if latest_row["status"] == "FAILED":
                        yield _format_sse("done", {"status": "FAILED"})
                    elif st.interrupts:
                        kind, payload = _extract_interrupt_payload(st.interrupts[0])
                        yield _format_sse("interrupt", {"kind": kind, "payload": payload})
                    else:
                        final_status = str((st.values or {}).get("status") or latest_row["status"])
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

    @app.get("/feed")
    async def stream_global_feed(
        _actor: str = Depends(require_bearer_auth),
    ) -> StreamingResponse:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
        feed_lock: threading.Lock = app.state.feed_lock
        with feed_lock:
            app.state.feed_subscribers.append((loop, queue))

        async def _feed_gen():
            yield ": connected\n\n"
            try:
                while True:
                    item = await queue.get()
                    if item is None:
                        break
                    ev_type, ev_data = item
                    yield _format_sse(ev_type, ev_data)
            finally:
                with feed_lock:
                    app.state.feed_subscribers = [
                        (lp, q) for lp, q in app.state.feed_subscribers if q is not queue
                    ]

        return StreamingResponse(_feed_gen(), media_type="text/event-stream")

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

        if x_github_event and x_github_event not in {"workflow_run", "status", "check_run"}:
            return {"status": "ignored", "event": x_github_event}

        payload = json.loads(raw_body.decode("utf-8"))
        conn: sqlite3.Connection = app.state.conn
        candidates = list_runs_by_status(conn, "AWAITING_CI")
        repo = str((payload.get("repository") or {}).get("full_name") or "")

        if x_github_event in {"status", "check_run"}:
            if x_github_event == "status":
                sha = str(payload.get("sha") or "")
                statuses_ev = [{"context": payload.get("context") or "", "state": payload.get("state") or ""}]
                check_runs_ev: list[dict[str, Any]] = []
                log_txt = str(payload.get("description") or "")
            else:
                cr = payload.get("check_run") or {}
                if str(payload.get("action") or "") != "completed":
                    return {"status": "ignored", "action": payload.get("action")}
                sha = str(cr.get("head_sha") or "")
                statuses_ev = []
                check_runs_ev = [cr]
                log_txt = str((cr.get("output") or {}).get("summary") or "")

            matched_thread: str | None = None
            last_reason = "no matching Vercel thread awaiting CI"
            for row in candidates:
                if repo and row["repo"] != repo:
                    continue
                ok, reason = _try_resume_vercel_ci(
                    row,
                    sha,
                    statuses=statuses_ev,
                    check_runs=check_runs_ev,
                    inline_log=log_txt,
                    actor="github_webhook",
                )
                if ok:
                    matched_thread = row["thread_id"]
                    return {"status": "resumed", "thread_id": matched_thread, "conclusion": reason}
                last_reason = reason
            return {"status": "ignored", "reason": last_reason}

        wf = payload.get("workflow_run") or {}
        action = payload.get("action") or wf.get("status")
        if action != "completed":
            return {"status": "ignored", "action": action}

        branch = str(wf.get("head_branch") or "")
        conclusion = str(wf.get("conclusion") or "failure")
        ci_log = str(payload.get("log") or "")
        wf_run_id = wf.get("id")

        matched_thread = None
        last_reason = "no matching thread awaiting CI"
        for row in candidates:
            if row["pr_branch"] != branch:
                continue
            if repo and row["repo"] != repo:
                continue
            inline_jobs = payload.get("jobs") if payload.get("jobs") is not None else wf.get("jobs")
            if inline_jobs is not None:
                cand_jobs = list(inline_jobs)
            elif wf_run_id is not None:
                try:
                    cand_jobs = fetch_ci_jobs(row["repo"], wf_run_id)
                except Exception as exc:
                    logger.info("Failed to fetch jobs for CI run %s: %s", wf_run_id, exc)
                    cand_jobs = []
            else:
                cand_jobs = []

            ok, reason = _try_resume_await_ci(
                row,
                wf,
                cand_jobs,
                inline_log=ci_log,
                actor="github_webhook",
            )
            if ok:
                matched_thread = row["thread_id"]
                break
            last_reason = reason

        if matched_thread is None:
            return {"status": "ignored", "reason": last_reason}

        return {
            "status": "resumed",
            "thread_id": matched_thread,
            "conclusion": conclusion,
        }

    @app.get("/health")
    async def health() -> dict[str, Any]:
        write_enabled = os.environ.get("AEGIS_ALLOW_WRITE", "").strip() == "1" and bool(_allowed_write_repos())
        return {
            "status": "ok",
            "retrieval_backend": app.state.retrieval_backend,
            "chunk_count": app.state.chunk_count,
            "llm_mode": resolve_llm_mode(),
            "model_configured": bool(os.environ.get("LLM_MODEL", "").strip()),
            "write_enabled": write_enabled,
        }

    @app.get("/graph")
    async def get_graph_structure(_actor: str = Depends(require_bearer_auth)) -> dict[str, Any]:
        drawable = app.state.graph.get_graph()
        nodes = [
            {
                "id": node_id,
                "type": "special" if node_id in {"__start__", "__end__"} else "node",
            }
            for node_id in drawable.nodes
        ]
        edges = [
            {
                "source": edge.source,
                "target": edge.target,
                "conditional": bool(edge.conditional),
            }
            for edge in drawable.edges
        ]
        return {"nodes": nodes, "edges": edges}

    @app.get("/evals")
    async def get_evals(_actor: str = Depends(require_bearer_auth)) -> dict[str, Any]:
        return build_evals_payload()

    @app.get("/security-lab")
    async def get_security_lab(_actor: str = Depends(require_bearer_auth)) -> dict[str, Any]:
        return build_security_lab_payload()

    @app.get("/metrics")
    async def metrics(_actor: str = Depends(require_bearer_auth)) -> dict[str, Any]:
        return get_metrics(app.state.conn)

    return app


app = create_app(require_token_on_create=False)
