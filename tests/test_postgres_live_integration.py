import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from batuta.backlog.scheduler import DualTrackScheduler
from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry
from batuta.graph.workflow import create_checkpointer
from batuta.knowledge.schemas import CandidateInsight
from batuta.mcp_server.service import BatutaControlService
from batuta.storage import (
    PostgresBacklogStore,
    PostgresGovernanceAuditLog,
    PostgresKnowledgeStore,
    PostgresTelemetryStore,
    close_all_pg_pools,
)
from batuta.telemetry.schemas import SpanRecord
from batuta.triage.router import TriageRouterAgent
from batuta.triage.schemas import IncomingWorkItem, TriageDecision

PG_DSN = os.environ.get("BATUTA_TEST_POSTGRES_DSN", "").strip()

pytestmark = pytest.mark.skipif(
    not PG_DSN,
    reason="Set BATUTA_TEST_POSTGRES_DSN to run live PostgreSQL integration tests",
)


def _sample_decision(ticket_id: str, priority: int = 90) -> TriageDecision:
    return TriageDecision(
        model_routing=ModelBindingMetadata(
            requested_rank=1,
            resolved_rank=1,
            max_configured_rank=4,
            resolved_provider="google",
            resolved_model="gemini-2.5-flash",
        ),
        ticket_id=ticket_id,
        track="TRACK_A_FEATURE",
        priority_score=priority,
        preempt_active_track_b=True,
        is_duplicate=False,
        assigned_rank=2,
        requires_hitl_gate=False,
        routing_rationale="Live Postgres integration test",
        target_modules=["src/app.py"],
    )


@pytest.mark.asyncio
async def test_live_postgres_stores_checkpointer_and_listen_notify(tmp_path: Path) -> None:
    suffix = uuid.uuid4().hex[:8]
    t1_id = f"PG-LIVE-A-{suffix}"
    t2_id = f"PG-LIVE-B-{suffix}"

    backlog = PostgresBacklogStore(PG_DSN)
    telemetry = PostgresTelemetryStore(PG_DSN)
    audit = PostgresGovernanceAuditLog(PG_DSN)
    knowledge = PostgresKnowledgeStore(PG_DSN, knowledge_dir=tmp_path / "k")

    try:
        # 1. Backlog: enqueue 2 tickets + FOR UPDATE SKIP LOCKED claims + heartbeat + retry backoff
        for tid, prio in ((t1_id, 95), (t2_id, 90)):
            backlog.enqueue(
                IncomingWorkItem(
                    ticket_id=tid,
                    source="HUMAN_CLI",
                    title=f"Live PG ticket {tid}",
                    description="Verify real Postgres locking and backoff",
                    repo_url=str(tmp_path),
                    target_files=["src/app.py"],
                    labels=["type:feature"],
                ),
                _sample_decision(tid, priority=prio),
                [0.1, 0.2, 0.3],
            )

        claim_1 = backlog.claim_next_runnable(worker_id="pg-worker-1")
        claim_2 = backlog.claim_next_runnable(worker_id="pg-worker-2")
        assert claim_1 is not None and claim_2 is not None
        assert claim_1[0].ticket_id != claim_2[0].ticket_id
        assert backlog.heartbeat_ticket(claim_1[0].ticket_id, "pg-worker-1") is True

        requeued, attempts = backlog.schedule_retry(
            claim_1[0].ticket_id, delay_seconds=0.05, max_retries=2
        )
        assert requeued is True
        assert attempts == 1
        backlog.update_status(claim_2[0].ticket_id, "PR_READY", pr_url="https://example.org/pr/1")

        # 2. Telemetry: record span, aggregate dashboard metrics, and prune old spans
        now_iso = datetime.now(UTC).isoformat()
        old_iso = (datetime.now(UTC) - timedelta(days=45)).isoformat()
        telemetry.record_span(
            SpanRecord(
                trace_id=f"tr-{suffix}",
                span_id=f"sp-new-{suffix}",
                ticket_id=t1_id,
                thread_id=f"batuta-{t1_id}",
                agent_role="implementer_coder",
                phase="IMPLEMENT",
                total_tokens=250,
                estimated_cost_usd=0.01,
                started_at=now_iso,
                ended_at=now_iso,
            )
        )
        telemetry.record_span(
            SpanRecord(
                trace_id=f"tr-{suffix}",
                span_id=f"sp-old-{suffix}",
                ticket_id=t1_id,
                thread_id=f"batuta-{t1_id}",
                agent_role="implementer_coder",
                phase="IMPLEMENT",
                total_tokens=100,
                estimated_cost_usd=0.005,
                started_at=old_iso,
                ended_at=old_iso,
            )
        )
        assert telemetry.get_ticket_usage(t1_id).total_tokens == 350
        assert telemetry.prune_spans_older_than(30) >= 1
        assert telemetry.get_dashboard_metrics().total_spans >= 1

        # 3. Audit log: record + verify SHA-256 attestation + token revocation
        rec = audit.record_decision(
            thread_id=f"batuta-{t1_id}",
            ticket_id=t1_id,
            hitl_stage="POST_PATCH_POLICY",
            decision="APPROVE",
            reviewer_identity="ci@batuta",
            diff_sha256="abc123",
        )
        assert audit.verify_record(rec) is True
        jti = f"jti-{suffix}"
        audit.revoke_token(jti, revoked_by="ci-admin", reason="test")
        assert audit.is_token_revoked(jti) is True

        # 4. Knowledge store: transactional upsert & fresh reload
        entry_id = f"INV-PG-{suffix}"
        knowledge.add_insight(
            entry_id,
            CandidateInsight(
                category="INVARIANT",
                target_files=["src/app.py"],
                summary="Live Postgres knowledge persistence verified",
                evidence="CI test",
                confidence_score=0.95,
            ),
            commit_sha="HEAD",
        )
        knowledge.save()
        reloaded = PostgresKnowledgeStore(PG_DSN, knowledge_dir=tmp_path / "k")
        assert entry_id in reloaded.entries

        # 5. AsyncPostgresSaver setup + real PostgreSQL LISTEN/NOTIFY relay
        async with create_checkpointer(postgres_dsn=PG_DSN, sqlite_path=None) as saver:
            assert saver is not None
            registry = ModelRegistry("config/models.yaml")
            scheduler = DualTrackScheduler(backlog, TriageRouterAgent(registry, dry_run=True))
            service = BatutaControlService(
                graph=None,
                backlog_store=backlog,
                scheduler=scheduler,
                knowledge_store=reloaded,
                telemetry_store=telemetry,
                audit_log=audit,
            )
            sub_q = service.subscribe_events()
            channel = f"batuta_ci_{suffix}"
            listener = asyncio.create_task(service.listen_cluster_events(PG_DSN, channel=channel))
            try:
                await asyncio.sleep(0.25)
                backlog.notify_event("ci_ping", {"ticket_id": t1_id}, channel=channel)
                evt = await asyncio.wait_for(sub_q.get(), timeout=5.0)
                assert evt["event"] == "ci_ping"
                assert evt["data"]["ticket_id"] == t1_id
            finally:
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)
                service.unsubscribe_events(sub_q)
    finally:
        close_all_pg_pools()
