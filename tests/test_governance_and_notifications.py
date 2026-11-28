import hashlib
import hmac
import json

import httpx

from batuta.governance.audit_log import GovernanceAuditLog
from batuta.governance.config import NotificationsConfig
from batuta.governance.notifications import InterruptNotifier
from batuta.governance.policies import GovernancePolicyEngine


def test_post_patch_policy_engine_catches_schema_migration_and_dependency_edits(tmp_path):
    del tmp_path
    engine = GovernancePolicyEngine()
    diff = (
        "diff --git a/src/db.py b/src/db.py\n"
        "--- a/src/db.py\n"
        "+++ b/src/db.py\n"
        "+ALTER TABLE users DROP COLUMN legacy_hash;\n"
    )
    triggers = engine.evaluate_post_patch_diff(
        modified_files=["src/db.py", "pyproject.toml", "src/auth/rbac.py"],
        git_diff=diff,
    )
    assert any("ALTER TABLE" in t for t in triggers)
    assert any("pyproject.toml" in t for t in triggers)
    assert any("src/auth/rbac.py" in t for t in triggers)


def test_interrupt_notifier_dispatches_signed_webhooks_and_records_alert(tmp_path, monkeypatch):
    del tmp_path
    captured: list[dict[str, object]] = []

    def fake_post(self, url, content=None, headers=None, **kwargs):
        captured.append({"url": url, "content": content, "headers": dict(headers or {})})
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.Client, "post", fake_post)
    secret = "notify-hmac-secret"
    notifier = InterruptNotifier(
        config=NotificationsConfig(
            enabled=True,
            webhook_urls=["https://hooks.example.com/batuta"],
            ntfy_topic_url="https://ntfy.example.com/batuta-alerts",
        ),
        dashboard_base_url="https://batuta.internal",
        webhook_secret=secret,
    )
    rec = notifier.notify_interrupt(
        {
            "thread_id": "batuta-T-ALERT",
            "ticket_id": "T-ALERT",
            "risk_level": "CRITICAL",
            "trigger_reason": "Schema migration detected",
        }
    )

    assert rec.dashboard_url == "https://batuta.internal/?thread=batuta-T-ALERT"
    assert rec.webhook_targets_attempted == 1
    assert rec.ntfy_dispatched is True
    assert len(notifier.list_recent_notifications()) == 1
    assert len(captured) == 2

    wh_call = captured[0]
    raw_bytes = wh_call["content"]
    assert isinstance(raw_bytes, bytes)
    expected_sig = (
        "sha256=" + hmac.new(secret.encode("utf-8"), raw_bytes, hashlib.sha256).hexdigest()
    )
    wh_headers = wh_call["headers"]
    assert isinstance(wh_headers, dict)
    assert wh_headers["X-Batuta-Signature-256"] == expected_sig
    body = json.loads(raw_bytes.decode("utf-8"))
    assert body["dashboard_url"] == "https://batuta.internal/?thread=batuta-T-ALERT"


def test_governance_audit_log_computes_deterministic_sha256_attestation(tmp_path):
    audit = GovernanceAuditLog(tmp_path / "audit.db")
    rec = audit.record_decision(
        thread_id="batuta-T-AUD",
        ticket_id="T-AUD",
        hitl_stage="BREAKING_CHANGE",
        decision="APPROVE",
        reviewer_identity="cto@org.com",
        revision_instructions=None,
        diff_sha256="abc123",
    )
    loaded = audit.list_events("T-AUD")
    assert len(loaded) == 1
    assert loaded[0].attestation_sha256 == rec.attestation_sha256
    assert GovernanceAuditLog.verify_record(loaded[0]) is True

    tampered = loaded[0].model_copy(update={"reviewer_identity": "spoof@evil.com"})
    assert GovernanceAuditLog.verify_record(tampered) is False


