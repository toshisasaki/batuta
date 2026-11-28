import json

from batuta.deliberation.group_chat import BatutaGroupChatOrchestrator
from batuta.deliberation.personas import (
    LeadArchitectAgent,
    QATestStrategistAgent,
    SecurityStandardsAuditorAgent,
)
from batuta.deliberation.repo_context import RepoContextExtractor
from batuta.deliberation.schemas import (
    AuditVerdict,
    FileModificationPlan,
    ImplementationSpec,
    SecurityFinding,
    TestCaseSpec,
    TestPlan,
)
from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry


def _routing(rank: int = 4) -> ModelBindingMetadata:
    return ModelBindingMetadata(
        requested_rank=rank,
        resolved_rank=rank,
        max_configured_rank=4,
        resolved_provider="anthropic",
        resolved_model="claude-3-7-sonnet-20250219",
        fallback_index=0,
    )


def _make_spec(ticket_id: str, consensus_status: str = "FINALIZED") -> ImplementationSpec:
    return ImplementationSpec(
        model_routing=_routing(),
        spec_id=f"SPEC-{ticket_id}",
        ticket_id=ticket_id,
        architectural_summary="Modular parser update with explicit null guard.",
        design_patterns_applied=["Strategy"],
        file_plans=[
            FileModificationPlan(
                file_path="src/parser.py",
                action="MODIFY",
                responsibilities="Validate input before parsing",
            )
        ],
        step_by_step_instructions=["Add null check in parse()"],
        modularity_and_complexity_notes="Single responsibility preserved.",
        breaking_change=False,
        implementer_min_rank=2,
        consensus_status=consensus_status,  # type: ignore[arg-type]
    )


def _make_test_plan(
    ticket_id: str,
    qa_sign_off: str = "APPROVED",
    blocking_concerns: list[str] | None = None,
) -> TestPlan:
    return TestPlan(
        model_routing=_routing(),
        plan_id=f"PLAN-{ticket_id}",
        ticket_id=ticket_id,
        acceptance_criteria=["Null input raises ValueError cleanly"],
        test_cases=[
            TestCaseSpec(
                test_name="test_null_input",
                test_type="UNIT",
                target_file="tests/test_parser.py",
                given_preconditions="None payload",
                when_action="parse(None)",
                then_expected_outcome="Raises ValueError",
            )
        ],
        required_commands=["pytest -q tests/test_parser.py"],
        minimum_coverage_expectations="100% of new guard branch",
        qa_sign_off=qa_sign_off,  # type: ignore[arg-type]
        blocking_concerns=blocking_concerns or [],
    )


def _make_audit(
    ticket_id: str,
    verdict: str = "APPROVED",
    veto_reason: str = "",
) -> AuditVerdict:
    findings = (
        [
            SecurityFinding(
                rule_id="CWE-20",
                severity="HIGH",
                location="src/parser.py",
                description="Missing input validation",
                remediation_requirement="Validate untrusted input before parsing",
            )
        ]
        if verdict != "APPROVED"
        else []
    )
    return AuditVerdict(
        model_routing=_routing(),
        audit_id=f"AUD-{ticket_id}",
        ticket_id=ticket_id,
        phase="PRE_IMPLEMENTATION_DESIGN",
        verdict=verdict,  # type: ignore[arg-type]
        findings=findings,
        standards_compliance_notes="Checked OWASP Top 10.",
        veto_reason=veto_reason,
    )


