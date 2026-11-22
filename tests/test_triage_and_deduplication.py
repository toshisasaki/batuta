import json

from batuta.backlog.scheduler import DualTrackScheduler
from batuta.backlog.store import BacklogStore
from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry
from batuta.triage.deduplicator import DeduplicationMatch
from batuta.triage.router import TriageRouterAgent
from batuta.triage.schemas import IncomingWorkItem


def test_exact_and_high_semantic_similarity_deduplication(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    store = BacklogStore(tmp_path / "backlog.db")
    router = TriageRouterAgent(registry, dry_run=True)
    scheduler = DualTrackScheduler(backlog_store=store, triage_router=router)

    item1 = IncomingWorkItem(
        ticket_id="BUG-1",
        source="AUTONOMOUS_SCANNER",
        title="Null pointer crash when session token header is empty",
        description="Login handler crashes with AttributeError when session token header is empty.",
        target_files=["src/auth/login.py"],
        labels=["type:bug", "agent:queued"],
        finding_category="BUG",
        finding_severity="HIGH",
    )
    t1, d1 = scheduler.submit_work_item(item1)
    assert t1.status == "QUEUED"
    assert d1.is_duplicate is False

    item2 = IncomingWorkItem(
        ticket_id="BUG-2",
        source="AUTONOMOUS_SCANNER",
        title="Null pointer crash when session token header is empty!",
        description="Login handler crashes with AttributeError when session token header is empty",
        target_files=["src/auth/login.py"],
        labels=["type:bug", "agent:queued"],
        finding_category="BUG",
        finding_severity="HIGH",
    )
    t2, d2 = scheduler.submit_work_item(item2)
    assert d2.is_duplicate is True
    assert d2.duplicate_of_id == "BUG-1"
    assert t2.status == "DUPLICATE"
    stored_t2 = store.get_ticket("BUG-2")
    assert stored_t2 is not None
    assert stored_t2.status == "DUPLICATE"


def test_ambiguous_similarity_band_072_to_088_triggers_rank_step_up(tmp_path, monkeypatch):
    del tmp_path
    registry = ModelRegistry("config/models.yaml")
    router = TriageRouterAgent(registry, dry_run=False)
    captured: dict[str, object] = {}

    def fake_chat_completion(**kwargs):
        captured["requested_rank"] = kwargs["requested_rank"]
        captured["escalated_from_rank"] = kwargs.get("escalated_from_rank")
        meta = ModelBindingMetadata(
            requested_rank=kwargs["requested_rank"],
            resolved_rank=kwargs["requested_rank"],
            max_configured_rank=registry.max_rank,
            resolved_provider="google",
            resolved_model="gemini-2.5-flash",
            escalated_from_rank=kwargs.get("escalated_from_rank"),
        )
        payload = {
            "ticket_id": "BUG-AMB",
            "track": "TRACK_B_BUG",
            "priority_score": 60,
            "preempt_active_track_b": False,
            "is_duplicate": True,
            "duplicate_of_id": "BUG-1",
            "assigned_rank": 2,
            "requires_hitl_gate": False,
            "routing_rationale": "Confirmed semantic duplicate of BUG-1",
            "target_modules": ["src/parser.py"],
        }
        return (
            {"choices": [{"message": {"role": "assistant", "content": json.dumps(payload)}}]},
            meta,
        )

    monkeypatch.setattr(registry, "chat_completion", fake_chat_completion)
    item = IncomingWorkItem(
        ticket_id="BUG-AMB",
        source="AUTONOMOUS_SCANNER",
        title="Parser fails on empty input",
        description="Empty payload causes exception",
        target_files=["src/parser.py"],
        finding_category="BUG",
        finding_severity="HIGH",
    )
    ambiguous_match = DeduplicationMatch(
        is_duplicate=False,
        duplicate_of_id="BUG-1",
        similarity_score=0.80,
        ambiguous_band=True,
    )
    decision = router.triage(item, dedup_match=ambiguous_match)

    assert captured["requested_rank"] == 2
    assert captured["escalated_from_rank"] == 1
    assert decision.model_routing.escalated_from_rank == 1
    assert decision.is_duplicate is True
    assert decision.duplicate_of_id == "BUG-1"


def test_track_classification_priority_bounds_and_sensitive_governance_gate():
    registry = ModelRegistry("config/models.yaml")
    router = TriageRouterAgent(registry, dry_run=True)

    feat = router.triage(
        IncomingWorkItem(
            ticket_id="F-1",
            source="HUMAN_CLI",
            title="Add metrics endpoint",
            description="Expose Prometheus metrics",
            target_files=["src/metrics.py"],
            labels=["type:feature"],
        )
    )
    assert feat.track == "TRACK_A_FEATURE"
    assert 80 <= feat.priority_score <= 100
    assert feat.preempt_active_track_b is True
    assert feat.requires_hitl_gate is False

    sec_crit = router.triage(
        IncomingWorkItem(
            ticket_id="B-SEC",
            source="AUTONOMOUS_SCANNER",
            title="Eval injection",
            description="Critical eval injection",
            target_files=["src/eval_mod.py"],
            finding_category="SECURITY",
            finding_severity="CRITICAL",
        )
    )
    bug_high = router.triage(
        IncomingWorkItem(
            ticket_id="B-BUG",
            source="AUTONOMOUS_SCANNER",
            title="Crash on empty list",
            description="IndexError",
            target_files=["src/list_mod.py"],
            finding_category="BUG",
            finding_severity="HIGH",
        )
    )
    perf_med = router.triage(
        IncomingWorkItem(
            ticket_id="B-PERF",
            source="AUTONOMOUS_SCANNER",
            title="Missing HTTP timeout",
            description="requests.get without timeout",
            target_files=["src/http_mod.py"],
            finding_category="PERFORMANCE",
            finding_severity="MEDIUM",
        )
    )
    debt_low = router.triage(
        IncomingWorkItem(
            ticket_id="B-DEBT",
            source="AUTONOMOUS_SCANNER",
            title="God function",
            description="Over 100 lines",
            target_files=["src/big_mod.py"],
            finding_category="TECH_DEBT",
            finding_severity="LOW",
        )
    )

    assert all(d.track == "TRACK_B_BUG" for d in (sec_crit, bug_high, perf_med, debt_low))
    assert all(d.preempt_active_track_b is False for d in (sec_crit, bug_high, perf_med, debt_low))
    assert 70 <= sec_crit.priority_score <= 79
    assert 50 <= bug_high.priority_score <= 69
    assert 30 <= perf_med.priority_score <= 49
    assert 10 <= debt_low.priority_score <= 29
    assert (
        sec_crit.priority_score
        > bug_high.priority_score
        > perf_med.priority_score
        > debt_low.priority_score
    )

    mig = router.triage(
        IncomingWorkItem(
            ticket_id="GOV-1",
            source="HUMAN_CLI",
            title="Add users table",
            description="SQL migration",
            target_files=["migrations/002_users.sql"],
        )
    )
    auth = router.triage(
        IncomingWorkItem(
            ticket_id="GOV-2",
            source="AUTONOMOUS_SCANNER",
            title="JWT expiry check",
            description="Validate exp claim",
            target_files=["src/auth/jwt.py"],
            finding_category="SECURITY",
            finding_severity="HIGH",
        )
    )
    assert mig.requires_hitl_gate is True
    assert auth.requires_hitl_gate is True
