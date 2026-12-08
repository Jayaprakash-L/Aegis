"""Hash-chained audit log backed by SQLite."""
from __future__ import annotations

import hashlib
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

GENESIS_HASH = "0" * 64
DEFAULT_BUSY_TIMEOUT_MS = 5000
DB_LOCK = threading.RLock()
_CONN_LOCKS_GUARD = threading.Lock()
_CONN_LOCKS: dict[int, threading.RLock] = {}


def get_conn_lock(conn: sqlite3.Connection) -> threading.RLock:
    """Return a re-entrant lock scoped specifically to this SQLite connection instance."""
    cid = id(conn)
    with _CONN_LOCKS_GUARD:
        lock = _CONN_LOCKS.get(cid)
        if lock is None:
            lock = threading.RLock()
            _CONN_LOCKS[cid] = lock
        return lock


def release_conn_lock(conn: sqlite3.Connection) -> None:
    """Remove per-connection lock entry when closing a connection."""
    with _CONN_LOCKS_GUARD:
        _CONN_LOCKS.pop(id(conn), None)


def configure_sqlite(conn: sqlite3.Connection, *, busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS) -> None:
    """Enable WAL journal mode and busy_timeout on a SQLite connection."""
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)};")


@contextmanager
def sqlite_tx(conn: sqlite3.Connection) -> Iterator[None]:
    """Serialize SQLite transactions per connection instance and avoid nested transaction errors."""
    with get_conn_lock(conn):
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


def ensure_audit_table(conn: sqlite3.Connection) -> None:
    """Create the audit_log table if it does not exist."""
    with sqlite_tx(conn):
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


def init_audit_db(db_path: str = ":memory:") -> sqlite3.Connection:
    """Open a dedicated audit SQLite database connection with WAL and busy_timeout."""
    with DB_LOCK:
        conn = sqlite3.connect(db_path, check_same_thread=False, timeout=15.0)
        configure_sqlite(conn)
        ensure_audit_table(conn)
        return conn


def close_audit_db(conn: sqlite3.Connection) -> None:
    """Close an audit SQLite connection safely."""
    with get_conn_lock(conn):
        conn.close()
    release_conn_lock(conn)


def compute_audit_hash(
    prev_hash: str,
    ts: str,
    tenant: str,
    actor: str,
    action: str,
    detail: str,
) -> str:
    """Compute the SHA-256 link hash for an audit log entry."""
    payload = f"{prev_hash}|{ts}|{tenant}|{actor}|{action}|{detail}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def append_audit(
    conn: sqlite3.Connection,
    tenant: str,
    actor: str,
    action: str,
    detail: str = "",
) -> dict[str, Any]:
    """Append an entry chained to the previous entry's hash and commit safely."""
    with sqlite_tx(conn):
        row = conn.execute("SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
        prev_hash = row[0] if row else GENESIS_HASH
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        detail_str = detail or ""
        entry_hash = compute_audit_hash(prev_hash, ts, tenant, actor, action, detail_str)

        cur = conn.execute(
            """
            INSERT INTO audit_log (ts, tenant, actor, action, detail, prev_hash, hash)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (ts, tenant, actor, action, detail_str, prev_hash, entry_hash),
        )
        return {
            "id": cur.lastrowid,
            "ts": ts,
            "tenant": tenant,
            "actor": actor,
            "action": action,
            "detail": detail_str,
            "prev_hash": prev_hash,
            "hash": entry_hash,
        }


def get_audit_entries(
    conn: sqlite3.Connection,
    *,
    thread_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return audit entries ordered by id, optionally filtered to a thread_id."""
    with DB_LOCK:
        rows = conn.execute(
            "SELECT id, ts, tenant, actor, action, detail, prev_hash, hash "
            "FROM audit_log ORDER BY id ASC"
        ).fetchall()
    entries = [
        {
            "id": row[0],
            "ts": row[1],
            "tenant": row[2],
            "actor": row[3],
            "action": row[4],
            "detail": row[5],
            "prev_hash": row[6],
            "hash": row[7],
        }
        for row in rows
    ]
    if thread_id is not None:
        marker = f"thread={thread_id}"
        entries = [e for e in entries if marker in (e["detail"] or "")]
    return entries


def get_audit_head(conn: sqlite3.Connection) -> str:
    """Return the latest hash in the audit chain, or GENESIS_HASH if empty."""
    with DB_LOCK:
        row = conn.execute("SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
    return row[0] if row else GENESIS_HASH


def verify_audit_chain(conn: sqlite3.Connection) -> tuple[bool, list[int]]:
    """Verify hash-chain linkage and integrity across all audit entries."""
    with DB_LOCK:
        rows = conn.execute(
            "SELECT id, ts, tenant, actor, action, detail, prev_hash, hash "
            "FROM audit_log ORDER BY id ASC"
        ).fetchall()
    broken: list[int] = []
    expected_prev = GENESIS_HASH

    for entry_id, ts, tenant, actor, action, detail, prev_hash, entry_hash in rows:
        expected_hash = compute_audit_hash(
            prev_hash, ts, tenant, actor, action, detail or ""
        )
        if prev_hash != expected_prev or entry_hash != expected_hash:
            broken.append(entry_id)
        expected_prev = entry_hash

    return len(broken) == 0, broken