def test_round1_early_unanimous_consensus_stops_at_turn_3(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    arch = LeadArchitectAgent(registry)
    qa = QATestStrategistAgent(registry)
    sec = SecurityStandardsAuditorAgent(registry)

    arch_calls = 0

    def fake_arch(**kwargs):
        nonlocal arch_calls
        arch_calls += 1
        return _make_spec(kwargs["ticket_id"], "FINALIZED")

    arch.propose_or_revise_spec = fake_arch  # type: ignore[method-assign]
    qa.review_spec_and_plan_tests = lambda **kw: _make_test_plan(kw["ticket_id"], "APPROVED")  # type: ignore[method-assign]
    sec.audit_design = lambda **kw: _make_audit(kw["ticket_id"], "APPROVED")  # type: ignore[method-assign]

    orch = BatutaGroupChatOrchestrator(
        registry, architect=arch, qa_strategist=qa, security_auditor=sec
    )
    res = orch.run_debate(
        ticket_id="T-R1",
        title="Add null guard",
        description="Handle None input",
        target_files=["src/parser.py"],
        repo_path=str(tmp_path),
    )

    assert res.converged is True
    assert res.turns_used == 3
    assert len(res.transcript) == 3
    assert arch_calls == 1


def test_round1_critique_resolved_in_round2_converges_at_turn_6(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    arch = LeadArchitectAgent(registry)
    qa = QATestStrategistAgent(registry)
    sec = SecurityStandardsAuditorAgent(registry)

    arch.propose_or_revise_spec = lambda **kw: _make_spec(  # type: ignore[method-assign]
        kw["ticket_id"], "DRAFT" if kw["round_number"] == 1 else "FINALIZED"
    )
    qa.review_spec_and_plan_tests = lambda **kw: _make_test_plan(  # type: ignore[method-assign]
        kw["ticket_id"],
        qa_sign_off="NEEDS_SPEC_REVISION" if kw["round_number"] == 1 else "APPROVED",
        blocking_concerns=["Missing null input guard"] if kw["round_number"] == 1 else [],
    )
    sec.audit_design = lambda **kw: _make_audit(  # type: ignore[method-assign]
        kw["ticket_id"],
        verdict="CHANGES_REQUIRED" if kw["round_number"] == 1 else "APPROVED",
    )

    orch = BatutaGroupChatOrchestrator(
        registry, architect=arch, qa_strategist=qa, security_auditor=sec
    )
    res = orch.run_debate(
        ticket_id="T-R2",
        title="Add null guard",
        description="Handle None input",
        target_files=["src/parser.py"],
        repo_path=str(tmp_path),
    )

    assert res.converged is True
    assert res.turns_used == 6
    assert len(res.transcript) == 6
    assert res.deadlock_reason is None


def test_6_turn_cap_without_unanimous_approval_triggers_deadlock(tmp_path):
    registry = ModelRegistry("config/models.yaml")
    arch = LeadArchitectAgent(registry)
    qa = QATestStrategistAgent(registry)
    sec = SecurityStandardsAuditorAgent(registry)

    arch.propose_or_revise_spec = lambda **kw: _make_spec(kw["ticket_id"], "FINALIZED")  # type: ignore[method-assign]
    qa.review_spec_and_plan_tests = lambda **kw: _make_test_plan(kw["ticket_id"], "APPROVED")  # type: ignore[method-assign]
    sec.audit_design = lambda **kw: _make_audit(  # type: ignore[method-assign]
        kw["ticket_id"],
        verdict="REJECTED_VETO",
        veto_reason="Unvalidated SQL interpolation",
    )

    orch = BatutaGroupChatOrchestrator(
        registry, architect=arch, qa_strategist=qa, security_auditor=sec
    )
    res = orch.run_debate(
        ticket_id="T-DEAD",
        title="Unsafe query",
        description="Run raw query",
        target_files=["src/parser.py"],
        repo_path=str(tmp_path),
    )

    assert res.converged is False
    assert res.turns_used == 6
    assert res.deadlock_reason is not None
    assert "REJECTED_VETO" in res.deadlock_reason


def test_json_code_fence_extraction_and_blueprint_insight_aliases(tmp_path, monkeypatch):
    registry = ModelRegistry("config/models.yaml")
    payload = {
        "spec_id": "SPEC-ALIAS-1",
        "ticket_id": "T-ALIAS",
        "architectural_summary": "Clean refactor",
        "design_patterns_applied": ["Adapter"],
        "file_plans": [
            {
                "file_path": "src/x.py",
                "action": "MODIFY",
                "responsibilities": "Update helper",
                "public_interfaces_affected": [],
            }
        ],
        "step_by_step_instructions": ["Refactor helper"],
        "modularity_and_complexity_notes": "Low complexity",
        "breaking_change": False,
        "implementer_min_rank": 2,
        "consensus_status": "FINALIZED",
        "discovered_insights": [
            {
                "category": "TRAP",
                "target_paths": ["src/x.py"],
                "observation": "Global cache mutates across tests",
                "recommended_rule": "Reset cache in fixture",
                "confidence": 0.85,
            }
        ],
        "invalidated_knowledge_ids": [],
    }

    def fake_chat_completion(**kwargs):
        fenced = f"Here is the spec:\n```json\n{json.dumps(payload)}\n```"
        return (
            {"choices": [{"message": {"role": "assistant", "content": fenced}}]},
            _routing(),
        )

    monkeypatch.setattr(registry, "chat_completion", fake_chat_completion)
    architect = LeadArchitectAgent(registry)
    spec = architect.propose_or_revise_spec(
        ticket_id="T-ALIAS",
        title="Refactor x",
        description="Refactor helper",
        target_files=["src/x.py"],
        repo_context="context",
        round_number=1,
    )

    assert spec.consensus_status == "FINALIZED"
    assert len(spec.discovered_insights) == 1
    insight = spec.discovered_insights[0]
    assert insight.category == "GOTCHA"
    assert insight.target_files == ["src/x.py"]
    assert insight.confidence_score == 0.85


def test_repo_context_ast_compression_and_suspect_hydration(tmp_path):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    mod = src_dir / "service.py"
    mod.write_text(
        "import os\n\n"
        "class AuthService:\n"
        "    def verify_token(self, token: str) -> bool:\n"
        "        return bool(token)\n\n"
        "def helper(x: int) -> int:\n"
        "    return x + 1\n",
        encoding="utf-8",
    )

    hydrated = {
        "active": [
            {
                "entry_id": "INV-1",
                "category": "INVARIANT",
                "content": "Never log raw tokens",
            }
        ],
        "suspect": [
            {
                "entry_id": "OLD-2",
                "category": "GOTCHA",
                "content": "Legacy token prefix check",
            }
        ],
        "quirks_markdown": "- Always validate expiry",
    }

    extractor = RepoContextExtractor(max_file_chars=2000, max_total_chars=4000)
    ctx = extractor.build_deliberation_context(
        repo_path=tmp_path,
        target_files=["src/service.py"],
        hydrated_context=hydrated,
    )

    assert "class AuthService" in ctx
    assert "def verify_token(self, token: str) -> bool" in ctx
    assert "def helper(x: int) -> int" in ctx
    assert "[SUSPECT - RE-VERIFY AGAINST CODE] [OLD-2]" in ctx
    assert "[ACTIVE] [INV-1]" in ctx
    assert len(ctx) <= 4000


def test_prioritized_context_budgeting_protects_target_slices_and_fast_file_finder(
    tmp_path, monkeypatch
):
    from batuta.triage import file_finder

    repo = tmp_path / "big_repo"
    (repo / "aaa").mkdir(parents=True)
    for idx in range(95):
        (repo / "aaa" / f"filler_{idx:03d}.py").write_text(
            f"def filler_{idx}():\n    return {idx}\n", encoding="utf-8"
        )
    (repo / "zzz").mkdir(parents=True)
    target = repo / "zzz" / "billing_retry.py"
    target.write_text(
        "def retry_charge(order_id: str) -> bool:\n    return bool(order_id)\n",
        encoding="utf-8",
    )

    # 1. Under a tight total budget, Target File Slices & Memory survive while file map trims first
    extractor = RepoContextExtractor(max_file_chars=2000, max_total_chars=1200)
    ctx = extractor.build_deliberation_context(
        repo_path=repo,
        target_files=["zzz/billing_retry.py"],
        hydrated_context={
            "active": [
                {
                    "entry_id": "INV-PAY",
                    "category": "INVARIANT",
                    "content": "Idempotency key is mandatory on retry_charge",
                }
            ],
            "suspect": [],
            "quirks_markdown": "",
        },
    )
    assert len(ctx) <= 1200
    assert "## Target File Slices" in ctx
    assert "def retry_charge(order_id: str) -> bool:" in ctx
    assert "Idempotency key is mandatory on retry_charge" in ctx
    assert "## Codebase Symbol Summaries" in ctx

    # 2. Large-repo file_finder bounds disk symbol reads to max_symbol_reads
    reads = 0
    orig_extract = file_finder._extract_symbol_summary

    def spy_extract(p):
        nonlocal reads
        reads += 1
        return orig_extract(p)

    monkeypatch.setattr(file_finder, "_extract_symbol_summary", spy_extract)
    found = file_finder.discover_relevant_files(
        repo,
        "Fix billing retry charge idempotency",
        max_files=3,
        max_symbol_reads=10,
    )
    assert reads <= 10
    assert "zzz/billing_retry.py" in found


def test_extract_json_object_does_not_get_hijacked_by_inner_markdown_fence() -> None:
    from batuta.deliberation.personas import extract_json_object

    raw_payload = {
        "operations": [
            {
                "action": "CREATE",
                "file_path": "README.md",
                "content": 'Example:\n```json\n{"nested": true}\n```\n',
            }
        ]
    }
    raw = json.dumps(raw_payload)
    extracted = extract_json_object(raw)
    assert extracted == raw_payload

    # Also works when wrapped in an outer ```json fence
    wrapped = f"Here is the patch:\n```json\n{raw}\n```"
    assert extract_json_object(wrapped) == raw_payload
