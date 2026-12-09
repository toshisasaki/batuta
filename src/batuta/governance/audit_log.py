import hashlib
import hmac
import json
import os
import sqlite3
import uuid
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import BaseModel

from batuta.sqlite_utils import init_sqlite_wal, sqlite_connection


class AuditAttestationRecord(BaseModel):
    audit_event_id: str
    thread_id: str
    ticket_id: str
    hitl_stage: str
    decision: str
    reviewer_identity: str
    revision_instructions: str | None = None
    diff_sha256: str = ""
    prev_attestation_sha256: str = ""
    attestation_sha256: str
    created_at: str


def compute_attestation_sha256(
    *,
    audit_event_id: str = "",
    thread_id: str,
    ticket_id: str,
    hitl_stage: str,
    decision: str,
    reviewer_identity: str,
    revision_instructions: str | None,
    diff_sha256: str,
    created_at: str,
    prev_attestation_sha256: str = "",
    hmac_key: str | None = None,
) -> str:
    canonical = json.dumps(
        {
            "audit_event_id": audit_event_id,
            "created_at": created_at,
            "decision": decision,
            "diff_sha256": diff_sha256,
            "hitl_stage": hitl_stage,
            "prev_attestation_sha256": prev_attestation_sha256,
            "reviewer_identity": reviewer_identity,
            "revision_instructions": revision_instructions or "",
            "thread_id": thread_id,
            "ticket_id": ticket_id,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    key = hmac_key if hmac_key is not None else os.environ.get("BATUTA_AUDIT_HMAC_KEY", "")
    if key:
        return hmac.new(key.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    return hashlib.sha256(canonical).hexdigest()


class GovernanceAuditLog:
    """Append-only SQLite audit trail recording human approval attestations with chained digests."""

    def __init__(self, db_path: str | Path = ".batuta/governance_audit.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self, *, immediate: bool = False) -> AbstractContextManager[sqlite3.Connection]:
        return sqlite_connection(self.db_path, row_factory=sqlite3.Row, immediate=immediate)

    def _init_db(self) -> None:
        init_sqlite_wal(self.db_path)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS governance_audit_events (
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
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(governance_audit_events)").fetchall()
            }
            if "prev_attestation_sha256" not in cols:
                conn.execute(
                    "ALTER TABLE governance_audit_events "
                    "ADD COLUMN prev_attestation_sha256 TEXT NOT NULL DEFAULT ''"
                )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_gov_audit_ticket
                ON governance_audit_events (ticket_id, created_at)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_gov_audit_created
                ON governance_audit_events (created_at)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS revoked_tokens (
                    jti TEXT PRIMARY KEY,
                    revoked_by TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    revoked_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_revoked_tokens_at
                ON revoked_tokens (revoked_at)
                """
            )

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
        with self._connect(immediate=True) as conn:
            prev_row = conn.execute(
                """
                SELECT attestation_sha256
                FROM governance_audit_events
                ORDER BY rowid DESC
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
                INSERT INTO governance_audit_events (
                    audit_event_id, thread_id, ticket_id, hitl_stage, decision,
                    reviewer_identity, revision_instructions, diff_sha256,
                    prev_attestation_sha256, attestation_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
        return record

    def list_events(
        self,
        ticket_id: str | None = None,
        *,
        limit: int | None = None,
        descending: bool = False,
    ) -> list[AuditAttestationRecord]:
        where_clause = "WHERE ticket_id = ?" if ticket_id else ""
        order = "DESC" if descending else "ASC"
        params: list[object] = [ticket_id] if ticket_id else []
        limit_clause = ""
        if limit is not None:
            limit_clause = " LIMIT ?"
            params.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM governance_audit_events {where_clause} "
                f"ORDER BY created_at {order}, rowid {order}{limit_clause}",
                tuple(params),
            ).fetchall()
            return [AuditAttestationRecord(**dict(r)) for r in rows]

    @staticmethod
    def verify_record(record: AuditAttestationRecord, *, hmac_key: str | None = None) -> bool:
        expected = compute_attestation_sha256(
            audit_event_id=record.audit_event_id,
            thread_id=record.thread_id,
            ticket_id=record.ticket_id,
            hitl_stage=record.hitl_stage,
            decision=record.decision,
            reviewer_identity=record.reviewer_identity,
            revision_instructions=record.revision_instructions,
            diff_sha256=record.diff_sha256,
            prev_attestation_sha256=record.prev_attestation_sha256,
            created_at=record.created_at,
            hmac_key=hmac_key,
        )
        return hmac.compare_digest(expected, record.attestation_sha256)

    def revoke_token(self, jti: str, *, revoked_by: str = "admin", reason: str = "") -> None:
        now = datetime.now(UTC).isoformat()
        clean_jti = jti.strip()
        if not clean_jti:
            return
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO revoked_tokens (jti, revoked_by, reason, revoked_at)
                VALUES (?, ?, ?, ?)
                """,
                (clean_jti, revoked_by.strip() or "admin", reason.strip(), now),
            )

    def is_token_revoked(self, jti: str) -> bool:
        clean_jti = (jti or "").strip()
        if not clean_jti:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM revoked_tokens WHERE jti = ? LIMIT 1",
                (clean_jti,),
            ).fetchone()
            return row is not None

    def prune_revoked_tokens_older_than(
        self,
        days: int,
        *,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> int:
        """Deletes (or counts in dry_run) revoked token tombstones older than `days`."""
        ref_time = (now or datetime.now(UTC)).astimezone(UTC)
        cutoff = (ref_time - timedelta(days=max(0, int(days)))).isoformat()
        with self._connect() as conn:
            if dry_run:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM revoked_tokens WHERE revoked_at < ?",
                    (cutoff,),
                ).fetchone()
                return int(row["cnt"]) if row is not None else 0
            cur = conn.execute(
                "DELETE FROM revoked_tokens WHERE revoked_at < ?",
                (cutoff,),
            )
            return int(cur.rowcount or 0)
