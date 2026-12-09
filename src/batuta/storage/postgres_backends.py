import atexit
import json
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from batuta.backlog.store import BacklogStore, BacklogTicket, TicketQueueStatus
from batuta.governance.audit_log import (
    AuditAttestationRecord,
    GovernanceAuditLog,
    compute_attestation_sha256,
)
from batuta.knowledge.schemas import KnowledgeEntry
from batuta.knowledge.store import KnowledgeStore
from batuta.telemetry.exporters import JsonlFileExporter, SpanExporter
from batuta.telemetry.schemas import (
    SpanRecord,
    TelemetryDashboardMetrics,
    TicketBudgetSnapshot,
)
from batuta.telemetry.store import TelemetryStore
from batuta.triage.schemas import IncomingWorkItem, TriageDecision

_ORIGINAL_PSYCOPG_CONNECT = psycopg.connect
_PG_POOL_LOCK = threading.Lock()
_PG_POOLS: dict[str, ConnectionPool] = {}


def get_pg_pool(dsn: str, *, min_size: int = 1, max_size: int = 10) -> ConnectionPool:
    """Returns a shared bounded psycopg_pool.ConnectionPool with connection health-checking."""
    with _PG_POOL_LOCK:
        pool = _PG_POOLS.get(dsn)
        if pool is None or getattr(pool, "closed", False):
            pool_kwargs: dict[str, Any] = {
                "conninfo": dsn,
                "min_size": min_size,
                "max_size": max_size,
                "max_lifetime": 1800.0,
                "max_idle": 300.0,
                "kwargs": {"row_factory": dict_row},
                "open": True,
            }
            check_fn = getattr(ConnectionPool, "check_connection", None)
            if check_fn is not None:
                pool_kwargs["check"] = check_fn
            pool = ConnectionPool(**pool_kwargs)
            _PG_POOLS[dsn] = pool
        return pool


def close_all_pg_pools() -> None:
    """Closes and clears all cached PostgreSQL connection pools cleanly."""
    with _PG_POOL_LOCK:
        pools = list(_PG_POOLS.values())
        _PG_POOLS.clear()
    for pool in pools:
        try:
            pool.close()
        except Exception:
            pass


atexit.register(close_all_pg_pools)


def _acquire_pg_connection(dsn: str, *, use_pool: bool = True) -> Any:
    """Acquires a pooled PostgreSQL connection, honoring monkeypatched psycopg.connect in tests."""
    if not use_pool or psycopg.connect is not _ORIGINAL_PSYCOPG_CONNECT:
        return psycopg.connect(dsn, row_factory=dict_row)
    return get_pg_pool(dsn).connection()