def test_large_diff_beyond_24kb_still_triggers_policy_and_hashes_full_diff(tmp_path) -> None:
    import hashlib
    import subprocess

    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.types import Command

    from batuta.gateway.model_registry import ModelRegistry
    from batuta.governance.audit_log import GovernanceAuditLog
    from batuta.governance.config import HitlPoliciesConfig
    from batuta.governance.policies import GovernancePolicyEngine
    from batuta.graph.workflow import WorkflowDependencies, build_workflow_graph
    from batuta.knowledge.store import KnowledgeStore
    from batuta.sandbox.manager import SandboxManager
    from batuta.vcs.pr_publisher import DraftPRPublisher
    from batuta.verification.diff_validator import DiffSpecValidator
    from batuta.verification.gate_runner import VerificationGateRunner
    from batuta.workers.coding_harness import HeadlessCodingHarness

    ws = tmp_path / "repo"
    ws.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ws), "config", "user.email", "t@e.com"], check=True)
    subprocess.run(["git", "-C", str(ws), "config", "user.name", "T"], check=True)
    (ws / "service.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(ws), "add", "service.py"], check=True)
    subprocess.run(["git", "-C", str(ws), "commit", "-m", "init"], check=True)

    # Write >30 KB padding followed by destructive SQL DDL past the 24 KB UI preview limit
    padding = "\n".join(f"VAR_{i} = 'padding_value_{i:04d}'" for i in range(1100))
    (ws / "service.py").write_text(f"{padding}\nSQL = 'DROP TABLE users;'\n", encoding="utf-8")

    full_diff = DiffSpecValidator.extract_workspace_diff(str(ws), max_chars=None)
    assert len(full_diff) > 26000
    expected_full_sha = hashlib.sha256(full_diff.encode("utf-8")).hexdigest()

    registry = ModelRegistry("config/models.yaml")
    audit = GovernanceAuditLog(tmp_path / "audit.db")
    sandbox_mgr = SandboxManager("config/sandbox.yaml", dry_run=True)

    # Point provision to our real temp repo with the >30 KB diff
    orig_provision = sandbox_mgr.provision

    def _provision_real(ticket_id, workspace_path, branch_name, **kwargs):
        del workspace_path
        kwargs["ephemeral_workspace"] = False
        return orig_provision(ticket_id, str(ws), branch_name, **kwargs)

    sandbox_mgr.provision = _provision_real  # type: ignore[method-assign]

    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=KnowledgeStore(tmp_path / "k"),
        sandbox_manager=sandbox_mgr,
        coding_harness=HeadlessCodingHarness(),
        gate_runner=VerificationGateRunner(max_configured_rank=registry.max_rank),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        governance_policy=GovernancePolicyEngine(HitlPoliciesConfig()),
        audit_log=audit,
    )
    cfg = {"configurable": {"thread_id": "batuta-BIGDIFF-1"}}
    state = {
        "task": {
            "ticket_id": "BIGDIFF-1",
            "repo_url": str(ws),
            "base_branch": "main",
            "title": "Large refactor",
            "description": "Modify service.py",
            "target_files": ["service.py"],
            "initial_rank": 1,
            "max_attempts": 1,
        },
        "thread_id": "batuta-BIGDIFF-1",
        "sandbox_id": None,
        "branch_name": "batuta/BIGDIFF-1",
        "current_rank": 1,
        "attempt_number": 1,
        "hydrated_context": None,
        "patch_result": None,
        "verification_report": None,
        "failure_diagnostics": [],
        "session_annotations": [],
        "retrospective_report": None,
        "status": "INGESTED",
        "pr_url": None,
    }
    # Fast-path bypasses peer review, so verify full diff policy directly + via post_patch_policy_gate
    graph_full = build_workflow_graph(deps, checkpointer=MemorySaver())
    out = graph_full.invoke(state, config=cfg)
    assert "__interrupt__" in out

    # Approve and confirm diff_sha256 in audit log matches the FULL >30 KB diff, not 24 KB preview
    resumed = graph_full.invoke(
        Command(
            resume={
                "thread_id": "batuta-BIGDIFF-1",
                "decision": "APPROVE",
                "reviewer_identity": "sec@corp",
            }
        ),
        config=cfg,
    )
    assert resumed.get("pr_url") is not None
    events = audit.list_events("BIGDIFF-1")
    assert len(events) == 1
    assert events[0].diff_sha256 == expected_full_sha
    assert len(resumed.get("latest_git_diff") or "") <= 24000
