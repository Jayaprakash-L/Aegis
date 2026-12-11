"""SQLite persistence for normal logs (TTL), failures, incidents, runs, metrics, and LangGraph checkpoints."""
from __future__ import annotations

import json
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    get_checkpoint_metadata,
)
from langgraph.checkpoint.memory import InMemorySaver

from .audit import configure_sqlite, ensure_audit_table, get_conn_lock, release_conn_lock

DEFAULT_NORMAL_LOG_TTL_HOURS = 24
DEFAULT_CHECKPOINT_DB = "aegis_checkpoints.db"
_STORE_LOCK = threading.RLock()
_CHECKPOINT_LOCK = threading.RLock()


@contextmanager
def _locked_tx(conn: sqlite3.Connection, lock: threading.RLock | None = None) -> Iterator[None]:
    """Serialize SQLite transactions per connection (and optional lock) without nesting errors."""
    conn_lock = get_conn_lock(conn)
    with conn_lock:
        if conn.in_transaction:
            sp = "aegis_sp"
            conn.execute(f"SAVEPOINT {sp}")
            try:
                yield
            except Exception:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                conn.execute(f"RELEASE SAVEPOINT {sp}")
                raise
            else:
                conn.execute(f"RELEASE SAVEPOINT {sp}")
        else:
            try:
                yield
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise
            else:
                if conn.in_transaction:
                    conn.commit()


@contextmanager
def sqlite_tx(conn: sqlite3.Connection) -> Iterator[None]:
    """Serialize store SQLite transactions per connection."""
    with _locked_tx(conn):
        yield


