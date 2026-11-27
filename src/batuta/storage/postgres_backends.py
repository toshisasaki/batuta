import atexit
import json
import threading
import uuid
from datetime import UTC, datetime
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
    """Returns a shared bounded psycopg_pool.ConnectionPool for the given DSN."""
    with _PG_POOL_LOCK:
        pool = _PG_POOLS.get(dsn)
        if pool is None or getattr(pool, "closed", False):
            pool = ConnectionPool(
                conninfo=dsn,
                min_size=min_size,
                max_size=max_size,
                kwargs={"row_factory": dict_row},
                open=True,
            )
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
        self.db_path = Path(dsn)
        self._use_pool = use_pool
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
                    embedding_json JSONB NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pg_backlog_sched
                ON batuta_backlog_tickets (status, track, priority_score DESC, created_at ASC)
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
                    target_files_json = EXCLUDED.target_files_json,
                    assigned_rank = EXCLUDED.assigned_rank,
                    requires_hitl_gate = EXCLUDED.requires_hitl_gate,
                    duplicate_of_id = EXCLUDED.duplicate_of_id,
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
        with self._pg_connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM batuta_backlog_tickets
                WHERE track = 'TRACK_A_FEATURE' AND status = 'QUEUED'
                LIMIT 1
                """
            ).fetchone()
            return row is not None

    def peek_next_runnable(self) -> BacklogTicket | None:
        with self._pg_connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM batuta_backlog_tickets
                WHERE status IN ('QUEUED', 'PAUSED_PREEMPTED')
                ORDER BY
                  CASE WHEN track = 'TRACK_A_FEATURE' THEN 0 ELSE 1 END ASC,
                  priority_score DESC,
                  created_at ASC
                LIMIT 1
                """
            ).fetchone()
            return self._dict_to_ticket(row) if row is not None else None

    def claim_next_runnable(self) -> tuple[BacklogTicket, TicketQueueStatus] | None:
        now = datetime.now(UTC).isoformat()
        with self._pg_connect() as conn:
            row = conn.execute(
                """
                WITH next_ticket AS (
                    SELECT ticket_id, status AS prior_status
                    FROM batuta_backlog_tickets
                    WHERE status IN ('QUEUED', 'PAUSED_PREEMPTED')
                    ORDER BY
                      CASE WHEN track = 'TRACK_A_FEATURE' THEN 0 ELSE 1 END ASC,
                      priority_score DESC,
                      created_at ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                UPDATE batuta_backlog_tickets AS b
                SET status = 'IN_PROGRESS', updated_at = %s
                FROM next_ticket
                WHERE b.ticket_id = next_ticket.ticket_id
                RETURNING b.*, next_ticket.prior_status
                """,
                (now,),
            ).fetchone()
            conn.commit()
            if row is None:
                return None
            prior_status: TicketQueueStatus = row["prior_status"]
            return self._dict_to_ticket(row), prior_status

    def mark_preempted(self, ticket_id: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._pg_connect() as conn:
            conn.execute(
                """
                UPDATE batuta_backlog_tickets
                SET status = 'PAUSED_PREEMPTED',
                    preempted_count = preempted_count + 1,
                    updated_at = %s
                WHERE ticket_id = %s
                """,
                (now, ticket_id),
            )
            conn.commit()

    def update_status(
        self,
        ticket_id: str,
        status: TicketQueueStatus,
        pr_url: str | None = None,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        with self._pg_connect() as conn:
            if pr_url is not None:
                conn.execute(
                    """
                    UPDATE batuta_backlog_tickets
                    SET status = %s, pr_url = %s, updated_at = %s
                    WHERE ticket_id = %s
                    """,
                    (status, pr_url, now, ticket_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE batuta_backlog_tickets
                    SET status = %s, updated_at = %s
                    WHERE ticket_id = %s
                    """,
                    (status, now, ticket_id),
                )
            conn.commit()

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
        with self._pg_connect() as conn:
            if status is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM batuta_backlog_tickets
                    WHERE status = %s
                    ORDER BY
                      CASE WHEN track = 'TRACK_A_FEATURE' THEN 0 ELSE 1 END ASC,
                      priority_score DESC,
                      created_at ASC
                    LIMIT %s
                    """,
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM batuta_backlog_tickets
                    ORDER BY
                      CASE WHEN track = 'TRACK_A_FEATURE' THEN 0 ELSE 1 END ASC,
                      priority_score DESC,
                      created_at ASC
                    LIMIT %s
                    """,
                    (limit,),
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
                SELECT COALESCE(SUM(total_tokens), 0) AS total_tokens,
                       COALESCE(SUM(estimated_cost_usd), 0.0) AS total_cost_usd,
                       COUNT(*) AS span_count
                FROM batuta_telemetry_spans
                WHERE ticket_id = %s
                """,
                (ticket_id,),
            ).fetchone()
        return TicketBudgetSnapshot(
            ticket_id=ticket_id,
            total_tokens=int(row["total_tokens"]) if row else 0,
            total_cost_usd=float(row["total_cost_usd"]) if row else 0.0,
            span_count=int(row["span_count"]) if row else 0,
        )

    def get_daily_cost_usd(self, utc_date_prefix: str | None = None) -> float:
        prefix = utc_date_prefix or datetime.now(UTC).date().isoformat()
        with self._pg_connect() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(estimated_cost_usd), 0.0) AS daily_cost
                FROM batuta_telemetry_spans
                WHERE started_at LIKE %s
                """,
                (f"{prefix}%",),
            ).fetchone()
        return float(row["daily_cost"]) if row else 0.0

    def list_spans(self, ticket_id: str | None = None, limit: int = 500) -> list[SpanRecord]:
        with self._pg_connect() as conn:
            if ticket_id:
                rows = conn.execute(
                    """
                    SELECT * FROM batuta_telemetry_spans
                    WHERE ticket_id = %s
                    ORDER BY started_at ASC
                    LIMIT %s
                    """,
                    (ticket_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM batuta_telemetry_spans
                    ORDER BY started_at ASC
                    LIMIT %s
                    """,
                    (limit,),
                ).fetchall()
        return [SpanRecord(**r) for r in rows]

    def export_to_jsonl(self, output_path: str | Path, ticket_id: str | None = None) -> int:
        exporter = JsonlFileExporter(output_path)
        spans = self.list_spans(ticket_id=ticket_id, limit=10000)
        for sp in spans:
            exporter.export_span(sp)
        return len(spans)

    def get_dashboard_metrics(self) -> TelemetryDashboardMetrics:
        spans = self.list_spans(limit=10000)
        tickets = {s.ticket_id for s in spans}
        total_tokens = sum(s.total_tokens for s in spans)
        total_cost = sum(s.estimated_cost_usd for s in spans)
        saved_tokens = sum(s.estimated_tokens_saved for s in spans)
        today_prefix = datetime.now(UTC).date().isoformat()
        daily_cost = sum(
            s.estimated_cost_usd for s in spans if s.started_at.startswith(today_prefix)
        )

        debate_spans = [s for s in spans if s.phase == "DEBATE"]
        debate_tickets = {s.ticket_id for s in debate_spans}
        avg_turns = (len(debate_spans) / len(debate_tickets)) if debate_tickets else 0.0
        deadlocks = sum(1 for s in debate_spans if s.status == "HITL_PAUSED")
        deadlock_rate = (deadlocks / len(debate_tickets)) if debate_tickets else 0.0

        verify_spans = [s for s in spans if s.phase == "VERIFY"]
        verify_ok = sum(1 for s in verify_spans if s.status == "OK")
        verify_pass_rate = (verify_ok / len(verify_spans)) if verify_spans else 0.0

        by_role: dict[str, dict[str, Any]] = {}
        for s in spans:
            bucket = by_role.setdefault(
                s.agent_role,
                {"spans": 0, "tokens": 0, "cost_usd": 0.0, "ok_count": 0, "err_count": 0},
            )
            bucket["spans"] += 1
            bucket["tokens"] += s.total_tokens
            bucket["cost_usd"] = round(bucket["cost_usd"] + s.estimated_cost_usd, 6)
            if s.status == "OK":
                bucket["ok_count"] += 1
            else:
                bucket["err_count"] += 1

        return TelemetryDashboardMetrics(
            total_tickets_tracked=len(tickets),
            total_spans=len(spans),
            total_tokens=total_tokens,
            total_cost_usd=round(total_cost, 6),
            daily_cost_usd=round(daily_cost, 6),
            debate_average_turns=round(avg_turns, 2),
            debate_deadlock_rate=round(deadlock_rate, 4),
            verification_pass_rate=round(verify_pass_rate, 4),
            estimated_tokens_saved_by_hydration=saved_tokens,
            by_role=by_role,
        )


class PostgresGovernanceAuditLog(GovernanceAuditLog):
    """Multi-host PostgreSQL immutable audit log for SHA-256 human approval attestations."""

    def __init__(self, dsn: str, *, auto_init: bool = True, use_pool: bool = True) -> None:
        self.dsn = dsn
        self.db_path = Path(dsn)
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
        digest = compute_attestation_sha256(
            thread_id=thread_id,
            ticket_id=ticket_id,
            hitl_stage=hitl_stage,
            decision=decision,
            reviewer_identity=reviewer_identity,
            revision_instructions=revision_instructions,
            diff_sha256=diff_sha256,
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
            attestation_sha256=digest,
            created_at=created_at,
        )
        with self._pg_connect() as conn:
            conn.execute(
                """
                INSERT INTO batuta_governance_audit_events (
                    audit_event_id, thread_id, ticket_id, hitl_stage, decision,
                    reviewer_identity, revision_instructions, diff_sha256,
                    attestation_sha256, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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
                    record.attestation_sha256,
                    record.created_at,
                ),
            )
            conn.commit()
        return record

    def list_events(self, ticket_id: str | None = None) -> list[AuditAttestationRecord]:
        with self._pg_connect() as conn:
            if ticket_id:
                rows = conn.execute(
                    """
                    SELECT * FROM batuta_governance_audit_events
                    WHERE ticket_id = %s
                    ORDER BY created_at ASC
                    """,
                    (ticket_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM batuta_governance_audit_events ORDER BY created_at ASC"
                ).fetchall()
        return [AuditAttestationRecord(**r) for r in rows]
