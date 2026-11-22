import time
from pathlib import Path

import httpx
import pytest
from langgraph.checkpoint.memory import MemorySaver

from batuta.backlog.scheduler import DualTrackScheduler
from batuta.backlog.store import BacklogStore
from batuta.cli import main as cli_main
from batuta.gateway.model_registry import ModelRegistry
from batuta.governance.audit_log import GovernanceAuditLog
from batuta.governance.auth import ReviewerTokenManager
from batuta.governance.config import NotificationsConfig
from batuta.governance.notifications import InterruptNotifier
from batuta.graph.workflow import WorkflowDependencies, build_workflow_graph
from batuta.knowledge.schemas import KnowledgeEntry
from batuta.knowledge.store import KnowledgeStore
from batuta.mcp_server.http_server import BatutaControlHttpServer
from batuta.mcp_server.service import BatutaControlService
from batuta.sandbox.manager import SandboxManager
from batuta.telemetry.store import TelemetryStore
from batuta.triage.router import TriageRouterAgent
from batuta.vcs.pr_publisher import DraftPRPublisher
from batuta.verification.gate_runner import VerificationGateRunner
from batuta.workers.coding_harness import HeadlessCodingHarness


def test_reviewer_token_issue_verify_reject_tampered_and_expired(monkeypatch, capsys) -> None:
    mgr = ReviewerTokenManager("super-secret-signing-key")
    tok = mgr.issue_token("alice@example.com", role="reviewer", ttl_seconds=60)
    assert tok.startswith("btk.")

    claims = mgr.verify_token(tok)
    assert claims.sub == "alice@example.com"
    assert claims.role == "reviewer"

    # Tampered token rejected
    with pytest.raises(PermissionError):
        mgr.verify_token(tok[:-2] + "XX")

    # Expired token rejected
    with pytest.raises(PermissionError):
        mgr.verify_token(tok, now_ts=int(time.time()) + 120)

    # CLI `batuta token issue` works
    monkeypatch.setenv("BATUTA_CONTROL_TOKEN", "super-secret-signing-key")
    assert cli_main(["token", "issue", "--reviewer", "bob@example.com", "--ttl-hours", "1"]) == 0
    issued = capsys.readouterr().out.strip()
    assert mgr.verify_token(issued).sub == "bob@example.com"


def test_interrupt_notifier_auto_resolves_webhook_secret_env(monkeypatch) -> None:
    monkeypatch.setenv("BATUTA_WEBHOOK_SECRET", "whsec-test-123")
    notifier = InterruptNotifier(NotificationsConfig())
    assert notifier.webhook_secret == "whsec-test-123"
    sig = notifier._sign_body(b'{"event":"test"}')
    assert sig is not None and sig.startswith("sha256=")


@pytest.mark.asyncio
async def test_http_server_binds_signed_reviewer_identity_and_blocks_spoofing(
    tmp_path: Path,
) -> None:
    registry = ModelRegistry("config/models.yaml")
    backlog = BacklogStore(tmp_path / "backlog.db")
    tel = TelemetryStore(tmp_path / "tel.db")
    audit = GovernanceAuditLog(tmp_path / "audit.db")
    kstore = KnowledgeStore(tmp_path / "knowledge")
    kstore.entries["SUS-AUTH-1"] = KnowledgeEntry(
        entry_id="SUS-AUTH-1",
        category="INVARIANT",
        target_files=["src/a.py"],
        content="Must verify signed reviewer identity",
        state="SUSPECT",
    )
    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=kstore,
        sandbox_manager=SandboxManager("config/sandbox.yaml", dry_run=True),
        coding_harness=HeadlessCodingHarness(),
        gate_runner=VerificationGateRunner(max_configured_rank=registry.max_rank),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        telemetry_store=tel,
        audit_log=audit,
    )
    graph = build_workflow_graph(deps, checkpointer=MemorySaver())
    svc = BatutaControlService(
        graph=graph,
        backlog_store=backlog,
        scheduler=DualTrackScheduler(backlog, TriageRouterAgent(registry, dry_run=True)),
        knowledge_store=kstore,
        telemetry_store=tel,
        audit_log=audit,
    )

    secret = "signing-secret-xyz"
    mgr = ReviewerTokenManager(secret)
    alice_tok = mgr.issue_token("alice@example.com", role="reviewer", ttl_seconds=3600)

    async with BatutaControlHttpServer(
        svc, port=0, auth_token=secret, require_signed_reviewer_tokens=True
    ) as srv:
        assert srv.bound_port is not None
        base = f"http://127.0.0.1:{srv.bound_port}"
        async with httpx.AsyncClient(base_url=base) as client:
            # Static raw token rejected when require_signed_reviewer_tokens=True
            assert (
                await client.get("/api/v1/approvals", headers={"Authorization": f"Bearer {secret}"})
            ).status_code == 401

            # Signed token accepted, and forged reviewer_identity is overwritten with claims.sub
            resp = await client.post(
                "/api/v1/knowledge/SUS-AUTH-1/review",
                headers={"Authorization": f"Bearer {alice_tok}"},
                json={"action": "VALIDATE", "reviewer_identity": "spoofed-boss@example.com"},
            )
            assert resp.status_code == 200

    events = audit.list_events("SUS-AUTH-1")
    assert len(events) == 1
    assert events[0].reviewer_identity == "alice@example.com"
