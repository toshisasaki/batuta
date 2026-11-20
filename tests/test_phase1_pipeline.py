from batuta.gateway.model_registry import ModelEndpointConfig, ModelRegistry
from batuta.graph.workflow import apply_retry_transition, route_after_verification
from batuta.knowledge.retrospective import RetrospectiveCurator
from batuta.knowledge.schemas import CandidateInsight
from batuta.knowledge.store import KnowledgeStore
from batuta.sandbox.manager import SandboxManager
from batuta.verification.gate_runner import GateCheckResult, VerificationGateRunner


def test_sandbox_isolation_and_pluggable_drivers():
    mgr = SandboxManager("config/sandbox.yaml", dry_run=True)

    docker_session = mgr.provision("TICKET-1", "/tmp/ws", "batuta/TICKET-1", driver="docker")
    docker_cmd = mgr.build_command(docker_session, ["pytest"])
    assert "--network=none" in docker_cmd
    assert "--read-only" in docker_cmd
    assert "--cap-drop=ALL" in docker_cmd
    assert "--user=10001:10001" in docker_cmd

    vm_session = mgr.provision("TICKET-1", "/tmp/ws", "batuta/TICKET-1", driver="arapuca_vm")
    vm_cmd = mgr.build_command(vm_session, ["pytest"])
    assert "arapuca" in vm_cmd[0]
    assert "--proxy" in vm_cmd

    proc_session = mgr.provision("TICKET-1", "/tmp/ws", "batuta/TICKET-1", driver="arapuca_process")
    proc_cmd = mgr.build_command(proc_session, ["ruff", "check"])
    assert "--fail-closed" in proc_cmd


def test_horizontal_failover_on_primary_timeout():
    registry = ModelRegistry("config/models.yaml")

    def flaky_caller(endpoint: ModelEndpointConfig) -> str:
        if endpoint.model == "qwen2.5-coder-7b":
            raise TimeoutError("Simulated primary endpoint timeout")
        return f"OK:{endpoint.model}"

    result, metadata = registry.invoke_with_failover(requested_rank=1, caller=flaky_caller)
    assert result == "OK:gemini-2.5-flash-lite"
    assert metadata.fallback_index == 1
    assert metadata.resolved_rank == 1


def test_vertical_step_up_and_secret_escalation():
    registry = ModelRegistry("config/models.yaml")
    _, meta_r1 = registry.invoke_with_failover(requested_rank=1, caller=lambda ep: "ok")
    runner = VerificationGateRunner(max_configured_rank=registry.max_rank, max_attempts=3)

    report = runner.evaluate_gates(
        ticket_id="TICKET-42",
        attempt_number=2,
        current_rank=1,
        model_routing=meta_r1,
        executor=lambda gate: GateCheckResult(
            gate_name=gate,
            passed=(gate != "UNIT_TESTS"),
            exit_code=0 if gate != "UNIT_TESTS" else 1,
            concise_error_summary="" if gate != "UNIT_TESTS" else "AssertionError in test_auth.py",
        ),
    )
    assert report.recommended_next_step == "STEP_UP_NEXT_RANK"

    state = {
        "task": {"max_attempts": 3},
        "thread_id": "batuta-TICKET-42",
        "sandbox_id": "sb-1",
        "branch_name": "batuta/TICKET-42",
        "current_rank": 1,
        "attempt_number": 2,
        "hydrated_context": None,
        "patch_result": None,
        "verification_report": report.model_dump(),
        "failure_diagnostics": [],
        "session_annotations": [],
        "retrospective_report": None,
        "status": "VERIFYING",
        "pr_url": None,
    }
    assert route_after_verification(state) == "step_up_next_rank"
    updated = apply_retry_transition(state, step_up=True)
    assert updated["current_rank"] == 2
    assert updated["attempt_number"] == 3
    assert len(updated["session_annotations"]) == 1

    secret_report = runner.evaluate_gates(
        ticket_id="TICKET-99",
        attempt_number=1,
        current_rank=1,
        model_routing=meta_r1,
        executor=lambda gate: GateCheckResult(
            gate_name=gate,
            passed=(gate != "GITLEAKS_SECRETS"),
            exit_code=0 if gate != "GITLEAKS_SECRETS" else 1,
            concise_error_summary="" if gate != "GITLEAKS_SECRETS" else "AWS key detected",
        ),
    )
    assert secret_report.recommended_next_step == "ESCALATE_HITL"


def test_knowledge_hydration_and_phased_deprecation():
    store = KnowledgeStore(".batuta/knowledge")
    hydrated = store.hydrate_for_files(
        ["src/batuta/gateway/model_registry.py"],
        current_blob_shas={"src/batuta/gateway/model_registry.py": "sha-initial-gateway"},
    )
    assert len(hydrated["active"]) == 1
    assert hydrated["active"][0].entry_id == "INV-001"

    # Blob SHA mismatch transitions entry to SUSPECT (not deleted immediately)
    hydrated_changed = store.hydrate_for_files(
        ["src/batuta/gateway/model_registry.py"],
        current_blob_shas={"src/batuta/gateway/model_registry.py": "sha-new-modified"},
    )
    assert len(hydrated_changed["suspect"]) == 1
    assert store.entries["INV-001"].state == "SUSPECT"

    # Retrospective invalidation moves SUSPECT -> QUARANTINED, then prune_confirmed -> PRUNED
    curator = RetrospectiveCurator(store)
    curator.run_retrospective(
        ticket_id="TICKET-50",
        candidate_insights=[
            CandidateInsight(
                category="FAILURE_LESSON",
                target_files=["src/batuta/sandbox/manager.py"],
                summary="Always pass --read-only to Docker run",
                evidence="Gate check failed without read-only rootfs",
            )
        ],
        invalidated_entry_ids=["INV-001"],
        validated_entry_ids=[],
    )
    assert "INV-001" in store.quarantined
    assert "INV-001" not in store.entries
    assert "LES-TICKET-50-1" in store.entries

    prune_action = store.transition_entry("INV-001", prune_confirmed=True)
    assert prune_action.action_type == "PRUNE"
    assert "INV-001" not in store.quarantined