class PostgresBacklogStore(BacklogStore):
    """Multi-host PostgreSQL dual-track queue using FOR UPDATE SKIP LOCKED for safe worker claims."""

    def __init__(self, dsn: str, *, auto_init: bool = True, use_pool: bool = True) -> None:
        self.dsn = dsn
        self._use_pool = use_pool
        self._has_pgvector: bool | None = None
        if auto_init:
            self._init_db()

    def _pg_connect(self) -> Any:
        return _acquire_pg_connection(self.dsn, use_pool=self._use_pool)

    def _init_db(self) -> None:
        with self._pg_connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS batuta_backlog_tickets (
                    ticket_id TEXT PRIMARY KEY,
                    track TEXT NOT NULL,
                    priority_score INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    repo_url TEXT NOT NULL,
                    base_branch TEXT NOT NULL,
                    target_files_json JSONB NOT NULL,
                    assigned_rank INTEGER NOT NULL,
                    requires_hitl_gate BOOLEAN NOT NULL,
                    duplicate_of_id TEXT,
                    github_issue_number INTEGER,
                    thread_id TEXT NOT NULL,
                    pr_url TEXT,
                    preempted_count INTEGER NOT NULL DEFAULT 0,
                    claimed_by TEXT,
                    claimed_at TEXT,
                    heartbeat_at TEXT,
                    prior_status_before_claim TEXT,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    next_retry_at TEXT,
                    embedding_json JSONB NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            col_cur = conn.execute(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_name = 'batuta_backlog_tickets'
                """
            )
            existing_cols_rows = col_cur.fetchall() if hasattr(col_cur, "fetchall") else []
            existing_cols = {
                str(r["column_name"]) if isinstance(r, dict) else str(r[0])
                for r in existing_cols_rows
            }
            # Only issue ALTER TABLE (ACCESS EXCLUSIVE lock) when a column is actually missing
            if existing_cols:
                for col in (
                    "claimed_by",
                    "claimed_at",
                    "heartbeat_at",
                    "prior_status_before_claim",
                    "next_retry_at",
                ):
                    if col not in existing_cols:
                        conn.execute(
                            f"ALTER TABLE batuta_backlog_tickets ADD COLUMN IF NOT EXISTS {col} TEXT"
                        )
                if "retry_count" not in existing_cols:
                    conn.execute(
                        "ALTER TABLE batuta_backlog_tickets "
                        "ADD COLUMN IF NOT EXISTS retry_count INTEGER NOT NULL DEFAULT 0"
                    )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pg_backlog_sched
                ON batuta_backlog_tickets (status, track, priority_score DESC, created_at ASC)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pg_backlog_github_issue
                ON batuta_backlog_tickets (github_issue_number)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS batuta_control_flags (
                    flag_key TEXT PRIMARY KEY,
                    flag_value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

    @staticmethod
    def _dict_to_ticket(row: dict[str, Any]) -> BacklogTicket:
        tf_raw = row["target_files_json"]
        emb_raw = row["embedding_json"]
        target_files = json.loads(tf_raw) if isinstance(tf_raw, str) else list(tf_raw or [])
        embedding = json.loads(emb_raw) if isinstance(emb_raw, str) else list(emb_raw or [])
        return BacklogTicket(
            ticket_id=row["ticket_id"],
            track=row["track"],
            priority_score=int(row["priority_score"]),
            status=row["status"],
            title=row["title"],
            description=row["description"],
            repo_url=row["repo_url"],
            base_branch=row["base_branch"],
            target_files=target_files,
            assigned_rank=int(row["assigned_rank"]),
            requires_hitl_gate=bool(row["requires_hitl_gate"]),
            duplicate_of_id=row["duplicate_of_id"],
            github_issue_number=row["github_issue_number"],
            thread_id=row["thread_id"],
            pr_url=row["pr_url"],
            preempted_count=int(row["preempted_count"]),
            claimed_by=row.get("claimed_by"),
            claimed_at=row.get("claimed_at"),
            heartbeat_at=row.get("heartbeat_at"),
            retry_count=int(row.get("retry_count") or 0),
            next_retry_at=row.get("next_retry_at"),
            embedding=embedding,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def enqueue(
        self,
        item: IncomingWorkItem,
        decision: TriageDecision,
        embedding: list[float],
    ) -> BacklogTicket:
        now = datetime.now(UTC).isoformat()
        status: TicketQueueStatus = "DUPLICATE" if decision.is_duplicate else "QUEUED"
        ticket = BacklogTicket(
            ticket_id=item.ticket_id,
            track=decision.track,
            priority_score=decision.priority_score,
            status=status,
            title=item.title,
            description=item.description,
            repo_url=item.repo_url,
            base_branch=item.base_branch,
            target_files=list(decision.target_modules or item.target_files),
            assigned_rank=decision.assigned_rank,
            requires_hitl_gate=decision.requires_hitl_gate,
            duplicate_of_id=decision.duplicate_of_id if decision.is_duplicate else None,
            github_issue_number=item.github_issue_number,
            thread_id=f"batuta-{item.ticket_id}",
            pr_url=None,
            preempted_count=0,
            embedding=embedding,
            created_at=now,
            updated_at=now,
        )
        with self._pg_connect() as conn:
            conn.execute(
                """
                INSERT INTO batuta_backlog_tickets (
                    ticket_id, track, priority_score, status, title, description,
                    repo_url, base_branch, target_files_json, assigned_rank,
                    requires_hitl_gate, duplicate_of_id, github_issue_number,
                    thread_id, pr_url, preempted_count, embedding_json,
                    created_at, updated_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s,
                    %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s
                )
                ON CONFLICT (ticket_id) DO UPDATE SET
                    track = EXCLUDED.track,
                    priority_score = EXCLUDED.priority_score,
                    status = EXCLUDED.status,
                    title = EXCLUDED.title,
                    description = EXCLUDED.description,
                    repo_url = EXCLUDED.repo_url,
                    base_branch = EXCLUDED.base_branch,
                    target_files_json = EXCLUDED.target_files_json,
                    assigned_rank = EXCLUDED.assigned_rank,
                    requires_hitl_gate = EXCLUDED.requires_hitl_gate,
                    duplicate_of_id = EXCLUDED.duplicate_of_id,
                    github_issue_number = EXCLUDED.github_issue_number,
                    embedding_json = EXCLUDED.embedding_json,
                    claimed_by = NULL,
                    claimed_at = NULL,
                    heartbeat_at = NULL,
                    prior_status_before_claim = NULL,
                    next_retry_at = NULL,
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    ticket.ticket_id,
                    ticket.track,
                    ticket.priority_score,
                    ticket.status,
                    ticket.title,
                    ticket.description,
                    ticket.repo_url,
                    ticket.base_branch,
                    json.dumps(ticket.target_files),
                    ticket.assigned_rank,
                    ticket.requires_hitl_gate,
                    ticket.duplicate_of_id,
                    ticket.github_issue_number,
                    ticket.thread_id,
                    ticket.pr_url,
                    ticket.preempted_count,
                    json.dumps(ticket.embedding),
                    ticket.created_at,
                    ticket.updated_at,
                ),
            )
            conn.commit()
        return ticket

    def has_queued_track_a(self) -> bool:
        now = datetime.now(UTC).isoformat()
        with self._pg_connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM batuta_backlog_tickets
                WHERE track = 'TRACK_A_FEATURE'
                  AND status = 'QUEUED'
                  AND (next_retry_at IS NULL OR next_retry_at <= %s)
                LIMIT 1
                """,
                (now,),
            ).fetchone()
            return row is not None

    def peek_next_runnable(self) -> BacklogTicket | None:
        now = datetime.now(UTC).isoformat()
        with self._pg_connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM batuta_backlog_tickets
                WHERE status IN ('QUEUED', 'PAUSED_PREEMPTED')
                  AND (next_retry_at IS NULL OR next_retry_at <= %s)
                ORDER BY
                  CASE WHEN track = 'TRACK_A_FEATURE' THEN 0 ELSE 1 END ASC,
                  priority_score DESC,
                  created_at ASC
                LIMIT 1
                """,
                (now,),
            ).fetchone()
            return self._dict_to_ticket(row) if row is not None else None

    def claim_next_runnable(
        self, worker_id: str | None = None
    ) -> tuple[BacklogTicket, TicketQueueStatus] | None:
        now = datetime.now(UTC).isoformat()
        effective_worker = worker_id or "pg-worker"
        with self._pg_connect() as conn:
            row = conn.execute(
                """
                WITH next_ticket AS (
                    SELECT ticket_id, status AS prior_status
                    FROM batuta_backlog_tickets
                    WHERE status IN ('QUEUED', 'PAUSED_PREEMPTED')
                      AND (next_retry_at IS NULL OR next_retry_at <= %s)
                    ORDER BY
                      CASE WHEN track = 'TRACK_A_FEATURE' THEN 0 ELSE 1 END ASC,
                      priority_score DESC,
                      created_at ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                UPDATE batuta_backlog_tickets AS b
                SET status = 'IN_PROGRESS',
                    claimed_by = %s,
                    claimed_at = %s,
                    heartbeat_at = %s,
                    prior_status_before_claim = next_ticket.prior_status,
                    next_retry_at = NULL,
                    updated_at = %s
                FROM next_ticket
                WHERE b.ticket_id = next_ticket.ticket_id
                RETURNING b.*, next_ticket.prior_status
                """,
                (now, effective_worker, now, now, now),
            ).fetchone()
            conn.commit()
            if row is None:
                return None
            prior_status: TicketQueueStatus = row["prior_status"]
            return self._dict_to_ticket(row), prior_status

    def heartbeat_ticket(self, ticket_id: str, worker_id: str) -> bool:
        now = datetime.now(UTC).isoformat()
        with self._pg_connect() as conn:
            cur = conn.execute(
                """
                UPDATE batuta_backlog_tickets
                SET heartbeat_at = %s, updated_at = %s
                WHERE ticket_id = %s AND status = 'IN_PROGRESS' AND claimed_by = %s
                """,
                (now, now, ticket_id, worker_id),
            )
            conn.commit()
            return bool(getattr(cur, "rowcount", 0))

    def reap_stale_leases(
        self,
        lease_ttl_seconds: float = 900.0,
        now: datetime | None = None,
    ) -> list[str]:
        ref_time = now or datetime.now(UTC)
        cutoff = (ref_time - timedelta(seconds=lease_ttl_seconds)).isoformat()
        now_iso = ref_time.isoformat()
        with self._pg_connect() as conn:
            rows = conn.execute(
                """
                UPDATE batuta_backlog_tickets
                SET status = CASE
                        WHEN prior_status_before_claim IN ('QUEUED', 'PAUSED_PREEMPTED')
                            THEN prior_status_before_claim
                        ELSE 'QUEUED'
                    END,
                    claimed_by = NULL,
                    claimed_at = NULL,
                    heartbeat_at = NULL,
                    prior_status_before_claim = NULL,
                    updated_at = %s
                WHERE status = 'IN_PROGRESS'
                  AND COALESCE(heartbeat_at, claimed_at, updated_at) < %s
                RETURNING ticket_id
                """,
                (now_iso, cutoff),
            ).fetchall()
            conn.commit()
        return [str(r["ticket_id"]) for r in rows]

    def schedule_retry(
        self,
        ticket_id: str,
        delay_seconds: float,
        *,
        max_retries: int = 3,
        expected_worker_id: str | None = None,
        restore_status: TicketQueueStatus = "QUEUED",
    ) -> tuple[bool, int]:
        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()
        next_at = (now_dt + timedelta(seconds=max(0.0, float(delay_seconds)))).isoformat()
        requeue_status: TicketQueueStatus = (
            "PAUSED_PREEMPTED" if restore_status == "PAUSED_PREEMPTED" else "QUEUED"
        )
        with self._pg_connect() as conn:
            row = conn.execute(
                "SELECT retry_count, claimed_by FROM batuta_backlog_tickets WHERE ticket_id = %s FOR UPDATE",
                (ticket_id,),
            ).fetchone()
            if (
                expected_worker_id is not None
                and row is not None
                and row.get("claimed_by") is not None
                and row.get("claimed_by") != expected_worker_id
            ):
                conn.commit()
                return False, int(row.get("retry_count") or 0)
            current_retries = int(row["retry_count"] or 0) if row else 0
            new_retries = current_retries + 1
            requeued = new_retries <= max_retries
            where_clause = "WHERE ticket_id = %s"
            params: list[Any] = [
                requeue_status if requeued else "FAILED",
                new_retries,
                next_at if requeued else None,
                now_iso,
                ticket_id,
            ]
            if expected_worker_id is not None:
                where_clause += " AND (claimed_by = %s OR claimed_by IS NULL)"
                params.append(expected_worker_id)
            conn.execute(
                f"""
                UPDATE batuta_backlog_tickets
                SET status = %s,
                    retry_count = %s,
                    next_retry_at = %s,
                    claimed_by = NULL,
                    claimed_at = NULL,
                    heartbeat_at = NULL,
                    prior_status_before_claim = NULL,
                    updated_at = %s
                {where_clause}
                """,
                tuple(params),
            )
            conn.commit()
            return requeued, new_retries

    def mark_preempted(self, ticket_id: str, *, expected_worker_id: str | None = None) -> bool:
        now = datetime.now(UTC).isoformat()
        where_clause = "WHERE ticket_id = %s"
        params: list[Any] = [now, ticket_id]
        if expected_worker_id is not None:
            where_clause += " AND status = 'IN_PROGRESS' AND claimed_by = %s"
            params.append(expected_worker_id)
        with self._pg_connect() as conn:
            cur = conn.execute(
                f"""
                UPDATE batuta_backlog_tickets
                SET status = 'PAUSED_PREEMPTED',
                    preempted_count = preempted_count + 1,
                    claimed_by = NULL,
                    claimed_at = NULL,
                    heartbeat_at = NULL,
                    prior_status_before_claim = NULL,
                    updated_at = %s
                {where_clause}
                """,
                tuple(params),
            )
            conn.commit()
            return bool(getattr(cur, "rowcount", 1) > 0)

    def update_status(
        self,
        ticket_id: str,
        status: TicketQueueStatus,
        pr_url: str | None = None,
        *,
        expected_worker_id: str | None = None,
    ) -> bool:
        now = datetime.now(UTC).isoformat()
        set_clauses = [
            "status = %s",
            "claimed_by = NULL",
            "claimed_at = NULL",
            "heartbeat_at = NULL",
            "prior_status_before_claim = NULL",
            "updated_at = %s",
        ]
        params: list[Any] = [status, now]
        if pr_url is not None:
            set_clauses.insert(1, "pr_url = %s")
            params.insert(1, pr_url)
        where_clause = "WHERE ticket_id = %s"
        params.append(ticket_id)
        if expected_worker_id is not None:
            where_clause += " AND status = 'IN_PROGRESS' AND claimed_by = %s"
            params.append(expected_worker_id)
        with self._pg_connect() as conn:
            cur = conn.execute(
                f"UPDATE batuta_backlog_tickets SET {', '.join(set_clauses)} {where_clause}",
                tuple(params),
            )
            conn.commit()
            return bool(getattr(cur, "rowcount", 1) > 0)

    def update_priority(self, ticket_id: str, priority_score: int) -> BacklogTicket:
        clamped = max(1, min(int(priority_score), 100))
        now = datetime.now(UTC).isoformat()
        with self._pg_connect() as conn:
            row = conn.execute(
                """
                UPDATE batuta_backlog_tickets
                SET priority_score = %s, updated_at = %s
                WHERE ticket_id = %s
                RETURNING *
                """,
                (clamped, now, ticket_id),
            ).fetchone()
            conn.commit()
        if row is None:
            raise KeyError(f"Ticket not found: {ticket_id}")
        return self._dict_to_ticket(row)

    def list_tickets(
        self,
        status: str | None = None,
        limit: int = 50,
    ) -> list[BacklogTicket]:
        where_clause = "WHERE status = %s" if status is not None else ""
        params: tuple[Any, ...] = (status, limit) if status is not None else (limit,)
        with self._pg_connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM batuta_backlog_tickets
                {where_clause}
                ORDER BY
                  CASE WHEN track = 'TRACK_A_FEATURE' THEN 0 ELSE 1 END ASC,
                  priority_score DESC,
                  created_at ASC
                LIMIT %s
                """,
                params,
            ).fetchall()
            return [self._dict_to_ticket(r) for r in rows]

    def list_active_for_dedup(self) -> list[BacklogTicket]:
        with self._pg_connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM batuta_backlog_tickets
                WHERE status NOT IN ('MERGED', 'DUPLICATE', 'FAILED')
                ORDER BY created_at ASC
                """
            ).fetchall()
            return [self._dict_to_ticket(r) for r in rows]

    def get_ticket(self, ticket_id: str) -> BacklogTicket | None:
        with self._pg_connect() as conn:
            row = conn.execute(
                "SELECT * FROM batuta_backlog_tickets WHERE ticket_id = %s", (ticket_id,)
            ).fetchone()
            return self._dict_to_ticket(row) if row is not None else None

    def set_control_flag(self, key: str, value: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._pg_connect() as conn:
            conn.execute(
                """
                INSERT INTO batuta_control_flags (flag_key, flag_value, updated_at)
                VALUES (%s, %s, %s)
                ON CONFLICT (flag_key) DO UPDATE SET
                    flag_value = EXCLUDED.flag_value,
                    updated_at = EXCLUDED.updated_at
                """,
                (key, value, now),
            )
            conn.commit()

    def get_control_flag(self, key: str) -> str | None:
        with self._pg_connect() as conn:
            row = conn.execute(
                "SELECT flag_value FROM batuta_control_flags WHERE flag_key = %s", (key,)
            ).fetchone()
            return str(row["flag_value"]) if row is not None else None

    def notify_event(
        self,
        event_type: str,
        data: dict[str, Any],
        channel: str = "batuta_events",
    ) -> None:
        payload = json.dumps({"event": event_type, "data": data}, ensure_ascii=False)
        if len(payload.encode("utf-8")) > 7500:
            summary_data: dict[str, Any] = {"truncated": True}
            for key in ("ticket_id", "thread_id", "status", "queue_status", "pr_url"):
                if key in data and data[key] is not None:
                    summary_data[key] = str(data[key])[:256]
            payload = json.dumps({"event": event_type, "data": summary_data}, ensure_ascii=False)
        with self._pg_connect() as conn:
            conn.execute("SELECT pg_notify(%s, %s)", (channel, payload))
            conn.commit()

    def has_pgvector_extension(self) -> bool:
        """Returns True if the optional pgvector extension is installed on the PostgreSQL host."""
        if self._has_pgvector is not None:
            return self._has_pgvector
        try:
            with self._pg_connect() as conn:
                row = conn.execute(
                    "SELECT 1 FROM pg_extension WHERE extname = 'vector' LIMIT 1"
                ).fetchone()
                self._has_pgvector = row is not None
                return self._has_pgvector
        except Exception:
            self._has_pgvector = False
            return False

    def search_similar_active_tickets(
        self,
        query_embedding: list[float],
        *,
        top_k: int = 10,
    ) -> list[BacklogTicket]:
        """Ranks active backlog tickets by cosine similarity (uses pgvector when available, else Python fallback)."""
        if not query_embedding or top_k <= 0:
            return []
        if self.has_pgvector_extension():
            vec_literal = "[" + ",".join(f"{float(v):.6f}" for v in query_embedding) + "]"
            try:
                with self._pg_connect() as conn:
                    rows = conn.execute(
                        """
                        SELECT * FROM batuta_backlog_tickets
                        WHERE status NOT IN ('MERGED', 'DUPLICATE', 'FAILED')
                        ORDER BY (embedding_json::text::vector <=> %s::vector) ASC
                        LIMIT %s
                        """,
                        (vec_literal, top_k),
                    ).fetchall()
                    return [self._dict_to_ticket(r) for r in rows]
            except Exception:
                pass

        from batuta.backlog.embeddings import cosine_similarity

        active = self.list_active_for_dedup()
        scored = [
            (cosine_similarity(query_embedding, t.embedding), t) for t in active if t.embedding
        ]
        scored.sort(key=lambda pair: (-pair[0], pair[1].ticket_id))
        return [t for _, t in scored[:top_k]]


class PostgresTelemetryStore(TelemetryStore):
    """Multi-host PostgreSQL telemetry store sharing cluster-wide daily USD spend budgets."""

    def __init__(
        self,
        dsn: str,
        exporters: list[SpanExporter] | None = None,
        *,
        auto_init: bool = True,
        use_pool: bool = True,
    ) -> None:
        self.dsn = dsn
        self.db_path = Path(dsn)
        self.exporters: list[SpanExporter] = list(exporters or [])
        self._use_pool = use_pool
        if auto_init:
            self._init_db()

    def _pg_connect(self) -> Any:
        return _acquire_pg_connection(self.dsn, use_pool=self._use_pool)

    def _init_db(self) -> None:
        with self._pg_connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS batuta_telemetry_spans (
                    span_id TEXT PRIMARY KEY,
                    trace_id TEXT NOT NULL,
                    parent_span_id TEXT,
                    ticket_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    agent_role TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    requested_rank INTEGER,
                    resolved_rank INTEGER,
                    provider TEXT,
                    model TEXT,
                    fallback_index INTEGER NOT NULL DEFAULT 0,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    estimated_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    hydrated_entries_used INTEGER NOT NULL DEFAULT 0,
                    estimated_tokens_saved INTEGER NOT NULL DEFAULT 0,
                    duration_ms DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                    status TEXT NOT NULL DEFAULT 'OK',
                    error_message TEXT,
                    started_at TEXT NOT NULL,
                    ended_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pg_telemetry_ticket
                ON batuta_telemetry_spans (ticket_id, started_at)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pg_telemetry_started_at
                ON batuta_telemetry_spans (started_at)
                """
            )
            conn.commit()

    def record_span(self, span: SpanRecord) -> None:
        with self._pg_connect() as conn:
            conn.execute(
                """
                INSERT INTO batuta_telemetry_spans (
                    span_id, trace_id, parent_span_id, ticket_id, thread_id,
                    agent_role, phase, requested_rank, resolved_rank, provider,
                    model, fallback_index, prompt_tokens, completion_tokens,
                    total_tokens, estimated_cost_usd, hydrated_entries_used,
                    estimated_tokens_saved, duration_ms, status, error_message,
                    started_at, ended_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                )
                ON CONFLICT (span_id) DO NOTHING
                """,
                (
                    span.span_id,
                    span.trace_id,
                    span.parent_span_id,
                    span.ticket_id,
                    span.thread_id,
                    span.agent_role,
                    span.phase,
                    span.requested_rank,
                    span.resolved_rank,
                    span.provider,
                    span.model,
                    span.fallback_index,
                    span.prompt_tokens,
                    span.completion_tokens,
                    span.total_tokens,
                    span.estimated_cost_usd,
                    span.hydrated_entries_used,
                    span.estimated_tokens_saved,
                    span.duration_ms,
                    span.status,
                    span.error_message,
                    span.started_at,
                    span.ended_at,
                ),
            )
            conn.commit()
        for exp in self.exporters:
            try:
                exp.export_span(span)
            except Exception:
                pass

    def get_ticket_usage(self, ticket_id: str) -> TicketBudgetSnapshot:
        with self._pg_connect() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                       COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens,
                       COALESCE(SUM(estimated_cost_usd), 0.0) AS total_cost_usd,
                       COUNT(*) AS span_count
                FROM batuta_telemetry_spans
                WHERE ticket_id = %s
                """,
                (ticket_id,),
            ).fetchone()
        return TicketBudgetSnapshot(
            ticket_id=ticket_id,
            prompt_tokens=int(row["prompt_tokens"]) if row else 0,
            completion_tokens=int(row["completion_tokens"]) if row else 0,
            total_tokens=int(row["total_tokens"]) if row else 0,
            total_cost_usd=float(row["total_cost_usd"]) if row else 0.0,
            span_count=int(row["span_count"]) if row else 0,
        )

    def get_daily_cost_usd(self, day_utc: str | None = None) -> float:
        from batuta.telemetry.store import _utc_day_bounds

        day_start, day_end = _utc_day_bounds(day_utc)
        with self._pg_connect() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(estimated_cost_usd), 0.0) AS daily_cost
                FROM batuta_telemetry_spans
                WHERE started_at >= %s AND started_at < %s
                """,
                (day_start, day_end),
            ).fetchone()
        return float(row["daily_cost"]) if row else 0.0

    def list_spans(self, ticket_id: str | None = None, limit: int = 500) -> list[SpanRecord]:
        where_clause = "WHERE ticket_id = %s" if ticket_id else ""
        params: tuple[Any, ...] = (ticket_id, limit) if ticket_id else (limit,)
        with self._pg_connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM batuta_telemetry_spans
                {where_clause}
                ORDER BY started_at ASC, span_id ASC
                LIMIT %s
                """,
                params,
            ).fetchall()
        return [SpanRecord(**r) for r in rows]

    def export_to_jsonl(
        self, output_path: str | Path, ticket_id: str | None = None, batch_size: int = 5000
    ) -> int:
        exporter = JsonlFileExporter(output_path)
        exported = 0
        offset = 0
        where_clause = "WHERE ticket_id = %s" if ticket_id else ""
        with self._pg_connect() as conn:
            while True:
                params: tuple[Any, ...] = (
                    (ticket_id, batch_size, offset) if ticket_id else (batch_size, offset)
                )
                rows = conn.execute(
                    f"""
                    SELECT * FROM batuta_telemetry_spans
                    {where_clause}
                    ORDER BY started_at ASC, span_id ASC
                    LIMIT %s OFFSET %s
                    """,
                    params,
                ).fetchall()
                if not rows:
                    break
                exporter.export_batch([SpanRecord(**row) for row in rows])
                exported += len(rows)
                if len(rows) < batch_size:
                    break
                offset += batch_size
        return exported

    def get_dashboard_metrics(self) -> TelemetryDashboardMetrics:
        from batuta.telemetry.store import _utc_day_bounds

        day_start, day_end = _utc_day_bounds()
        with self._pg_connect() as conn:
            totals = conn.execute(
                """
                SELECT
                    COUNT(DISTINCT ticket_id) AS tickets,
                    COUNT(*) AS spans,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(estimated_cost_usd), 0.0) AS total_cost,
                    COALESCE(SUM(estimated_tokens_saved), 0) AS tokens_saved,
                    COALESCE(
                        SUM(
                            CASE
                                WHEN started_at >= %s AND started_at < %s THEN estimated_cost_usd
                                ELSE 0.0
                            END
                        ),
                        0.0
                    ) AS daily_cost
                FROM batuta_telemetry_spans
                """,
                (day_start, day_end),
            ).fetchone()

            debate_rows = conn.execute(
                """
                SELECT ticket_id, COUNT(*) AS turns,
                       SUM(CASE WHEN status IN ('ERROR', 'HITL_PAUSED') THEN 1 ELSE 0 END) AS failed
                FROM batuta_telemetry_spans
                WHERE phase = 'DEBATE'
                GROUP BY ticket_id
                """
            ).fetchall()
            if debate_rows:
                avg_turns = sum(int(r["turns"]) for r in debate_rows) / len(debate_rows)
                deadlock_rate = sum(1 for r in debate_rows if int(r["failed"] or 0) > 0) / len(
                    debate_rows
                )
            else:
                avg_turns = 0.0
                deadlock_rate = 0.0

            verif = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = 'OK' THEN 1 ELSE 0 END) AS passed
                FROM batuta_telemetry_spans
                WHERE phase = 'VERIFY'
                """
            ).fetchone()
            v_total = int(verif["total"] or 0) if verif else 0
            v_passed = int(verif["passed"] or 0) if verif else 0
            verify_pass_rate = (v_passed / v_total) if v_total > 0 else 1.0

            role_rows = conn.execute(
                """
                SELECT
                    agent_role,
                    COUNT(*) AS spans,
                    COALESCE(SUM(total_tokens), 0) AS tokens,
                    COALESCE(SUM(estimated_cost_usd), 0.0) AS cost_usd,
                    SUM(CASE WHEN status = 'OK' THEN 1 ELSE 0 END) AS ok_count,
                    SUM(CASE WHEN status != 'OK' THEN 1 ELSE 0 END) AS err_count
                FROM batuta_telemetry_spans
                GROUP BY agent_role
                """
            ).fetchall()
            by_role: dict[str, dict[str, float | int]] = {
                str(r["agent_role"]): {
                    "spans": int(r["spans"]),
                    "tokens": int(r["tokens"]),
                    "cost_usd": round(float(r["cost_usd"]), 6),
                    "ok_count": int(r["ok_count"] or 0),
                    "err_count": int(r["err_count"] or 0),
                }
                for r in role_rows
            }

        return TelemetryDashboardMetrics(
            total_tickets_tracked=int(totals["tickets"] or 0) if totals else 0,
            total_spans=int(totals["spans"] or 0) if totals else 0,
            total_tokens=int(totals["total_tokens"] or 0) if totals else 0,
            total_cost_usd=round(float(totals["total_cost"] or 0.0), 6) if totals else 0.0,
            daily_cost_usd=round(float(totals["daily_cost"] or 0.0), 6) if totals else 0.0,
            debate_average_turns=round(avg_turns, 2),
            debate_deadlock_rate=round(deadlock_rate, 4),
            verification_pass_rate=round(verify_pass_rate, 4),
            estimated_tokens_saved_by_hydration=int(totals["tokens_saved"] or 0) if totals else 0,
            by_agent_role=by_role,
        )

    def prune_spans_older_than(
        self,
        days: int,
        *,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> int:
        ref_time = now or datetime.now(UTC)
        cutoff = (ref_time - timedelta(days=max(0, int(days)))).isoformat()
        with self._pg_connect() as conn:
            if dry_run:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM batuta_telemetry_spans WHERE started_at < %s",
                    (cutoff,),
                ).fetchone()
                return int(row["cnt"]) if row else 0
            cur = conn.execute(
                "DELETE FROM batuta_telemetry_spans WHERE started_at < %s",
                (cutoff,),
            )
            conn.commit()
            return int(getattr(cur, "rowcount", 0) or 0)


class PostgresGovernanceAuditLog(GovernanceAuditLog):
    """Multi-host PostgreSQL immutable audit log for chained SHA-256 human approval attestations."""

    def __init__(self, dsn: str, *, auto_init: bool = True, use_pool: bool = True) -> None:
        self.dsn = dsn
        self._use_pool = use_pool
        if auto_init:
            self._init_db()

    def _pg_connect(self) -> Any:
        return _acquire_pg_connection(self.dsn, use_pool=self._use_pool)

    def _init_db(self) -> None:
        with self._pg_connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS batuta_governance_audit_events (
                    audit_event_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL,
                    ticket_id TEXT NOT NULL,
                    hitl_stage TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    reviewer_identity TEXT NOT NULL,
                    revision_instructions TEXT,
                    diff_sha256 TEXT NOT NULL,
                    prev_attestation_sha256 TEXT NOT NULL DEFAULT '',
                    attestation_sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pg_gov_audit_ticket
                ON batuta_governance_audit_events (ticket_id, created_at)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS batuta_revoked_tokens (
                    jti TEXT PRIMARY KEY,
                    revoked_by TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    revoked_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pg_revoked_tokens_at
                ON batuta_revoked_tokens (revoked_at)
                """
            )
            conn.commit()

    def record_decision(
        self,
        *,
        thread_id: str,
        ticket_id: str,
        hitl_stage: str,
        decision: str,
        reviewer_identity: str,
        revision_instructions: str | None = None,
        diff_sha256: str = "",
    ) -> AuditAttestationRecord:
        created_at = datetime.now(UTC).isoformat()
        event_id = f"AUD-{uuid.uuid4().hex[:12]}"
        with self._pg_connect() as conn:
            prev_row = conn.execute(
                """
                SELECT attestation_sha256
                FROM batuta_governance_audit_events
                ORDER BY created_at DESC, audit_event_id DESC
                LIMIT 1
                """
            ).fetchone()
            prev_digest = str(prev_row["attestation_sha256"]) if prev_row is not None else ""
            digest = compute_attestation_sha256(
                audit_event_id=event_id,
                thread_id=thread_id,
                ticket_id=ticket_id,
                hitl_stage=hitl_stage,
                decision=decision,
                reviewer_identity=reviewer_identity,
                revision_instructions=revision_instructions,
                diff_sha256=diff_sha256,
                prev_attestation_sha256=prev_digest,
                created_at=created_at,
            )
            record = AuditAttestationRecord(
                audit_event_id=event_id,
                thread_id=thread_id,
                ticket_id=ticket_id,
                hitl_stage=hitl_stage,
                decision=decision,
                reviewer_identity=reviewer_identity,
                revision_instructions=revision_instructions,
                diff_sha256=diff_sha256,
                prev_attestation_sha256=prev_digest,
                attestation_sha256=digest,
                created_at=created_at,
            )
            conn.execute(
                """
                INSERT INTO batuta_governance_audit_events (
                    audit_event_id, thread_id, ticket_id, hitl_stage, decision,
                    reviewer_identity, revision_instructions, diff_sha256,
                    prev_attestation_sha256, attestation_sha256, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    record.audit_event_id,
                    record.thread_id,
                    record.ticket_id,
                    record.hitl_stage,
                    record.decision,
                    record.reviewer_identity,
                    record.revision_instructions,
                    record.diff_sha256,
                    record.prev_attestation_sha256,
                    record.attestation_sha256,
                    record.created_at,
                ),
            )
            conn.commit()
        return record

    def list_events(
        self,
        ticket_id: str | None = None,
        *,
        limit: int | None = None,
        descending: bool = False,
    ) -> list[AuditAttestationRecord]:
        where_clause = "WHERE ticket_id = %s" if ticket_id else ""
        order = "DESC" if descending else "ASC"
        params: list[Any] = [ticket_id] if ticket_id else []
        limit_clause = ""
        if limit is not None:
            limit_clause = " LIMIT %s"
            params.append(max(1, int(limit)))
        with self._pg_connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM batuta_governance_audit_events {where_clause} "
                f"ORDER BY created_at {order}{limit_clause}",
                tuple(params),
            ).fetchall()
        return [AuditAttestationRecord(**r) for r in rows]

    def revoke_token(self, jti: str, *, revoked_by: str = "admin", reason: str = "") -> None:
        now = datetime.now(UTC).isoformat()
        clean_jti = jti.strip()
        if not clean_jti:
            return
        with self._pg_connect() as conn:
            conn.execute(
                """
                INSERT INTO batuta_revoked_tokens (jti, revoked_by, reason, revoked_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (jti) DO UPDATE SET
                    revoked_by = EXCLUDED.revoked_by,
                    reason = EXCLUDED.reason,
                    revoked_at = EXCLUDED.revoked_at
                """,
                (clean_jti, revoked_by.strip() or "admin", reason.strip(), now),
            )
            conn.commit()

    def is_token_revoked(self, jti: str) -> bool:
        clean_jti = (jti or "").strip()
        if not clean_jti:
            return False
        with self._pg_connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM batuta_revoked_tokens WHERE jti = %s LIMIT 1", (clean_jti,)
            ).fetchone()
            return row is not None

    def prune_revoked_tokens_older_than(
        self,
        days: int,
        *,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> int:
        ref_time = now or datetime.now(UTC)
        cutoff = (ref_time - timedelta(days=max(0, int(days)))).isoformat()
        with self._pg_connect() as conn:
            if dry_run:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM batuta_revoked_tokens WHERE revoked_at < %s",
                    (cutoff,),
                ).fetchone()
                return int(row["cnt"]) if row else 0
            cur = conn.execute(
                "DELETE FROM batuta_revoked_tokens WHERE revoked_at < %s",
                (cutoff,),
            )
            conn.commit()
            return int(getattr(cur, "rowcount", 0) or 0)


class PostgresKnowledgeStore(KnowledgeStore):
    """Multi-host PostgreSQL-backed living codebase memory store with transactional upserts."""

    def __init__(
        self,
        dsn: str,
        knowledge_dir: str | Path = ".batuta/knowledge",
        *,
        auto_init: bool = True,
        use_pool: bool = True,
        embedder: Any | None = None,
    ) -> None:
        self.dsn = dsn
        self.knowledge_dir = Path(knowledge_dir)
        self.embedder = embedder
        self._use_pool = use_pool
        self.entries: dict[str, KnowledgeEntry] = {}
        self.quarantined: dict[str, KnowledgeEntry] = {}
        self._embedding_cache: dict[tuple[str, str], list[float]] = {}
        self._loaded_entry_ids: set[str] = set()
        self._loaded_quarantined_ids: set[str] = set()
        self._dirty_ids: set[str] = set()
        self._pruned_ids: set[str] = set()
        self._lock = threading.RLock()
        if auto_init:
            self._init_db()
            self._load()

    def _pg_connect(self) -> Any:
        return _acquire_pg_connection(self.dsn, use_pool=self._use_pool)

    def _init_db(self) -> None:
        with self._pg_connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS batuta_knowledge_entries (
                    entry_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    category TEXT NOT NULL,
                    payload_json JSONB NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pg_knowledge_state
                ON batuta_knowledge_entries (state, category)
                """
            )
            conn.commit()

    def _load(self) -> None:
        with self._lock:
            self.entries = {}
            self.quarantined = {}
            self._embedding_cache.clear()
            with self._pg_connect() as conn:
                rows = conn.execute(
                    "SELECT entry_id, state, payload_json FROM batuta_knowledge_entries "
                    "WHERE state != 'PRUNED'"
                ).fetchall()
            for row in rows:
                raw_payload = row["payload_json"]
                data = (
                    json.loads(raw_payload) if isinstance(raw_payload, str) else dict(raw_payload)
                )
                entry = KnowledgeEntry(**data)
                if entry.state == "QUARANTINED":
                    self.quarantined[entry.entry_id] = entry
                elif entry.state != "PRUNED":
                    self.entries[entry.entry_id] = entry
            self._loaded_entry_ids = set(self.entries.keys())
            self._loaded_quarantined_ids = set(self.quarantined.keys())

    def refresh(self) -> None:
        """Reloads latest multi-host knowledge entries from PostgreSQL while keeping local dirty edits."""
        with self._lock:
            dirty_entries = {
                eid: self.entries[eid] for eid in self._dirty_ids if eid in self.entries
            }
            dirty_quar = {
                eid: self.quarantined[eid] for eid in self._dirty_ids if eid in self.quarantined
            }
            pruned = set(self._pruned_ids)
            self._load()
            for pid in pruned:
                self.entries.pop(pid, None)
                self.quarantined.pop(pid, None)
            for eid, entry in dirty_entries.items():
                self.entries[eid] = entry
                self.quarantined.pop(eid, None)
            for qid, qentry in dirty_quar.items():
                self.quarantined[qid] = qentry
                self.entries.pop(qid, None)
            self._pruned_ids = pruned
            self._dirty_ids = set(dirty_entries.keys()) | set(dirty_quar.keys())

    def save(self) -> None:
        with self._lock:
            now = datetime.now(UTC).isoformat()
            loaded_ids = self._loaded_entry_ids | self._loaded_quarantined_ids
            all_current = list(self.entries.values()) + list(self.quarantined.values())
            to_upsert = [
                entry
                for entry in all_current
                if entry.entry_id in self._dirty_ids or entry.entry_id not in loaded_ids
            ]
            if not self._pruned_ids and not to_upsert:
                return
            with self._pg_connect() as conn:
                if self._pruned_ids:
                    conn.execute(
                        "DELETE FROM batuta_knowledge_entries WHERE entry_id = ANY(%s)",
                        (sorted(self._pruned_ids),),
                    )
                if to_upsert:
                    upsert_sql = """
                        INSERT INTO batuta_knowledge_entries (
                            entry_id, state, category, payload_json, updated_at
                        ) VALUES (%s, %s, %s, %s::jsonb, %s)
                        ON CONFLICT (entry_id) DO UPDATE SET
                            state = EXCLUDED.state,
                            category = EXCLUDED.category,
                            payload_json = EXCLUDED.payload_json,
                            updated_at = EXCLUDED.updated_at
                        """
                    upsert_rows = [
                        (
                            entry.entry_id,
                            entry.state,
                            entry.category,
                            json.dumps(entry.model_dump()),
                            now,
                        )
                        for entry in to_upsert
                    ]
                    if hasattr(conn, "cursor"):
                        with conn.cursor() as cur:
                            cur.executemany(upsert_sql, upsert_rows)
                    else:
                        for row_params in upsert_rows:
                            conn.execute(upsert_sql, row_params)
                conn.commit()
            self._loaded_entry_ids = set(self.entries.keys())
            self._loaded_quarantined_ids = set(self.quarantined.keys())
            self._dirty_ids.clear()
            self._pruned_ids.clear()
