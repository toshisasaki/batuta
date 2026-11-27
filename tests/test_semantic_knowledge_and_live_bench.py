from pathlib import Path

import yaml
from langgraph.checkpoint.memory import MemorySaver

from batuta.benchmark.runner import BenchmarkSuiteRunner
from batuta.deliberation.repo_context import RepoContextExtractor
from batuta.gateway.model_registry import ModelRegistry
from batuta.graph.state import BatutaWorkflowState
from batuta.graph.workflow import WorkflowDependencies, build_workflow_graph
from batuta.knowledge.schemas import KnowledgeEntry
from batuta.knowledge.store import KnowledgeStore
from batuta.sandbox.manager import SandboxManager
from batuta.vcs.pr_publisher import DraftPRPublisher
from batuta.verification.gate_runner import VerificationGateRunner
from batuta.workers.coding_harness import HeadlessCodingHarness


def test_semantic_lesson_retrieval_hydrates_for_brand_new_file(tmp_path: Path) -> None:
    kstore = KnowledgeStore(tmp_path / "knowledge")
    kstore.entries["FAIL-ASYNC-1"] = KnowledgeEntry(
        entry_id="FAIL-ASYNC-1",
        category="FAILURE_LESSON",
        target_files=["src/legacy/proxy_old.py"],
        content="Always close asyncio StreamWriter cleanly on SSE disconnect to avoid socket leaks.",
        state="ACTIVE",
    )
    kstore.entries["UNRELATED-1"] = KnowledgeEntry(
        entry_id="UNRELATED-1",
        category="INVARIANT",
        target_files=["src/billing/invoice.py"],
        content="Invoice rounding must use Decimal HALF_UP currency precision.",
        state="ACTIVE",
    )

    # Brand-new file with ZERO exact path overlap
    hits = kstore.retrieve_semantic_entries(
        "Fix SSE disconnect socket leak in StreamWriter",
        exclude_ids=set(),
        top_k=3,
        min_similarity=0.1,
    )
    assert any(e.entry_id == "FAIL-ASYNC-1" for e in hits)

    # Verify workflow hydrate_context populates semantic_lessons & renders in prompts
    registry = ModelRegistry("config/models.yaml")
    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=kstore,
        sandbox_manager=SandboxManager("config/sandbox.yaml", dry_run=True),
        coding_harness=HeadlessCodingHarness(),
        gate_runner=VerificationGateRunner(max_configured_rank=registry.max_rank),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
    )
    graph = build_workflow_graph(deps, checkpointer=MemorySaver())
    state: BatutaWorkflowState = {
        "task": {
            "ticket_id": "SEM-1",
            "repo_url": str(tmp_path),
            "base_branch": "main",
            "title": "Fix SSE disconnect StreamWriter socket leak",
            "description": "Ensure asyncio StreamWriter closes cleanly on SSE disconnect.",
            "target_files": ["src/new_module/sse_stream.py"],
            "initial_rank": 1,
            "max_attempts": 3,
        },
        "thread_id": "batuta-SEM-1",
        "sandbox_id": None,
        "branch_name": "batuta/SEM-1",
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
    out = graph.invoke(state, config={"configurable": {"thread_id": "batuta-SEM-1"}})
    hydrated = out["hydrated_context"]
    assert hydrated is not None
    sem_ids = [e["entry_id"] for e in hydrated.get("semantic_lessons") or []]
    assert "FAIL-ASYNC-1" in sem_ids

    ctx_md = RepoContextExtractor().build_deliberation_context(
        tmp_path, ["src/new_module/sse_stream.py"], hydrated
    )
    assert "Related Cross-Module Lessons" in ctx_md
    assert "FAIL-ASYNC-1" in ctx_md

    prompt = HeadlessCodingHarness().build_implementer_prompt(
        title="SSE fix",
        description="Close writer",
        target_files=["src/new_module/sse_stream.py"],
        hydrated_context=hydrated,
    )
    assert "Related Cross-Module Lessons" in prompt
    assert "FAIL-ASYNC-1" in prompt


def test_live_benchmark_replay_collects_metrics_and_writes_overrides_yaml(tmp_path: Path) -> None:
    registry = ModelRegistry("config/models.yaml")
    runner = BenchmarkSuiteRunner(registry)
    overrides_out = tmp_path / "recommended_overrides.yaml"

    def _fake_executor(case, profile):
        if profile.profile_name == "local_first_step_up":
            return True, 2, 1, 3000, 0.015
        if profile.profile_name == "mid_tier_baseline":
            return True, 1, 0, 4000, 0.030
        return True, 1, 0, 4500, 0.060

    report = runner.run_live_replay(
        "config/benchmarks.yaml",
        write_overrides_path=overrides_out,
        case_executor=_fake_executor,
    )
    assert report.recommended_profile == "local_first_step_up"
    assert len(report.evaluated_profiles) == 3
    assert overrides_out.exists()

    written = yaml.safe_load(overrides_out.read_text(encoding="utf-8"))
    assert "agent_overrides" in written
    assert written["agent_overrides"]["implementer_coder"]["min_rank"] == 1


def test_live_benchmark_case_attaches_model_gateway_proxy(tmp_path: Path, monkeypatch) -> None:
    from batuta.benchmark.schemas import BenchmarkCase, RoutingProfileConfig
    from batuta.graph import workflow as wf_mod

    seen_proxies = []
    orig_build = wf_mod.build_workflow_graph

    def _spy_build(deps, checkpointer=None, options=None):
        seen_proxies.append(deps.proxy)
        return orig_build(deps, checkpointer=checkpointer, options=options)

    monkeypatch.setattr(wf_mod, "build_workflow_graph", _spy_build)

    registry = ModelRegistry("config/models.yaml")
    runner = BenchmarkSuiteRunner(registry)
    case = BenchmarkCase(
        case_id="BENCH-PROXY-1",
        title="Proxy wiring smoke",
        complexity="LOW",
        description="Verify live replay attaches proxy",
        repo_url=str(tmp_path),
        target_files=["app.py"],
        min_capable_rank=1,
    )
    profile = RoutingProfileConfig(
        profile_name="smoke",
        initial_implementer_rank=1,
        max_attempts=1,
    )
    passed, attempts, _, _, _ = runner._execute_case_live(
        case,
        profile,
        sandbox_config="config/sandbox.yaml",
        governance_config="config/governance.yaml",
        dry_run_sandbox=True,
    )
    assert passed is True
    assert attempts == 1
    assert len(seen_proxies) == 1
    assert seen_proxies[0] is not None
