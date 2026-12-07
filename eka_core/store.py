"""SQLite persistence for normal logs (TTL), triaged failures, and verified incidents."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

DEFAULT_NORMAL_LOG_TTL_HOURS = 24


def _utc_now(now: datetime | None = None) -> datetime:
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _fmt_iso(dt: datetime) -> str:
    return _utc_now(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def init_store(db_path: str = ":memory:") -> sqlite3.Connection:
    """Open SQLite connection and initialize normal_logs, failures, and incidents tables."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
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
            hit_count INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.commit()
    return conn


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
    cur = conn.execute(
        """
        INSERT INTO normal_logs (source, project, log_id, redacted_log, created_at, expires_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (source, project, log_id, redacted_log, _fmt_iso(ts), _fmt_iso(expires)),
    )
    conn.commit()
    return int(cur.lastrowid)


def purge_expired_normal_logs(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
) -> int:
    """Delete expired rows from normal_logs only; incidents are never deleted."""
    cutoff = _fmt_iso(_utc_now(now))
    cur = conn.execute("DELETE FROM normal_logs WHERE expires_at <= ?", (cutoff,))
    conn.commit()
    return cur.rowcount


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
    conn.commit()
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
    now: datetime | None = None,
) -> int:
    """Insert or update a verified incident keyed by unique fingerprint."""
    verified_at = _fmt_iso(_utc_now(now))
    stored_dx = dict(diagnosis)
    if chunks is not None and "chunks" not in stored_dx:
        stored_dx["chunks"] = list(chunks)
    resolved_edits = edits if edits is not None else stored_dx.get("edits", [])

    cur = conn.execute(
        """
        INSERT INTO incidents (
            fingerprint, source, project, step,
            diagnosis_json, edits_json, verified_at, hit_count
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 0)
        ON CONFLICT(fingerprint) DO UPDATE SET
            source = excluded.source,
            project = excluded.project,
            step = excluded.step,
            diagnosis_json = excluded.diagnosis_json,
            edits_json = excluded.edits_json,
            verified_at = excluded.verified_at
        """,
        (
            fingerprint,
            source,
            project,
            step,
            json.dumps(stored_dx, ensure_ascii=False),
            json.dumps(resolved_edits, ensure_ascii=False),
            verified_at,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_incident_by_fingerprint(
    conn: sqlite3.Connection,
    fingerprint: str,
) -> dict[str, Any] | None:
    """Fetch a stored incident by fingerprint, decoding diagnosis and edits JSON."""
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
    }


def increment_incident_hit(conn: sqlite3.Connection, fingerprint: str) -> None:
    """Increment hit_count for an incident matched by cache lookup."""
    conn.execute(
        "UPDATE incidents SET hit_count = hit_count + 1 WHERE fingerprint = ?",
        (fingerprint,),
    )
    conn.commit()