def _utc_now(now: datetime | None = None) -> datetime:
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _fmt_iso(dt: datetime) -> str:
    return _utc_now(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def init_store(db_path: str = ":memory:") -> sqlite3.Connection:
    """Open dedicated store SQLite connection with WAL and initialize store tables."""
    with _STORE_LOCK:
        conn = sqlite3.connect(db_path, check_same_thread=False, timeout=15.0)
        conn.row_factory = sqlite3.Row
        configure_sqlite(conn)
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS normal_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                project TEXT NOT NULL,
                log_id TEXT NOT NULL,
                redacted_log TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS failures (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                project TEXT NOT NULL,
                failure_id TEXT NOT NULL,
                repo TEXT NOT NULL,
                commit_sha TEXT NOT NULL,
                step TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                redacted_log TEXT NOT NULL,
                route TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS incidents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fingerprint TEXT NOT NULL UNIQUE,
                source TEXT NOT NULL,
                project TEXT NOT NULL,
                step TEXT NOT NULL,
                diagnosis_json TEXT NOT NULL,
                edits_json TEXT NOT NULL,
                verified_at TEXT NOT NULL,
                hit_count INTEGER NOT NULL DEFAULT 0,
                llm_calls INTEGER NOT NULL DEFAULT 3
            );

            CREATE TABLE IF NOT EXISTS runs (
                thread_id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                repo TEXT NOT NULL,
                failure_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                llm_calls INTEGER NOT NULL DEFAULT 0,
                saved_llm_calls INTEGER NOT NULL DEFAULT 0,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                error_detail TEXT NOT NULL DEFAULT '',
                diagnosis_json TEXT NOT NULL DEFAULT '{}',
                pr_branch TEXT NOT NULL DEFAULT '',
                pr_head_sha TEXT NOT NULL DEFAULT '',
                pr_url TEXT NOT NULL DEFAULT '',
                orig_workflow TEXT NOT NULL DEFAULT '',
                orig_jobs_json TEXT NOT NULL DEFAULT '[]',
                audit_head TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS store_stats (
                key TEXT PRIMARY KEY,
                value INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS lg_checkpoints (
                thread_id TEXT NOT NULL,
                checkpoint_ns TEXT NOT NULL,
                checkpoint_id TEXT NOT NULL,
                cp_type TEXT NOT NULL,
                cp_data BLOB NOT NULL,
                meta_type TEXT NOT NULL,
                meta_data BLOB NOT NULL,
                parent_id TEXT,
                PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
            );

            CREATE TABLE IF NOT EXISTS lg_writes (
                thread_id TEXT NOT NULL,
                checkpoint_ns TEXT NOT NULL,
                checkpoint_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                write_idx INTEGER NOT NULL,
                channel TEXT NOT NULL,
                val_type TEXT NOT NULL,
                val_data BLOB NOT NULL,
                task_path TEXT NOT NULL,
                PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, write_idx)
            );

            CREATE TABLE IF NOT EXISTS lg_blobs (
                thread_id TEXT NOT NULL,
                checkpoint_ns TEXT NOT NULL,
                channel TEXT NOT NULL,
                version_json TEXT NOT NULL,
                val_type TEXT NOT NULL,
                val_data BLOB NOT NULL,
                PRIMARY KEY (thread_id, checkpoint_ns, channel, version_json)
            );
            """
        )
        with sqlite_tx(conn):
            conn.execute(
                "INSERT OR IGNORE INTO store_stats (key, value) VALUES ('normal_logs_purged', 0)"
            )
        ensure_audit_table(conn)
        existing_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(runs)").fetchall()
        }
        if "prompt_tokens" not in existing_cols:
            conn.execute("ALTER TABLE runs ADD COLUMN prompt_tokens INTEGER NOT NULL DEFAULT 0")
        if "completion_tokens" not in existing_cols:
            conn.execute("ALTER TABLE runs ADD COLUMN completion_tokens INTEGER NOT NULL DEFAULT 0")
        if "error_detail" not in existing_cols:
            conn.execute("ALTER TABLE runs ADD COLUMN error_detail TEXT NOT NULL DEFAULT ''")
        conn.commit()
        return conn


def close_store(conn: sqlite3.Connection) -> None:
    """Close SQLite connection safely under its connection lock."""
    with get_conn_lock(conn):
        conn.close()
    release_conn_lock(conn)


def _ensure_checkpoint_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS lg_checkpoints (
            thread_id TEXT NOT NULL,
            checkpoint_ns TEXT NOT NULL,
            checkpoint_id TEXT NOT NULL,
            cp_type TEXT NOT NULL,
            cp_data BLOB NOT NULL,
            meta_type TEXT NOT NULL,
            meta_data BLOB NOT NULL,
            parent_id TEXT,
            PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
        );

        CREATE TABLE IF NOT EXISTS lg_writes (
            thread_id TEXT NOT NULL,
            checkpoint_ns TEXT NOT NULL,
            checkpoint_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            write_idx INTEGER NOT NULL,
            channel TEXT NOT NULL,
            val_type TEXT NOT NULL,
            val_data BLOB NOT NULL,
            task_path TEXT NOT NULL,
            PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, write_idx)
        );

        CREATE TABLE IF NOT EXISTS lg_blobs (
            thread_id TEXT NOT NULL,
            checkpoint_ns TEXT NOT NULL,
            channel TEXT NOT NULL,
            version_json TEXT NOT NULL,
            val_type TEXT NOT NULL,
            val_data BLOB NOT NULL,
            PRIMARY KEY (thread_id, checkpoint_ns, channel, version_json)
        );
        """
    )


def init_checkpoint_db(db_path: str = DEFAULT_CHECKPOINT_DB) -> sqlite3.Connection:
    """Open a dedicated SQLite connection for LangGraph checkpoints with WAL and busy_timeout."""
    with _CHECKPOINT_LOCK:
        conn = sqlite3.connect(db_path, check_same_thread=False, timeout=15.0)
        conn.row_factory = sqlite3.Row
        configure_sqlite(conn)
        _ensure_checkpoint_tables(conn)
        return conn


def close_checkpoint_db(conn: sqlite3.Connection) -> None:
    """Close a checkpoint SQLite connection safely under its connection lock."""
    with get_conn_lock(conn):
        conn.close()
    release_conn_lock(conn)


def save_normal_log(
    conn: sqlite3.Connection,
    source: str,
    project: str,
    log_id: str,
    redacted_log: str,
    *,
    ttl_hours: float = DEFAULT_NORMAL_LOG_TTL_HOURS,
    now: datetime | None = None,
) -> int:
    """Store a redacted normal log with a TTL expiry timestamp."""
    ts = _utc_now(now)
    expires = ts + timedelta(hours=ttl_hours)
    with sqlite_tx(conn):
        cur = conn.execute(
            """
            INSERT INTO normal_logs (source, project, log_id, redacted_log, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (source, project, log_id, redacted_log, _fmt_iso(ts), _fmt_iso(expires)),
        )
        return int(cur.lastrowid)


def purge_expired_normal_logs(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
) -> int:
    """Delete expired rows from normal_logs only and record purged count; incidents are never deleted."""
    cutoff = _fmt_iso(_utc_now(now))
    with sqlite_tx(conn):
        cur = conn.execute("DELETE FROM normal_logs WHERE expires_at <= ?", (cutoff,))
        deleted = int(cur.rowcount or 0)
        if deleted > 0:
            conn.execute(
                "UPDATE store_stats SET value = value + ? WHERE key = 'normal_logs_purged'",
                (deleted,),
            )
        return deleted


def save_failure(
    conn: sqlite3.Connection,
    *,
    source: str,
    project: str,
    failure_id: str,
    repo: str,
    commit_sha: str,
    step: str,
    fingerprint: str,
    redacted_log: str,
    route: str,
    reason: str,
    now: datetime | None = None,
) -> int:
    """Store a triaged failure record."""
    ts = _fmt_iso(_utc_now(now))
    with sqlite_tx(conn):
        cur = conn.execute(
            """
            INSERT INTO failures (
                source, project, failure_id, repo, commit_sha, step,
                fingerprint, redacted_log, route, reason, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                source,
                project,
                failure_id,
                repo,
                commit_sha,
                step,
                fingerprint,
                redacted_log,
                route,
                reason,
                ts,
            ),
        )
        return int(cur.lastrowid)


def save_incident(
    conn: sqlite3.Connection,
    *,
    fingerprint: str,
    source: str,
    project: str,
    step: str,
    diagnosis: dict[str, Any],
    edits: list[dict[str, Any]] | None = None,
    chunks: list[dict[str, Any]] | None = None,
    llm_calls: int = 3,
    now: datetime | None = None,
) -> int:
    """Insert or update a verified incident keyed by unique fingerprint."""
    verified_at = _fmt_iso(_utc_now(now))
    stored_dx = dict(diagnosis)
    if chunks is not None and "chunks" not in stored_dx:
        stored_dx["chunks"] = list(chunks)
    resolved_edits = edits if edits is not None else stored_dx.get("edits", [])

    with sqlite_tx(conn):
        cur = conn.execute(
            """
            INSERT INTO incidents (
                fingerprint, source, project, step,
                diagnosis_json, edits_json, verified_at, hit_count, llm_calls
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
            ON CONFLICT(fingerprint) DO UPDATE SET
                source = excluded.source,
                project = excluded.project,
                step = excluded.step,
                diagnosis_json = excluded.diagnosis_json,
                edits_json = excluded.edits_json,
                verified_at = excluded.verified_at,
                llm_calls = excluded.llm_calls
            """,
            (
                fingerprint,
                source,
                project,
                step,
                json.dumps(stored_dx, ensure_ascii=False),
                json.dumps(resolved_edits, ensure_ascii=False),
                verified_at,
                int(llm_calls),
            ),
        )
        return int(cur.lastrowid)


def get_incident_by_fingerprint(
    conn: sqlite3.Connection,
    fingerprint: str,
) -> dict[str, Any] | None:
    """Fetch a stored incident by fingerprint, decoding diagnosis and edits JSON."""
    with get_conn_lock(conn):
        row = conn.execute(
            "SELECT * FROM incidents WHERE fingerprint = ?",
            (fingerprint,),
        ).fetchone()
    if row is None:
        return None
    diagnosis = json.loads(row["diagnosis_json"])
    edits = json.loads(row["edits_json"])
    return {
        "id": row["id"],
        "fingerprint": row["fingerprint"],
        "source": row["source"],
        "project": row["project"],
        "step": row["step"],
        "diagnosis": diagnosis,
        "edits": edits,
        "chunks": diagnosis.get("chunks", []),
        "verified_at": row["verified_at"],
        "hit_count": row["hit_count"],
        "llm_calls": row["llm_calls"],
    }


def increment_incident_hit(conn: sqlite3.Connection, fingerprint: str) -> None:
    """Increment hit_count for an incident matched by cache lookup."""
    with sqlite_tx(conn):
        conn.execute(
            "UPDATE incidents SET hit_count = hit_count + 1 WHERE fingerprint = ?",
            (fingerprint,),
        )


def create_run_record(
    conn: sqlite3.Connection,
    *,
    thread_id: str,
    source: str,
    repo: str,
    failure_id: str,
    fingerprint: str = "",
    status: str = "RUNNING",
    llm_calls: int = 0,
    saved_llm_calls: int = 0,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    error_detail: str = "",
    diagnosis: dict[str, Any] | None = None,
    pr_branch: str = "",
    pr_head_sha: str = "",
    pr_url: str = "",
    orig_workflow: str = "",
    orig_jobs: list[str] | tuple[str, ...] | None = None,
    audit_head: str = "",
    now: datetime | None = None,
) -> None:
    """Persist a run record in the runs table."""
    ts = _fmt_iso(_utc_now(now))
    with sqlite_tx(conn):
        conn.execute(
            """
            INSERT INTO runs (
                thread_id, source, repo, failure_id, fingerprint, status,
                llm_calls, saved_llm_calls, prompt_tokens, completion_tokens, error_detail,
                diagnosis_json, pr_branch, pr_head_sha, pr_url, orig_workflow, orig_jobs_json,
                audit_head, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                thread_id,
                source,
                repo,
                failure_id,
                fingerprint,
                status,
                int(llm_calls),
                int(saved_llm_calls),
                int(prompt_tokens),
                int(completion_tokens),
                str(error_detail or "")[:500],
                json.dumps(diagnosis or {}, ensure_ascii=False),
                pr_branch,
                pr_head_sha,
                pr_url,
                orig_workflow,
                json.dumps(list(orig_jobs or ()), ensure_ascii=False),
                audit_head,
                ts,
                ts,
            ),
        )


def update_run_record(
    conn: sqlite3.Connection,
    thread_id: str,
    *,
    status: str | None = None,
    llm_calls: int | None = None,
    saved_llm_calls: int | None = None,
    prompt_tokens: int | None = None,
    completion_tokens: int | None = None,
    error_detail: str | None = None,
    diagnosis: dict[str, Any] | None = None,
    pr_branch: str | None = None,
    pr_head_sha: str | None = None,
    pr_url: str | None = None,
    audit_head: str | None = None,
    now: datetime | None = None,
) -> None:
    """Update mutable fields on an existing run record."""
    fields: list[str] = ["updated_at = ?"]
    params: list[Any] = [_fmt_iso(_utc_now(now))]
    if status is not None:
        fields.append("status = ?")
        params.append(status)
    if llm_calls is not None:
        fields.append("llm_calls = ?")
        params.append(int(llm_calls))
    if saved_llm_calls is not None:
        fields.append("saved_llm_calls = ?")
        params.append(int(saved_llm_calls))
    if prompt_tokens is not None:
        fields.append("prompt_tokens = ?")
        params.append(int(prompt_tokens))
    if completion_tokens is not None:
        fields.append("completion_tokens = ?")
        params.append(int(completion_tokens))
    if error_detail is not None:
        fields.append("error_detail = ?")
        params.append(str(error_detail)[:500])
    if diagnosis is not None:
        fields.append("diagnosis_json = ?")
        params.append(json.dumps(diagnosis, ensure_ascii=False))
    if pr_branch is not None:
        fields.append("pr_branch = ?")
        params.append(pr_branch)
    if pr_head_sha is not None:
        fields.append("pr_head_sha = ?")
        params.append(pr_head_sha)
    if pr_url is not None:
        fields.append("pr_url = ?")
        params.append(pr_url)
    if audit_head is not None:
        fields.append("audit_head = ?")
        params.append(audit_head)
    params.append(thread_id)
    with sqlite_tx(conn):
        conn.execute(f"UPDATE runs SET {', '.join(fields)} WHERE thread_id = ?", params)


def has_seen_failure(
    conn: sqlite3.Connection,
    source: str,
    repo: str,
    failure_id: str,
) -> bool:
    """Return True if failure_id was already handled (excluding retryable LLM_UNAVAILABLE runs)."""
    with get_conn_lock(conn):
        row = conn.execute(
            "SELECT status FROM runs WHERE source = ? AND repo = ? AND failure_id = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (source, repo, failure_id),
        ).fetchone()
        if row is not None:
            return row["status"] != "LLM_UNAVAILABLE"
        if conn.execute(
            "SELECT 1 FROM failures WHERE source = ? AND repo = ? AND failure_id = ? LIMIT 1",
            (source, repo, failure_id),
        ).fetchone():
            return True
        if conn.execute(
            "SELECT 1 FROM normal_logs WHERE source = ? AND project = ? AND log_id = ? LIMIT 1",
            (source, repo, failure_id),
        ).fetchone():
            return True
    return False


def get_run_record(conn: sqlite3.Connection, thread_id: str) -> dict[str, Any] | None:
    """Fetch a single run row by thread_id."""
    with get_conn_lock(conn):
        row = conn.execute("SELECT * FROM runs WHERE thread_id = ?", (thread_id,)).fetchone()
    if row is None:
        return None
    return dict(row)


def list_runs_by_status(conn: sqlite3.Connection, status: str) -> list[dict[str, Any]]:
    """List run rows matching a given status."""
    with get_conn_lock(conn):
        rows = conn.execute("SELECT * FROM runs WHERE status = ?", (status,)).fetchall()
    return [dict(r) for r in rows]


def list_runs(conn: sqlite3.Connection, *, limit: int = 100) -> list[dict[str, Any]]:
    """List recent run rows ordered newest-first."""
    with get_conn_lock(conn):
        rows = conn.execute(
            "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [dict(r) for r in rows]


def get_metrics(conn: sqlite3.Connection) -> dict[str, Any]:
    """Compute operational metrics exclusively from SQLite rows."""
    with get_conn_lock(conn):
        status_rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM runs GROUP BY status"
        ).fetchall()
        runs_by_status = {row["status"]: int(row["cnt"]) for row in status_rows}

        cache_hits_row = conn.execute(
            "SELECT COALESCE(SUM(hit_count), 0) AS hits FROM incidents"
        ).fetchone()
        llm_row = conn.execute(
            "SELECT COALESCE(SUM(llm_calls), 0) AS used, "
            "COALESCE(SUM(saved_llm_calls), 0) AS saved FROM runs"
        ).fetchone()
        purged_row = conn.execute(
            "SELECT value FROM store_stats WHERE key = 'normal_logs_purged'"
        ).fetchone()

    return {
        "runs_by_status": runs_by_status,
        "llm_unavailable_runs": runs_by_status.get("LLM_UNAVAILABLE", 0),
        "cache_hits": int(cache_hits_row["hits"]) if cache_hits_row else 0,
        "llm_calls_used": int(llm_row["used"]) if llm_row else 0,
        "llm_calls_saved": int(llm_row["saved"]) if llm_row else 0,
        "normal_logs_purged": int(purged_row["value"]) if purged_row else 0,
    }


class SqliteSaver(InMemorySaver):
    """SQLite-backed LangGraph checkpointer persisting checkpoints, writes, and blobs."""

    def __init__(self, conn: sqlite3.Connection, *, lock: threading.RLock | None = None) -> None:
        super().__init__()
        self.conn = conn
        self.conn.row_factory = sqlite3.Row
        self._lock = lock or get_conn_lock(conn)
        with self._lock:
            configure_sqlite(self.conn)
            _ensure_checkpoint_tables(self.conn)
        self._load_from_sqlite()

    def _load_from_sqlite(self) -> None:
        with self._lock:
            cp_rows = self.conn.execute(
                "SELECT thread_id, checkpoint_ns, checkpoint_id, cp_type, cp_data, "
                "meta_type, meta_data, parent_id FROM lg_checkpoints"
            ).fetchall()
            for r in cp_rows:
                self.storage[r["thread_id"]][r["checkpoint_ns"]][r["checkpoint_id"]] = (
                    (r["cp_type"], bytes(r["cp_data"])),
                    (r["meta_type"], bytes(r["meta_data"])),
                    r["parent_id"],
                )

            wr_rows = self.conn.execute(
                "SELECT thread_id, checkpoint_ns, checkpoint_id, task_id, write_idx, "
                "channel, val_type, val_data, task_path FROM lg_writes"
            ).fetchall()
            for r in wr_rows:
                outer = (r["thread_id"], r["checkpoint_ns"], r["checkpoint_id"])
                inner = (r["task_id"], int(r["write_idx"]))
                self.writes[outer][inner] = (
                    r["task_id"],
                    r["channel"],
                    (r["val_type"], bytes(r["val_data"])),
                    r["task_path"],
                )

            bl_rows = self.conn.execute(
                "SELECT thread_id, checkpoint_ns, channel, version_json, val_type, val_data FROM lg_blobs"
            ).fetchall()
            for r in bl_rows:
                key = (
                    r["thread_id"],
                    r["checkpoint_ns"],
                    r["channel"],
                    json.loads(r["version_json"]),
                )
                self.blobs[key] = (r["val_type"], bytes(r["val_data"]))

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        with _locked_tx(self.conn, self._lock):
            result = super().put(config, checkpoint, metadata, new_versions)
            thread_id = config["configurable"]["thread_id"]
            checkpoint_ns = config["configurable"]["checkpoint_ns"]
            checkpoint_id = checkpoint["id"]

            for k, v in new_versions.items():
                val_type, val_data = self.blobs[(thread_id, checkpoint_ns, k, v)]
                self.conn.execute(
                    """
                    INSERT OR REPLACE INTO lg_blobs
                    (thread_id, checkpoint_ns, channel, version_json, val_type, val_data)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (thread_id, checkpoint_ns, k, json.dumps(v), val_type, val_data),
                )

            cp_tuple, meta_tuple, parent_id = self.storage[thread_id][checkpoint_ns][checkpoint_id]
            self.conn.execute(
                """
                INSERT OR REPLACE INTO lg_checkpoints
                (thread_id, checkpoint_ns, checkpoint_id, cp_type, cp_data, meta_type, meta_data, parent_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    thread_id,
                    checkpoint_ns,
                    checkpoint_id,
                    cp_tuple[0],
                    cp_tuple[1],
                    meta_tuple[0],
                    meta_tuple[1],
                    parent_id,
                ),
            )
            return result

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        with _locked_tx(self.conn, self._lock):
            super().put_writes(config, writes, task_id, task_path)
            thread_id = config["configurable"]["thread_id"]
            checkpoint_ns = config["configurable"].get("checkpoint_ns", "")
            checkpoint_id = config["configurable"]["checkpoint_id"]
            outer = (thread_id, checkpoint_ns, checkpoint_id)
            for (tid, widx), (stored_tid, channel, val_tuple, stored_path) in self.writes.get(outer, {}).items():
                if tid != task_id:
                    continue
                self.conn.execute(
                    """
                    INSERT OR REPLACE INTO lg_writes
                    (thread_id, checkpoint_ns, checkpoint_id, task_id, write_idx, channel, val_type, val_data, task_path)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        thread_id,
                        checkpoint_ns,
                        checkpoint_id,
                        stored_tid,
                        int(widx),
                        channel,
                        val_tuple[0],
                        val_tuple[1],
                        stored_path,
                    ),
                )

    def delete_thread(self, thread_id: str) -> None:
        with _locked_tx(self.conn, self._lock):
            super().delete_thread(thread_id)
            self.conn.execute("DELETE FROM lg_checkpoints WHERE thread_id = ?", (thread_id,))
            self.conn.execute("DELETE FROM lg_writes WHERE thread_id = ?", (thread_id,))
            self.conn.execute("DELETE FROM lg_blobs WHERE thread_id = ?", (thread_id,))
