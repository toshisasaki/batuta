import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from batuta.triage.schemas import IncomingWorkItem, TriageDecision

TicketQueueStatus = Literal[
    "QUEUED",
    "IN_PROGRESS",
    "PAUSED_PREEMPTED",
    "PR_READY",
    "MERGED",
    "DUPLICATE",
    "ESCALATED_HITL",
    "FAILED",
]


class BacklogTicket(BaseModel):
    ticket_id: str
    track: Literal["TRACK_A_FEATURE", "TRACK_B_BUG"]
    priority_score: int = Field(ge=1, le=100)
    status: TicketQueueStatus = "QUEUED"
    title: str
    description: str
    repo_url: str = "."
    base_branch: str = "main"
    target_files: list[str] = Field(default_factory=list)
    assigned_rank: int = 1
    requires_hitl_gate: bool = False
    duplicate_of_id: str | None = None
    github_issue_number: int | None = None
    thread_id: str
    pr_url: str | None = None
    preempted_count: int = 0
    claimed_by: str | None = None
    claimed_at: str | None = None
    heartbeat_at: str | None = None
    retry_count: int = 0
    next_retry_at: str | None = None
    embedding: list[float] = Field(default_factory=list)
    created_at: str
    updated_at: str


class BacklogStore:
    """Durable SQLite-backed dual-track priority queue (Track A Features vs. Track B Bugs)."""

    def __init__(self, db_path: str | Path = ".batuta/backlog.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS backlog_tickets (
                    ticket_id TEXT PRIMARY KEY,
                    track TEXT NOT NULL,
                    priority_score INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    repo_url TEXT NOT NULL,
                    base_branch TEXT NOT NULL,
                    target_files_json TEXT NOT NULL,
                    assigned_rank INTEGER NOT NULL,
                    requires_hitl_gate INTEGER NOT NULL,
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
                    embedding_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            existing_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(backlog_tickets)").fetchall()
            }
            for col in (
                "claimed_by",
                "claimed_at",
                "heartbeat_at",
                "prior_status_before_claim",
                "next_retry_at",
            ):
                if col not in existing_cols:
                    conn.execute(f"ALTER TABLE backlog_tickets ADD COLUMN {col} TEXT")
            if "retry_count" not in existing_cols:
                conn.execute(
                    "ALTER TABLE backlog_tickets ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0"
                )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_backlog_sched
                ON backlog_tickets (status, track, priority_score DESC, created_at ASC)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_backlog_github_issue
                ON backlog_tickets (github_issue_number)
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

    @staticmethod
    def _row_to_ticket(row: sqlite3.Row) -> BacklogTicket:
        keys = set(row.keys())
        return BacklogTicket(
            ticket_id=row["ticket_id"],
            track=row["track"],
            priority_score=int(row["priority_score"]),
            status=row["status"],
            title=row["title"],
            description=row["description"],
            repo_url=row["repo_url"],
            base_branch=row["base_branch"],
            target_files=json.loads(row["target_files_json"]),
            assigned_rank=int(row["assigned_rank"]),
            requires_hitl_gate=bool(row["requires_hitl_gate"]),
            duplicate_of_id=row["duplicate_of_id"],
            github_issue_number=row["github_issue_number"],
            thread_id=row["thread_id"],
            pr_url=row["pr_url"],
            preempted_count=int(row["preempted_count"]),
            claimed_by=row["claimed_by"] if "claimed_by" in keys else None,
            claimed_at=row["claimed_at"] if "claimed_at" in keys else None,
            heartbeat_at=row["heartbeat_at"] if "heartbeat_at" in keys else None,
            retry_count=int(row["retry_count"])
            if "retry_count" in keys and row["retry_count"] is not None
            else 0,
            next_retry_at=row["next_retry_at"] if "next_retry_at" in keys else None,
            embedding=json.loads(row["embedding_json"]),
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
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO backlog_tickets (
                    ticket_id, track, priority_score, status, title, description,
                    repo_url, base_branch, target_files_json, assigned_rank,
                    requires_hitl_gate, duplicate_of_id, github_issue_number,
                    thread_id, pr_url, preempted_count, embedding_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    1 if ticket.requires_hitl_gate else 0,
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
        return ticket

    def has_queued_track_a(self) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM backlog_tickets
                WHERE track = 'TRACK_A_FEATURE' AND status = 'QUEUED'
                LIMIT 1
                """
            ).fetchone()
            return row is not None

    def peek_next_runnable(self) -> BacklogTicket | None:
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM backlog_tickets
                WHERE status IN ('QUEUED', 'PAUSED_PREEMPTED')
                  AND (next_retry_at IS NULL OR next_retry_at <= ?)
                ORDER BY
                  CASE WHEN track = 'TRACK_A_FEATURE' THEN 0 ELSE 1 END ASC,
                  priority_score DESC,
                  created_at ASC
                LIMIT 1
                """,
                (now,),
            ).fetchone()
            return self._row_to_ticket(row) if row is not None else None

    def claim_next_runnable(
        self, worker_id: str | None = None
    ) -> tuple[BacklogTicket, TicketQueueStatus] | None:
        """Atomically claims highest-priority runnable ticket and returns (ticket, prior_status)."""
        now = datetime.now(UTC).isoformat()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM backlog_tickets
                WHERE status IN ('QUEUED', 'PAUSED_PREEMPTED')
                  AND (next_retry_at IS NULL OR next_retry_at <= ?)
                ORDER BY
                  CASE WHEN track = 'TRACK_A_FEATURE' THEN 0 ELSE 1 END ASC,
                  priority_score DESC,
                  created_at ASC
                LIMIT 1
                """,
                (now,),
            ).fetchone()
            if row is None:
                conn.rollback()
                return None

            prior_status: TicketQueueStatus = row["status"]
            conn.execute(
                """
                UPDATE backlog_tickets
                SET status = 'IN_PROGRESS',
                    claimed_by = ?,
                    claimed_at = ?,
                    heartbeat_at = ?,
                    prior_status_before_claim = ?,
                    next_retry_at = NULL,
                    updated_at = ?
                WHERE ticket_id = ?
                """,
                (worker_id or "local-worker", now, now, prior_status, now, row["ticket_id"]),
            )
            updated_row = conn.execute(
                "SELECT * FROM backlog_tickets WHERE ticket_id = ?", (row["ticket_id"],)
            ).fetchone()
            conn.commit()
            assert updated_row is not None
            return self._row_to_ticket(updated_row), prior_status
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def heartbeat_ticket(self, ticket_id: str, worker_id: str) -> bool:
        """Refreshes the lease heartbeat for an actively executing IN_PROGRESS ticket."""
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE backlog_tickets
                SET heartbeat_at = ?, updated_at = ?
                WHERE ticket_id = ? AND status = 'IN_PROGRESS' AND claimed_by = ?
                """,
                (now, now, ticket_id, worker_id),
            )
            return cur.rowcount > 0

    def reap_stale_leases(
        self,
        lease_ttl_seconds: float = 900.0,
        now: datetime | None = None,
    ) -> list[str]:
        """Requeues IN_PROGRESS tickets whose worker heartbeat has expired past lease_ttl_seconds."""
        ref_time = now or datetime.now(UTC)
        cutoff = (ref_time - timedelta(seconds=lease_ttl_seconds)).isoformat()
        now_iso = ref_time.isoformat()
        recovered: list[str] = []
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT ticket_id, prior_status_before_claim
                FROM backlog_tickets
                WHERE status = 'IN_PROGRESS'
                  AND COALESCE(heartbeat_at, claimed_at, updated_at) < ?
                """,
                (cutoff,),
            ).fetchall()
            for r in rows:
                tid = str(r["ticket_id"])
                restore = (
                    str(r["prior_status_before_claim"])
                    if r["prior_status_before_claim"] in ("QUEUED", "PAUSED_PREEMPTED")
                    else "QUEUED"
                )
                conn.execute(
                    """
                    UPDATE backlog_tickets
                    SET status = ?,
                        claimed_by = NULL,
                        claimed_at = NULL,
                        heartbeat_at = NULL,
                        prior_status_before_claim = NULL,
                        updated_at = ?
                    WHERE ticket_id = ?
                    """,
                    (restore, now_iso, tid),
                )
                recovered.append(tid)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return recovered

    def schedule_retry(
        self,
        ticket_id: str,
        delay_seconds: float,
        *,
        max_retries: int = 3,
    ) -> tuple[bool, int]:
        """Schedules exponential-backoff retry if under max_retries, else marks ticket FAILED."""
        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()
        next_at = (now_dt + timedelta(seconds=max(0.0, float(delay_seconds)))).isoformat()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT retry_count FROM backlog_tickets WHERE ticket_id = ?",
                (ticket_id,),
            ).fetchone()
            current_retries = (
                int(row["retry_count"]) if row and row["retry_count"] is not None else 0
            )
            new_retries = current_retries + 1
            if new_retries <= max_retries:
                conn.execute(
                    """
                    UPDATE backlog_tickets
                    SET status = 'QUEUED',
                        retry_count = ?,
                        next_retry_at = ?,
                        claimed_by = NULL,
                        claimed_at = NULL,
                        heartbeat_at = NULL,
                        prior_status_before_claim = NULL,
                        updated_at = ?
                    WHERE ticket_id = ?
                    """,
                    (new_retries, next_at, now_iso, ticket_id),
                )
                conn.commit()
                return True, new_retries
            conn.execute(
                """
                UPDATE backlog_tickets
                SET status = 'FAILED',
                    retry_count = ?,
                    next_retry_at = NULL,
                    claimed_by = NULL,
                    claimed_at = NULL,
                    heartbeat_at = NULL,
                    prior_status_before_claim = NULL,
                    updated_at = ?
                WHERE ticket_id = ?
                """,
                (new_retries, now_iso, ticket_id),
            )
            conn.commit()
            return False, new_retries
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def mark_preempted(self, ticket_id: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE backlog_tickets
                SET status = 'PAUSED_PREEMPTED',
                    preempted_count = preempted_count + 1,
                    claimed_by = NULL,
                    claimed_at = NULL,
                    heartbeat_at = NULL,
                    prior_status_before_claim = NULL,
                    updated_at = ?
                WHERE ticket_id = ?
                """,
                (now, ticket_id),
            )

    def update_status(
        self,
        ticket_id: str,
        status: TicketQueueStatus,
        pr_url: str | None = None,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            if pr_url is not None:
                conn.execute(
                    """
                    UPDATE backlog_tickets
                    SET status = ?,
                        pr_url = ?,
                        claimed_by = NULL,
                        claimed_at = NULL,
                        heartbeat_at = NULL,
                        prior_status_before_claim = NULL,
                        updated_at = ?
                    WHERE ticket_id = ?
                    """,
                    (status, pr_url, now, ticket_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE backlog_tickets
                    SET status = ?,
                        claimed_by = NULL,
                        claimed_at = NULL,
                        heartbeat_at = NULL,
                        prior_status_before_claim = NULL,
                        updated_at = ?
                    WHERE ticket_id = ?
                    """,
                    (status, now, ticket_id),
                )

    def update_priority(self, ticket_id: str, priority_score: int) -> BacklogTicket:
        clamped = max(1, min(int(priority_score), 100))
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE backlog_tickets
                SET priority_score = ?, updated_at = ?
                WHERE ticket_id = ?
                """,
                (clamped, now, ticket_id),
            )
            row = conn.execute(
                "SELECT * FROM backlog_tickets WHERE ticket_id = ?", (ticket_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"Ticket not found: {ticket_id}")
        return self._row_to_ticket(row)

    def list_tickets(
        self,
        status: str | None = None,
        limit: int = 50,
    ) -> list[BacklogTicket]:
        with self._connect() as conn:
            if status is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM backlog_tickets
                    WHERE status = ?
                    ORDER BY
                      CASE WHEN track = 'TRACK_A_FEATURE' THEN 0 ELSE 1 END ASC,
                      priority_score DESC,
                      created_at ASC
                    LIMIT ?
                    """,
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM backlog_tickets
                    ORDER BY
                      CASE WHEN track = 'TRACK_A_FEATURE' THEN 0 ELSE 1 END ASC,
                      priority_score DESC,
                      created_at ASC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [self._row_to_ticket(r) for r in rows]

    def list_active_for_dedup(self) -> list[BacklogTicket]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM backlog_tickets
                WHERE status NOT IN ('MERGED', 'DUPLICATE', 'FAILED')
                ORDER BY created_at ASC
                """
            ).fetchall()
            return [self._row_to_ticket(r) for r in rows]

    def get_ticket(self, ticket_id: str) -> BacklogTicket | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM backlog_tickets WHERE ticket_id = ?", (ticket_id,)
            ).fetchone()
            return self._row_to_ticket(row) if row is not None else None

    def set_control_flag(self, key: str, value: str) -> None:
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO batuta_control_flags (flag_key, flag_value, updated_at)
                VALUES (?, ?, ?)
                """,
                (key, value, now),
            )

    def get_control_flag(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT flag_value FROM batuta_control_flags WHERE flag_key = ?", (key,)
            ).fetchone()
            return str(row["flag_value"]) if row is not None else None
