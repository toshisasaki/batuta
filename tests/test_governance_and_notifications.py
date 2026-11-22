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
