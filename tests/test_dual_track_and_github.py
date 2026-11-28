import hashlib
import hmac

from batuta.backlog.github_sync import GitHubIssueSync, verify_github_signature
from batuta.backlog.scheduler import DualTrackScheduler
from batuta.backlog.store import BacklogStore
from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry
from batuta.triage.router import TriageRouterAgent
from batuta.triage.schemas import IncomingWorkItem, TriageDecision


def _routing() -> ModelBindingMetadata:
    return ModelBindingMetadata(
        requested_rank=1,
        resolved_rank=1,
        max_configured_rank=4,
        resolved_provider="openai_compatible",
        resolved_model="qwen2.5-coder-7b",
    )


def test_dual_track_queue_orders_track_a_ahead_of_all_track_b_severities(tmp_path):
    store = BacklogStore(tmp_path / "backlog.db")

    entries = [
        ("T-DEBT", "TRACK_B_BUG", 20),
        ("T-BUG", "TRACK_B_BUG", 60),
        ("T-SEC", "TRACK_B_BUG", 78),
        ("T-FEAT", "TRACK_A_FEATURE", 85),
    ]
    for tid, track, prio in entries:
        item = IncomingWorkItem(
            ticket_id=tid,
            source="HUMAN_CLI" if track == "TRACK_A_FEATURE" else "AUTONOMOUS_SCANNER",
            title=f"Title {tid}",
            description=f"Desc {tid}",
            target_files=[f"src/{tid.lower()}.py"],
        )
        decision = TriageDecision(
            model_routing=_routing(),
            ticket_id=tid,
            track=track,  # type: ignore[arg-type]
            priority_score=prio,
            preempt_active_track_b=(track == "TRACK_A_FEATURE"),
            is_duplicate=False,
            assigned_rank=1,
            requires_hitl_gate=False,
            routing_rationale="test",
            target_modules=item.target_files,
        )
        store.enqueue(item, decision, embedding=[0.1, 0.2])

    order: list[tuple[str, str, int]] = []
    while True:
        claimed = store.claim_next_runnable()
        if claimed is None:
            break
        ticket, _ = claimed
        order.append((ticket.ticket_id, ticket.track, ticket.priority_score))

    assert order == [
        ("T-FEAT", "TRACK_A_FEATURE", 85),
        ("T-SEC", "TRACK_B_BUG", 78),
        ("T-BUG", "TRACK_B_BUG", 60),
        ("T-DEBT", "TRACK_B_BUG", 20),
    ]


def test_github_webhook_hmac_verification_and_label_routing(tmp_path):
    secret = "super-webhook-secret"
    body = b'{"action":"opened","issue":{"number":42}}'
    good_sig = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()

    assert verify_github_signature(body, good_sig, secret) is True
    assert verify_github_signature(body, "sha256=deadbeef", secret) is False
    assert verify_github_signature(body, None, secret) is False

    registry = ModelRegistry("config/models.yaml")
    store = BacklogStore(tmp_path / "backlog.db")
    router = TriageRouterAgent(registry, dry_run=True)
    scheduler = DualTrackScheduler(backlog_store=store, triage_router=router)
    sync = GitHubIssueSync(scheduler=scheduler, repo_path=tmp_path)

    feat_res = sync.handle_webhook_event(
        "issues",
        {
            "action": "opened",
            "issue": {
                "number": 101,
                "title": "Add OAuth PKCE support",
                "body": "Please update `src/oauth_client.py`.",
                "labels": [{"name": "type:feature"}],
            },
        },
    )
    assert feat_res["handled"] is True
    assert feat_res["track"] == "TRACK_A_FEATURE"
    assert feat_res["preempt_triggered"] is True
    assert scheduler.preemption.should_preempt_track_b() is True

    bug_res = sync.handle_webhook_event(
        "issues",
        {
            "action": "labeled",
            "issue": {
                "number": 102,
                "title": "Fix timeout in HTTP helper",
                "body": "Target files: src/http_client.py",
                "labels": [{"name": "type:bug"}, {"name": "agent:queued"}],
            },
        },
    )
    assert bug_res["handled"] is True
    assert bug_res["track"] == "TRACK_B_BUG"
    assert store.get_ticket("GH-102") is not None

    # Re-labeling an already-queued issue updates it instead of self-duplicating
    relabel_res = sync.handle_webhook_event(
        "issues",
        {
            "action": "labeled",
            "issue": {
                "number": 102,
                "title": "Fix timeout in HTTP helper",
                "body": "Target files: src/http_client.py",
                "labels": [
                    {"name": "type:bug"},
                    {"name": "agent:queued"},
                    {"name": "priority:high"},
                ],
            },
        },
    )
    assert relabel_res["handled"] is True
    assert relabel_res["status"] == "QUEUED"
    t102 = store.get_ticket("GH-102")
    assert t102 is not None and t102.status == "QUEUED"

    # Re-labeling an IN_PROGRESS ticket does not reset or clobber its active lease
    store.update_status("GH-102", "IN_PROGRESS")
    relabel_active = sync.handle_webhook_event(
        "issues",
        {
            "action": "labeled",
            "issue": {
                "number": 102,
                "title": "Fix timeout in HTTP helper",
                "body": "Target files: src/http_client.py",
                "labels": [{"name": "type:bug"}, {"name": "agent:queued"}],
            },
        },
    )
    assert relabel_active["already_tracked"] is True
    assert relabel_active["status"] == "IN_PROGRESS"

    # GitLab post-merge MR edit (action=update, state=merged) must NOT re-trigger merge sync
    gl_edit = sync.handle_gitlab_webhook_event(
        "Merge Request Hook",
        {
            "object_kind": "merge_request",
            "object_attributes": {
                "iid": 9,
                "action": "update",
                "state": "merged",
                "title": "[GH-102] Fix timeout",
                "source_branch": "batuta/GH-102",
            },
        },
    )
    assert gl_edit["handled"] is False
