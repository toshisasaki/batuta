import sqlite3
import uuid
from contextlib import AbstractContextManager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from batuta.sqlite_utils import init_sqlite_wal, sqlite_connection
from batuta.telemetry.exporters import JsonlFileExporter, SpanExporter
from batuta.telemetry.schemas import (
    SpanRecord,
    TelemetryDashboardMetrics,
    TicketBudgetSnapshot,
)


def _utc_day_bounds(day_utc: str | None = None) -> tuple[str, str]:
    prefix = day_utc or datetime.now(UTC).strftime("%Y-%m-%d")
    try:
        next_day = (date.fromisoformat(prefix) + timedelta(days=1)).isoformat()
    except ValueError:
        next_day = f"{prefix}\uffff"
    return prefix, next_day


class TelemetryStore:
    """Durable WAL-mode SQLite telemetry store with token-savings & pass-rate queries."""

    def __init__(
        self,
        db_path: str | Path = ".batuta/telemetry.db",
        exporters: list[SpanExporter] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.exporters: list[SpanExporter] = list(exporters or [])
        self._init_db()

    def _connect(self, *, immediate: bool = False) -> AbstractContextManager[sqlite3.Connection]:
        return sqlite_connection(self.db_path, row_factory=sqlite3.Row, immediate=immediate)

    def _init_db(self) -> None:
        init_sqlite_wal(self.db_path)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS telemetry_spans (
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
                    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
                    hydrated_entries_used INTEGER NOT NULL DEFAULT 0,
                    estimated_tokens_saved INTEGER NOT NULL DEFAULT 0,
                    duration_ms REAL NOT NULL DEFAULT 0.0,
                    status TEXT NOT NULL DEFAULT 'OK',
                    error_message TEXT,
                    started_at TEXT NOT NULL,
                    ended_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_telemetry_ticket
                ON telemetry_spans (ticket_id, started_at)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_telemetry_phase
                ON telemetry_spans (phase, agent_role)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_telemetry_started_at
                ON telemetry_spans (started_at)
                """
            )

    def add_exporter(self, exporter: SpanExporter) -> None:
        self.exporters.append(exporter)

    def record_span(self, span: SpanRecord) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO telemetry_spans (
                    span_id, trace_id, parent_span_id, ticket_id, thread_id,
                    agent_role, phase, requested_rank, resolved_rank, provider,
                    model, fallback_index, prompt_tokens, completion_tokens,
                    total_tokens, estimated_cost_usd, hydrated_entries_used,
                    estimated_tokens_saved, duration_ms, status, error_message,
                    started_at, ended_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
        for exporter in self.exporters:
            try:
                exporter.export_span(span)
            except Exception:
                pass

    def get_ticket_usage(self, ticket_id: str) -> TicketBudgetSnapshot:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(estimated_cost_usd), 0.0) AS total_cost_usd,
                    COUNT(*) AS span_count
                FROM telemetry_spans
                WHERE ticket_id = ?
                """,
                (ticket_id,),
            ).fetchone()
            assert row is not None
            return TicketBudgetSnapshot(
                ticket_id=ticket_id,
                prompt_tokens=int(row["prompt_tokens"]),
                completion_tokens=int(row["completion_tokens"]),
                total_tokens=int(row["total_tokens"]),
                total_cost_usd=float(row["total_cost_usd"]),
                span_count=int(row["span_count"]),
            )

    def get_daily_cost_usd(self, day_utc: str | None = None) -> float:
        day_start, day_end = _utc_day_bounds(day_utc)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(estimated_cost_usd), 0.0) AS daily_cost
                FROM telemetry_spans
                WHERE started_at >= ? AND started_at < ?
                """,
                (day_start, day_end),
            ).fetchone()
            assert row is not None
            return float(row["daily_cost"])

    def record_hydration_savings(
        self,
        ticket_id: str,
        thread_id: str,
        active_entries_count: int,
        tokens_saved_per_entry: int = 650,
    ) -> SpanRecord:
        now = datetime.now(UTC).isoformat()
        saved = max(0, active_entries_count) * tokens_saved_per_entry
        span = SpanRecord(
            trace_id=uuid.uuid4().hex,
            span_id=uuid.uuid4().hex[:16],
            ticket_id=ticket_id,
            thread_id=thread_id,
            agent_role="context_hydrator",
            phase="HYDRATE",
            hydrated_entries_used=active_entries_count,
            estimated_tokens_saved=saved,
            status="OK",
            started_at=now,
            ended_at=now,
        )
        self.record_span(span)
        return span

    def list_spans(self, ticket_id: str | None = None, limit: int = 500) -> list[SpanRecord]:
        where_clause = "WHERE ticket_id = ?" if ticket_id else ""
        params: tuple[object, ...] = (ticket_id, limit) if ticket_id else (limit,)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM telemetry_spans
                {where_clause}
                ORDER BY started_at ASC, span_id ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [SpanRecord(**dict(r)) for r in rows]

    def export_to_jsonl(
        self, output_path: str | Path, ticket_id: str | None = None, batch_size: int = 5000
    ) -> int:
        exporter = JsonlFileExporter(output_path)
        exported = 0
        last_started_at: str | None = None
        last_span_id: str | None = None
        with self._connect() as conn:
            while True:
                clauses: list[str] = []
                params: list[object] = []
                if ticket_id:
                    clauses.append("ticket_id = ?")
                    params.append(ticket_id)
                if last_started_at is not None and last_span_id is not None:
                    clauses.append("(started_at > ? OR (started_at = ? AND span_id > ?))")
                    params.extend([last_started_at, last_started_at, last_span_id])
                where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
                params.append(batch_size)
                rows = conn.execute(
                    f"""
                    SELECT * FROM telemetry_spans
                    {where_sql}
                    ORDER BY started_at ASC, span_id ASC
                    LIMIT ?
                    """,
                    tuple(params),
                ).fetchall()
                if not rows:
                    break
                exporter.export_batch([SpanRecord(**dict(r)) for r in rows])
                exported += len(rows)
                if len(rows) < batch_size:
                    break
                last_started_at = str(rows[-1]["started_at"])
                last_span_id = str(rows[-1]["span_id"])
        return exported

    def get_dashboard_metrics(self) -> TelemetryDashboardMetrics:
        day_start, day_end = _utc_day_bounds()
        with self._connect() as conn:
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
                                WHEN started_at >= ? AND started_at < ? THEN estimated_cost_usd
                                ELSE 0.0
                            END
                        ),
                        0.0
                    ) AS daily_cost
                FROM telemetry_spans
                """,
                (day_start, day_end),
            ).fetchone()
            assert totals is not None

            debate_rows = conn.execute(
                """
                SELECT ticket_id, COUNT(*) AS turns,
                       SUM(CASE WHEN status IN ('ERROR', 'HITL_PAUSED') THEN 1 ELSE 0 END) AS failed
                FROM telemetry_spans
                WHERE phase = 'DEBATE'
                GROUP BY ticket_id
                """
            ).fetchall()
            if debate_rows:
                avg_turns = sum(int(r["turns"]) for r in debate_rows) / len(debate_rows)
                deadlock_rate = sum(1 for r in debate_rows if int(r["failed"]) > 0) / len(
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
                FROM telemetry_spans
                WHERE phase = 'VERIFY'
                """
            ).fetchone()
            assert verif is not None
            v_total = int(verif["total"] or 0)
            v_passed = int(verif["passed"] or 0)
            verif_pass_rate = (v_passed / v_total) if v_total > 0 else 1.0

            role_rows = conn.execute(
                """
                SELECT
                    agent_role,
                    COUNT(*) AS spans,
                    COALESCE(SUM(total_tokens), 0) AS tokens,
                    COALESCE(SUM(estimated_cost_usd), 0.0) AS cost_usd,
                    SUM(CASE WHEN status = 'OK' THEN 1 ELSE 0 END) AS ok_count,
                    SUM(CASE WHEN status != 'OK' THEN 1 ELSE 0 END) AS err_count
                FROM telemetry_spans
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
            total_tickets_tracked=int(totals["tickets"] or 0),
            total_spans=int(totals["spans"] or 0),
            total_tokens=int(totals["total_tokens"] or 0),
            total_cost_usd=round(float(totals["total_cost"] or 0.0), 6),
            daily_cost_usd=round(float(totals["daily_cost"] or 0.0), 6),
            estimated_tokens_saved_by_hydration=int(totals["tokens_saved"] or 0),
            debate_average_turns=round(avg_turns, 2),
            debate_deadlock_rate=round(deadlock_rate, 4),
            verification_pass_rate=round(verif_pass_rate, 4),
            by_agent_role=by_role,
        )

    def prune_spans_older_than(
        self,
        days: int,
        *,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> int:
        """Deletes (or counts in dry_run) telemetry spans whose started_at is older than `days`."""
        ref_time = now or datetime.now(UTC)
        cutoff = (ref_time - timedelta(days=max(0, int(days)))).isoformat()
        with self._connect() as conn:
            if dry_run:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM telemetry_spans WHERE started_at < ?",
                    (cutoff,),
                ).fetchone()
                return int(row["cnt"]) if row is not None else 0
            cur = conn.execute(
                "DELETE FROM telemetry_spans WHERE started_at < ?",
                (cutoff,),
            )
            return int(cur.rowcount or 0)
