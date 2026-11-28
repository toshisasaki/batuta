import subprocess

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry
from batuta.graph.state import BatutaWorkflowState
from batuta.graph.workflow import (
    WorkflowDependencies,
    WorkflowOptions,
    build_workflow_graph,
    create_checkpointer,
)
from batuta.knowledge.store import KnowledgeStore
from batuta.sandbox.manager import CommandResult, SandboxManager
from batuta.vcs.pr_publisher import DraftPRPublisher
from batuta.verification.gate_runner import GateCheckResult, VerificationGateRunner
from batuta.workers.coding_harness import HeadlessCodingHarness


def _init_temp_git_repo(repo_dir):
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True)
    (repo_dir / "src").mkdir()
    (repo_dir / "tests").mkdir()
    (repo_dir / "src" / "allowed.py").write_text("x = 1\n", encoding="utf-8")
    (repo_dir / "src" / "forbidden.py").write_text("y = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo_dir),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "init",
        ],
        check=True,
        capture_output=True,
    )


def _base_initial_state(
    ticket_id: str, repo_url: str, target_files: list[str]
) -> BatutaWorkflowState:
    return {
        "task": {
            "ticket_id": ticket_id,
            "repo_url": repo_url,
            "base_branch": "main",
            "title": "Fix bug",
            "description": "Fix the bug cleanly",
            "target_files": target_files,
            "test_commands": ["pytest -q"],
            "lint_commands": ["ruff check ."],
            "initial_rank": 1,
            "max_attempts": 3,
        },
        "thread_id": f"batuta-{ticket_id}",
        "sandbox_id": None,
        "branch_name": f"batuta/{ticket_id}",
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


def test_e2e_rank_step_up_and_draft_pr(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    sandbox_mgr = SandboxManager("config/sandbox.yaml", dry_run=True)
    knowledge_store = KnowledgeStore(tmp_path / "knowledge")
    gate_runner = VerificationGateRunner(max_configured_rank=registry.max_rank, max_attempts=3)

    # Mock run_in_sandbox: fail attempts 1 & 2, pass attempt 3 (at rank 2)
    def fake_run_in_sandbox(
        ticket_id, attempt_number, current_rank, task, sandbox_manager, session_id, model_registry
    ):
        meta = gate_runner
        candidates = model_registry.get_candidates(1)
        from batuta.gateway.model_registry import ModelBindingMetadata

        routing = ModelBindingMetadata(
            requested_rank=1,
            resolved_rank=1,
            max_configured_rank=model_registry.max_rank,
            resolved_provider=candidates[0].provider,
            resolved_model=candidates[0].model,
        )
        passed_unit = attempt_number >= 3
        return meta.evaluate_gates(
            ticket_id=ticket_id,
            attempt_number=attempt_number,
            current_rank=current_rank,
            model_routing=routing,
            executor=lambda gate: GateCheckResult(
                gate_name=gate,
                passed=(gate != "UNIT_TESTS") or passed_unit,
                exit_code=0 if ((gate != "UNIT_TESTS") or passed_unit) else 1,
                concise_error_summary=""
                if ((gate != "UNIT_TESTS") or passed_unit)
                else "test_x failed",
            ),
        )

    gate_runner.run_in_sandbox = fake_run_in_sandbox  # type: ignore[method-assign]

    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=knowledge_store,
        sandbox_manager=sandbox_mgr,
        coding_harness=HeadlessCodingHarness(),
        gate_runner=gate_runner,
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=True,
        dry_run_vcs=True,
    )
    graph = build_workflow_graph(
        deps,
        checkpointer=MemorySaver(),
        options=WorkflowOptions(
            enable_deliberation=False,
            enable_peer_review=False,
            enable_triage_governance=False,
            enable_preemption=False,
            enable_curator_agent=False,
            enable_telemetry_and_breakers=False,
            enable_post_patch_policy=False,
        ),
    )
    config = {"configurable": {"thread_id": "batuta-T-STEP"}}
    final_state = graph.invoke(
        _base_initial_state("T-STEP", str(tmp_path), ["src/a.py"]),
        config=config,
    )

    assert final_state["attempt_number"] == 3
    assert final_state["current_rank"] == 2
    assert final_state["escalated_from_rank"] == 1
    assert final_state["pr_url"] == "https://github.com/dry-run/repo/pull/T-STEP"
    assert final_state["status"] == "RETROSPECTIVE_COMPLETE"
    assert final_state["retrospective_report"] is not None
    assert sandbox_mgr._active_sessions == {}


def test_gitleaks_secret_triggers_immediate_hitl_interrupt_without_pr(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    sandbox_mgr = SandboxManager("config/sandbox.yaml", dry_run=True)
    knowledge_store = KnowledgeStore(tmp_path / "knowledge")
    gate_runner = VerificationGateRunner(max_configured_rank=registry.max_rank, max_attempts=3)
    pr_publisher = DraftPRPublisher()
    publish_called = False

    def fail_if_called(*args, **kwargs):
        nonlocal publish_called
        publish_called = True
        return "unexpected"

    pr_publisher.publish = fail_if_called  # type: ignore[method-assign]

    def fake_secret_fail(
        ticket_id, attempt_number, current_rank, task, sandbox_manager, session_id, model_registry
    ):
        from batuta.gateway.model_registry import ModelBindingMetadata

        c = model_registry.get_candidates(1)[0]
        routing = ModelBindingMetadata(
            requested_rank=1,
            resolved_rank=1,
            max_configured_rank=model_registry.max_rank,
            resolved_provider=c.provider,
            resolved_model=c.model,
        )
        return gate_runner.evaluate_gates(
            ticket_id=ticket_id,
            attempt_number=attempt_number,
            current_rank=current_rank,
            model_routing=routing,
            executor=lambda gate: GateCheckResult(
                gate_name=gate,
                passed=(gate != "GITLEAKS_SECRETS"),
                exit_code=0 if gate != "GITLEAKS_SECRETS" else 1,
                concise_error_summary="" if gate != "GITLEAKS_SECRETS" else "Secret leaked",
            ),
        )

    gate_runner.run_in_sandbox = fake_secret_fail  # type: ignore[method-assign]

    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=knowledge_store,
        sandbox_manager=sandbox_mgr,
        coding_harness=HeadlessCodingHarness(),
        gate_runner=gate_runner,
        pr_publisher=pr_publisher,
        persist_knowledge=False,
        dry_run_vcs=True,
    )
    graph = build_workflow_graph(
        deps,
        checkpointer=MemorySaver(),
        options=WorkflowOptions(
            enable_deliberation=False,
            enable_peer_review=False,
            enable_triage_governance=False,
            enable_preemption=False,
            enable_curator_agent=False,
            enable_telemetry_and_breakers=False,
            enable_post_patch_policy=False,
        ),
    )
    config = {"configurable": {"thread_id": "batuta-T-SEC"}}
    interrupted_state = graph.invoke(
        _base_initial_state("T-SEC", str(tmp_path), ["src/a.py"]),
        config=config,
    )

    assert interrupted_state["attempt_number"] == 1
    assert interrupted_state["pr_url"] is None
    assert publish_called is False
    assert "__interrupt__" in interrupted_state

    resumed_state = graph.invoke(
        Command(
            resume={
                "thread_id": "batuta-T-SEC",
                "decision": "ABORT",
                "reviewer_identity": "sec@ops",
            }
        ),
        config=config,
    )
    assert resumed_state["status"] == "FAILED"
    assert resumed_state["pr_url"] is None
    assert resumed_state["retrospective_report"] is not None


def test_unauthorized_diff_scope_reverted_before_verification(tmp_path):
    _init_temp_git_repo(tmp_path)
    registry = ModelRegistry("config/models.yaml")
    sandbox_mgr = SandboxManager("config/sandbox.yaml", dry_run=True)
    session = sandbox_mgr.provision("T-SCOPE", str(tmp_path), "batuta/T-SCOPE", driver="docker")

    # Simulate coding worker modifying allowed, forbidden, and test files
    def fake_exec(session_id, cmd, env=None, timeout_seconds=None):
        (tmp_path / "src" / "allowed.py").write_text("x = 42\n", encoding="utf-8")
        (tmp_path / "src" / "forbidden.py").write_text("y = 999\n", encoding="utf-8")
        (tmp_path / "tests" / "test_allowed.py").write_text(
            "def test_ok(): assert True\n", encoding="utf-8"
        )
        return CommandResult(command=cmd, exit_code=0, stdout="OK", stderr="")

    sandbox_mgr.exec_in_sandbox = fake_exec  # type: ignore[method-assign]

    harness = HeadlessCodingHarness()
    result = harness.execute_patch(
        ticket_id="T-SCOPE",
        title="Scope check",
        description="Only edit allowed.py",
        target_files=["src/allowed.py"],
        current_rank=1,
        attempt_number=1,
        sandbox_manager=sandbox_mgr,
        session_id=session.sandbox_id,
        model_registry=registry,
    )

    assert "src/allowed.py" in result.modified_files
    assert "src/forbidden.py" not in result.modified_files
    assert "tests/test_allowed.py" in result.added_test_files
    assert (tmp_path / "src" / "forbidden.py").read_text(encoding="utf-8") == "y = 2\n"
    assert any("Reverted unauthorized edit" in item for item in result.spec_adherence_checklist)


def test_checkpoint_crash_recovery_resumes_from_interrupted_node(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    sandbox_mgr = SandboxManager("config/sandbox.yaml", dry_run=True)
    knowledge_store = KnowledgeStore(tmp_path / "knowledge")
    gate_runner = VerificationGateRunner(max_configured_rank=registry.max_rank, max_attempts=3)
    harness = HeadlessCodingHarness()

    implement_calls = 0
    orig_execute_patch = harness.execute_patch

    def tracked_execute_patch(*args, **kwargs):
        nonlocal implement_calls
        implement_calls += 1
        return orig_execute_patch(*args, **kwargs)

    harness.execute_patch = tracked_execute_patch  # type: ignore[method-assign]

    verify_calls = 0

    def crash_once_then_pass(
        ticket_id, attempt_number, current_rank, task, sandbox_manager, session_id, model_registry
    ):
        nonlocal verify_calls
        verify_calls += 1
        if verify_calls == 1:
            raise RuntimeError("Simulated worker crash during verification")
        from batuta.gateway.model_registry import ModelBindingMetadata

        c = model_registry.get_candidates(1)[0]
        routing = ModelBindingMetadata(
            requested_rank=1,
            resolved_rank=1,
            max_configured_rank=model_registry.max_rank,
            resolved_provider=c.provider,
            resolved_model=c.model,
        )
        return gate_runner.evaluate_gates(
            ticket_id=ticket_id,
            attempt_number=attempt_number,
            current_rank=current_rank,
            model_routing=routing,
            executor=lambda gate: GateCheckResult(
                gate_name=gate, passed=True, exit_code=0, concise_error_summary=""
            ),
        )

    gate_runner.run_in_sandbox = crash_once_then_pass  # type: ignore[method-assign]

    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=knowledge_store,
        sandbox_manager=sandbox_mgr,
        coding_harness=harness,
        gate_runner=gate_runner,
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
    )
    saver = MemorySaver()
    graph = build_workflow_graph(
        deps,
        checkpointer=saver,
        options=WorkflowOptions(
            enable_deliberation=False,
            enable_peer_review=False,
            enable_triage_governance=False,
            enable_preemption=False,
            enable_curator_agent=False,
            enable_telemetry_and_breakers=False,
            enable_post_patch_policy=False,
        ),
    )
    config = {"configurable": {"thread_id": "batuta-T-CRASH"}}

    with pytest.raises(RuntimeError, match="Simulated worker crash"):
        graph.invoke(_base_initial_state("T-CRASH", str(tmp_path), ["src/a.py"]), config=config)

    assert implement_calls == 1

    # Resume from last checkpointed node (run_verification) with None input
    resumed = graph.invoke(None, config=config)
    assert implement_calls == 1
    assert verify_calls == 2
    assert resumed["pr_url"] == "https://github.com/dry-run/repo/pull/T-CRASH"
    assert resumed["status"] == "RETROSPECTIVE_COMPLETE"


def test_pr_publisher_blocks_missing_or_failed_gitleaks():
    publisher = DraftPRPublisher()
    routing = ModelBindingMetadata(
        requested_rank=1,
        resolved_rank=1,
        max_configured_rank=4,
        resolved_provider="openai_compatible",
        resolved_model="qwen2.5-coder-7b",
    )
    with pytest.raises(PermissionError, match="GITLEAKS_SECRETS"):
        publisher.publish(
            workspace_path=".",
            branch_name="batuta/T-NO-GL",
            base_branch="main",
            ticket_id="T-NO-GL",
            title="Missing gitleaks gate",
            routing=routing,
            attempt_number=1,
            verification_report={"overall_passed": True, "gate_results": []},
            dry_run=True,
        )


def test_hitl_revise_decision_loops_back_to_sandbox_and_succeeds(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    sandbox_mgr = SandboxManager("config/sandbox.yaml", dry_run=True)
    knowledge_store = KnowledgeStore(tmp_path / "knowledge")
    gate_runner = VerificationGateRunner(max_configured_rank=registry.max_rank, max_attempts=1)

    verify_runs = 0

    def fail_first_then_pass_on_revise(
        ticket_id, attempt_number, current_rank, task, sandbox_manager, session_id, model_registry
    ):
        nonlocal verify_runs
        verify_runs += 1
        c = model_registry.get_candidates(1)[0]
        routing = ModelBindingMetadata(
            requested_rank=1,
            resolved_rank=1,
            max_configured_rank=model_registry.max_rank,
            resolved_provider=c.provider,
            resolved_model=c.model,
        )
        passed = verify_runs >= 2
        return gate_runner.evaluate_gates(
            ticket_id=ticket_id,
            attempt_number=attempt_number,
            current_rank=current_rank,
            model_routing=routing,
            executor=lambda gate: GateCheckResult(
                gate_name=gate,
                passed=(gate != "UNIT_TESTS") or passed,
                exit_code=0 if ((gate != "UNIT_TESTS") or passed) else 1,
                concise_error_summary="" if ((gate != "UNIT_TESTS") or passed) else "assert failed",
            ),
        )

    gate_runner.run_in_sandbox = fail_first_then_pass_on_revise  # type: ignore[method-assign]

    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=knowledge_store,
        sandbox_manager=sandbox_mgr,
        coding_harness=HeadlessCodingHarness(),
        gate_runner=gate_runner,
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
    )
    graph = build_workflow_graph(
        deps,
        checkpointer=MemorySaver(),
        options=WorkflowOptions(
            enable_deliberation=False,
            enable_peer_review=False,
            enable_triage_governance=False,
            enable_preemption=False,
            enable_curator_agent=False,
            enable_telemetry_and_breakers=False,
            enable_post_patch_policy=False,
        ),
    )
    config = {"configurable": {"thread_id": "batuta-T-REV"}}
    init_state = _base_initial_state("T-REV", str(tmp_path), ["src/a.py"])
    init_state["task"]["max_attempts"] = 1

    interrupted = graph.invoke(init_state, config=config)
    assert "__interrupt__" in interrupted
    assert interrupted["pr_url"] is None

    resumed = graph.invoke(
        Command(
            resume={
                "thread_id": "batuta-T-REV",
                "decision": "REVISE",
                "reviewer_identity": "lead@ops",
                "revision_instructions": "Fix edge case in parser",
            }
        ),
        config=config,
    )
    assert resumed["pr_url"] == "https://github.com/dry-run/repo/pull/T-REV"
    assert resumed["status"] == "RETROSPECTIVE_COMPLETE"
    assert verify_runs == 2


@pytest.mark.asyncio
async def test_create_checkpointer_memory_and_postgres_adapter(monkeypatch):
    monkeypatch.delenv("BATUTA_POSTGRES_DSN", raising=False)
    async with create_checkpointer() as mem_saver:
        assert isinstance(mem_saver, MemorySaver)

    setup_called = False
    pool_conninfo: str | None = None

    class FakeAsyncConnectionPool:
        def __init__(self, conninfo: str, **kwargs):
            nonlocal pool_conninfo
            pool_conninfo = conninfo
            self.kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

    class FakeAsyncPostgresSaver:
        def __init__(self, conn):
            self.conn = conn

        async def setup(self):
            nonlocal setup_called
            setup_called = True

    import langgraph.checkpoint.postgres.aio as pg_aio
    import psycopg_pool

    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", FakeAsyncConnectionPool)
    monkeypatch.setattr(pg_aio, "AsyncPostgresSaver", FakeAsyncPostgresSaver)
    async with create_checkpointer("postgresql://user:pass@localhost:5432/batuta") as pg_saver:
        assert isinstance(pg_saver, FakeAsyncPostgresSaver)
        assert isinstance(pg_saver.conn, FakeAsyncConnectionPool)
        assert pool_conninfo == "postgresql://user:pass@localhost:5432/batuta"
        assert setup_called is True
