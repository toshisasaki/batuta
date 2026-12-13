import importlib.util
from collections.abc import Callable
from typing import Any

from batuta.deliberation.personas import (
    LeadArchitectAgent,
    QATestStrategistAgent,
    SecurityStandardsAuditorAgent,
)
from batuta.deliberation.repo_context import RepoContextExtractor
from batuta.deliberation.schemas import (
    MAX_DEBATE_TURNS,
    AuditVerdict,
    DebateTurnRecord,
    DeliberationResult,
    FileModificationPlan,
    ImplementationSpec,
    TestCaseSpec,
    TestPlan,
    is_unanimous_consensus,
)
from batuta.execution_trace import emit_trace_log
from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry
from batuta.knowledge.schemas import CandidateInsight


class BatutaGroupChatOrchestrator:
    """Bounded 6-turn (max 2 rounds) deliberation orchestrator requiring unanimous 3-way sign-off."""

    def __init__(
        self,
        model_registry: ModelRegistry,
        architect: LeadArchitectAgent | None = None,
        qa_strategist: QATestStrategistAgent | None = None,
        security_auditor: SecurityStandardsAuditorAgent | None = None,
        context_extractor: RepoContextExtractor | None = None,
        dry_run: bool = False,
    ) -> None:
        self.model_registry = model_registry
        self.architect = architect or LeadArchitectAgent(model_registry)
        self.qa_strategist = qa_strategist or QATestStrategistAgent(model_registry)
        self.security_auditor = security_auditor or SecurityStandardsAuditorAgent(model_registry)
        self.context_extractor = context_extractor or RepoContextExtractor()
        self.dry_run = dry_run

    def _build_dry_run_result(
        self,
        ticket_id: str,
        title: str,
        target_files: list[str],
    ) -> DeliberationResult:
        top_rank = self.model_registry.max_rank
        top_ep = self.model_registry.get_candidates(top_rank)[0]
        routing = ModelBindingMetadata(
            requested_rank=top_rank,
            resolved_rank=top_rank,
            max_configured_rank=top_rank,
            resolved_provider=top_ep.provider,
            resolved_model=top_ep.model,
            fallback_index=0,
        )
        file_plans = [
            FileModificationPlan(
                file_path=tf,
                action="MODIFY",
                responsibilities=f"Apply scoped changes for {ticket_id}: {title}",
            )
            for tf in target_files
        ]
        spec = ImplementationSpec(
            model_routing=routing,
            spec_id=f"SPEC-{ticket_id}-DRYRUN",
            ticket_id=ticket_id,
            architectural_summary=f"Dry-run specification for {ticket_id}: {title}",
            design_patterns_applied=["Single Responsibility"],
            file_plans=file_plans,
            step_by_step_instructions=[f"Update {', '.join(target_files)} cleanly."],
            modularity_and_complexity_notes="Minimal scoped dry-run patch.",
            breaking_change=False,
            implementer_min_rank=1,
            consensus_status="FINALIZED",
        )
        test_plan = TestPlan(
            model_routing=routing,
            plan_id=f"PLAN-{ticket_id}-DRYRUN",
            ticket_id=ticket_id,
            acceptance_criteria=[f"All existing and new checks pass for {ticket_id}"],
            test_cases=[
                TestCaseSpec(
                    test_name="test_dry_run_smoke",
                    test_type="UNIT",
                    target_file="tests/test_core_pipeline.py",
                    given_preconditions="Clean sandbox workspace",
                    when_action="Execute verification suite",
                    then_expected_outcome="All 6 deterministic verification gates pass",
                )
            ],
            required_commands=["pytest -q"],
            minimum_coverage_expectations="All modified paths covered by automated tests.",
            qa_sign_off="APPROVED",
            blocking_concerns=[],
        )
        audit = AuditVerdict(
            model_routing=routing,
            audit_id=f"AUD-DES-{ticket_id}-DRYRUN",
            ticket_id=ticket_id,
            phase="PRE_IMPLEMENTATION_DESIGN",
            verdict="APPROVED",
            findings=[],
            standards_compliance_notes="Dry-run pre-implementation security check approved.",
            veto_reason="",
        )
        transcript = [
            DebateTurnRecord(
                turn_number=1,
                round_number=1,
                speaker="LEAD_ARCHITECT",
                summary=spec.architectural_summary,
                output_payload=spec.model_dump(),
                model_routing=routing,
            ),
            DebateTurnRecord(
                turn_number=2,
                round_number=1,
                speaker="QA_STRATEGIST",
                summary=f"QA sign-off: {test_plan.qa_sign_off}",
                output_payload=test_plan.model_dump(),
                model_routing=routing,
            ),
            DebateTurnRecord(
                turn_number=3,
                round_number=1,
                speaker="SECURITY_AUDITOR",
                summary=f"Security verdict: {audit.verdict}",
                output_payload=audit.model_dump(),
                model_routing=routing,
            ),
        ]
        return DeliberationResult(
            ticket_id=ticket_id,
            converged=True,
            turns_used=3,
            transcript=transcript,
            implementation_spec=spec,
            test_plan=test_plan,
            audit_verdict=audit,
            requires_breaking_change_hitl=False,
            deadlock_reason=None,
        )

    def run_debate(
        self,
        ticket_id: str,
        title: str,
        description: str,
        target_files: list[str],
        repo_path: str | None = None,
        hydrated_context: dict[str, Any] | None = None,
        human_revision_notes: str | None = None,
        on_turn_complete: Callable[[DebateTurnRecord], None] | None = None,
    ) -> DeliberationResult:
        if self.dry_run:
            result = self._build_dry_run_result(ticket_id, title, target_files)
            if on_turn_complete is not None:
                for rec in result.transcript:
                    on_turn_complete(rec)
            return result

        if self.model_registry.has_agy_cli:
            # Let local `agy` subagents perform their own repository file/symbol investigation
            # via built-in tools; pass only pre-hydrated `.batuta/knowledge/` memory hints.
            repo_context = self.context_extractor.build_memory_only_context(
                hydrated_context=hydrated_context,
            )
        else:
            repo_context = self.context_extractor.build_deliberation_context(
                repo_path=repo_path,
                target_files=target_files,
                hydrated_context=hydrated_context,
            )

        transcript: list[DebateTurnRecord] = []
        all_insights: list[CandidateInsight] = []
        all_invalidated: list[str] = []

        spec: ImplementationSpec | None = None
        test_plan: TestPlan | None = None
        audit_verdict: AuditVerdict | None = None

        for round_num in (1, 2):
            base_turn = (round_num - 1) * 3

            # Turn 1 / 4: Lead Architect
            emit_trace_log(
                "run_deliberation",
                f"Round {round_num} Turn {base_turn + 1}/6: LeadArchitect drafting implementation spec...",
                category="lifecycle",
            )
            spec = self.architect.propose_or_revise_spec(
                ticket_id=ticket_id,
                title=title,
                description=description,
                target_files=target_files,
                repo_context=repo_context,
                round_number=round_num,
                prior_spec=spec,
                qa_feedback=test_plan,
                security_feedback=audit_verdict,
                human_revision_notes=human_revision_notes,
                workspace_path=repo_path,
            )
            arch_turn = DebateTurnRecord(
                turn_number=base_turn + 1,
                round_number=round_num,
                speaker="LEAD_ARCHITECT",
                summary=f"[{spec.consensus_status}] {spec.architectural_summary}",
                output_payload=spec.model_dump(),
                model_routing=spec.model_routing,
            )
            transcript.append(arch_turn)
            if on_turn_complete is not None:
                on_turn_complete(arch_turn)
            all_insights.extend(spec.discovered_insights)
            all_invalidated.extend(spec.invalidated_knowledge_ids)

            # Turn 2 / 5: QA & Test Strategist
            emit_trace_log(
                "run_deliberation",
                f"Round {round_num} Turn {base_turn + 2}/6: QATestStrategist reviewing spec & planning tests...",
                category="lifecycle",
            )
            test_plan = self.qa_strategist.review_spec_and_plan_tests(
                ticket_id=ticket_id,
                title=title,
                description=description,
                repo_context=repo_context,
                spec=spec,
                round_number=round_num,
                prior_test_plan=test_plan,
                workspace_path=repo_path,
            )
            qa_turn = DebateTurnRecord(
                turn_number=base_turn + 2,
                round_number=round_num,
                speaker="QA_STRATEGIST",
                summary=f"[{test_plan.qa_sign_off}] {len(test_plan.test_cases)} test case(s)",
                output_payload=test_plan.model_dump(),
                model_routing=test_plan.model_routing,
            )
            transcript.append(qa_turn)
            if on_turn_complete is not None:
                on_turn_complete(qa_turn)
            all_insights.extend(test_plan.discovered_insights)
            all_invalidated.extend(test_plan.invalidated_knowledge_ids)

            # Turn 3 / 6: Security & Standards Auditor
            emit_trace_log(
                "run_deliberation",
                f"Round {round_num} Turn {base_turn + 3}/6: SecurityStandardsAuditor auditing design...",
                category="lifecycle",
            )
            audit_verdict = self.security_auditor.audit_design(
                ticket_id=ticket_id,
                title=title,
                description=description,
                repo_context=repo_context,
                spec=spec,
                test_plan=test_plan,
                round_number=round_num,
                prior_audit_verdict=audit_verdict,
                workspace_path=repo_path,
            )
            sec_turn = DebateTurnRecord(
                turn_number=base_turn + 3,
                round_number=round_num,
                speaker="SECURITY_AUDITOR",
                summary=f"[{audit_verdict.verdict}] {audit_verdict.standards_compliance_notes}",
                output_payload=audit_verdict.model_dump(),
                model_routing=audit_verdict.model_routing,
            )
            transcript.append(sec_turn)
            if on_turn_complete is not None:
                on_turn_complete(sec_turn)
            all_insights.extend(audit_verdict.discovered_insights)
            all_invalidated.extend(audit_verdict.invalidated_knowledge_ids)

            if is_unanimous_consensus(spec, test_plan, audit_verdict):
                break

        converged = is_unanimous_consensus(spec, test_plan, audit_verdict)
        requires_breaking = bool(spec and spec.breaking_change)
        deadlock_reason: str | None = None
        if not converged:
            reasons: list[str] = []
            if spec is None or spec.consensus_status != "FINALIZED":
                status_val = spec.consensus_status if spec else "MISSING"
                reasons.append(f"LeadArchitect consensus_status={status_val}")
            if test_plan is None or test_plan.qa_sign_off != "APPROVED":
                qa_val = test_plan.qa_sign_off if test_plan else "MISSING"
                concerns = "; ".join(test_plan.blocking_concerns) if test_plan else ""
                reasons.append(
                    f"QAStrategist qa_sign_off={qa_val}" + (f" ({concerns})" if concerns else "")
                )
            if audit_verdict is None or audit_verdict.verdict != "APPROVED":
                sec_val = audit_verdict.verdict if audit_verdict else "MISSING"
                veto = audit_verdict.veto_reason if audit_verdict else ""
                reasons.append(
                    f"SecurityAuditor verdict={sec_val}" + (f" ({veto})" if veto else "")
                )
            deadlock_reason = (
                f"Deliberation reached {len(transcript)}/{MAX_DEBATE_TURNS} turns without "
                f"unanimous 3-way sign-off: {'; '.join(reasons)}"
            )

        dedup_insights = _dedupe_insights(all_insights)
        dedup_invalidated = list(dict.fromkeys(all_invalidated))

        return DeliberationResult(
            ticket_id=ticket_id,
            converged=converged,
            turns_used=len(transcript),
            transcript=transcript,
            implementation_spec=spec,
            test_plan=test_plan,
            audit_verdict=audit_verdict,
            requires_breaking_change_hitl=requires_breaking,
            deadlock_reason=deadlock_reason,
            discovered_insights=dedup_insights,
            invalidated_knowledge_ids=dedup_invalidated,
        )


class AG2GroupChatAdapter:
    """Optional AutoGen / AG2 GroupChat adapter that falls back cleanly to BatutaGroupChatOrchestrator."""

    def __init__(
        self,
        model_registry: ModelRegistry,
        architect: LeadArchitectAgent | None = None,
        qa_strategist: QATestStrategistAgent | None = None,
        security_auditor: SecurityStandardsAuditorAgent | None = None,
        context_extractor: RepoContextExtractor | None = None,
        dry_run: bool = False,
        use_ag2: bool = False,
    ) -> None:
        self._native = BatutaGroupChatOrchestrator(
            model_registry=model_registry,
            architect=architect,
            qa_strategist=qa_strategist,
            security_auditor=security_auditor,
            context_extractor=context_extractor,
            dry_run=dry_run,
        )
        self.use_ag2 = use_ag2

    @staticmethod
    def is_ag2_available() -> bool:
        return importlib.util.find_spec("autogen") is not None

    def run_debate(
        self,
        ticket_id: str,
        title: str,
        description: str,
        target_files: list[str],
        repo_path: str | None = None,
        hydrated_context: dict[str, Any] | None = None,
        human_revision_notes: str | None = None,
        on_turn_complete: Callable[[DebateTurnRecord], None] | None = None,
    ) -> DeliberationResult:
        if self._native.dry_run or not self.use_ag2 or not self.is_ag2_available():
            return self._native.run_debate(
                ticket_id=ticket_id,
                title=title,
                description=description,
                target_files=target_files,
                repo_path=repo_path,
                hydrated_context=hydrated_context,
                human_revision_notes=human_revision_notes,
                on_turn_complete=on_turn_complete,
            )

        import autogen

        repo_context = self._native.context_extractor.build_deliberation_context(
            repo_path=repo_path,
            target_files=target_files,
            hydrated_context=hydrated_context,
        )
        state: dict[str, Any] = {
            "round": 1,
            "turn": 0,
            "spec": None,
            "test_plan": None,
            "audit": None,
            "transcript": [],
            "insights": [],
            "invalidated": [],
        }

        def _arch_reply(
            recipient: Any, messages: Any, sender: Any, config: Any
        ) -> tuple[bool, str]:
            state["turn"] += 1
            rnd = 1 if state["turn"] <= 3 else 2
            state["round"] = rnd
            spec = self._native.architect.propose_or_revise_spec(
                ticket_id=ticket_id,
                title=title,
                description=description,
                target_files=target_files,
                repo_context=repo_context,
                round_number=rnd,
                prior_spec=state["spec"],
                qa_feedback=state["test_plan"],
                security_feedback=state["audit"],
                human_revision_notes=human_revision_notes,
                workspace_path=repo_path,
            )
            state["spec"] = spec
            state["transcript"].append(
                DebateTurnRecord(
                    turn_number=state["turn"],
                    round_number=rnd,
                    speaker="LEAD_ARCHITECT",
                    summary=f"[{spec.consensus_status}] {spec.architectural_summary}",
                    output_payload=spec.model_dump(),
                    model_routing=spec.model_routing,
                )
            )
            state["insights"].extend(spec.discovered_insights)
            state["invalidated"].extend(spec.invalidated_knowledge_ids)
            return True, spec.model_dump_json()

        def _qa_reply(recipient: Any, messages: Any, sender: Any, config: Any) -> tuple[bool, str]:
            state["turn"] += 1
            rnd = state["round"]
            tp = self._native.qa_strategist.review_spec_and_plan_tests(
                ticket_id=ticket_id,
                title=title,
                description=description,
                repo_context=repo_context,
                spec=state["spec"],
                round_number=rnd,
                prior_test_plan=state["test_plan"],
                workspace_path=repo_path,
            )
            state["test_plan"] = tp
            state["transcript"].append(
                DebateTurnRecord(
                    turn_number=state["turn"],
                    round_number=rnd,
                    speaker="QA_STRATEGIST",
                    summary=f"[{tp.qa_sign_off}] {len(tp.test_cases)} test case(s)",
                    output_payload=tp.model_dump(),
                    model_routing=tp.model_routing,
                )
            )
            state["insights"].extend(tp.discovered_insights)
            state["invalidated"].extend(tp.invalidated_knowledge_ids)
            return True, tp.model_dump_json()

        def _sec_reply(recipient: Any, messages: Any, sender: Any, config: Any) -> tuple[bool, str]:
            state["turn"] += 1
            rnd = state["round"]
            av = self._native.security_auditor.audit_design(
                ticket_id=ticket_id,
                title=title,
                description=description,
                repo_context=repo_context,
                spec=state["spec"],
                test_plan=state["test_plan"],
                round_number=rnd,
                workspace_path=repo_path,
            )
            state["audit"] = av
            state["transcript"].append(
                DebateTurnRecord(
                    turn_number=state["turn"],
                    round_number=rnd,
                    speaker="SECURITY_AUDITOR",
                    summary=f"[{av.verdict}] {av.standards_compliance_notes}",
                    output_payload=av.model_dump(),
                    model_routing=av.model_routing,
                )
            )
            state["insights"].extend(av.discovered_insights)
            state["invalidated"].extend(av.invalidated_knowledge_ids)
            payload = av.model_dump_json()
            if is_unanimous_consensus(state["spec"], state["test_plan"], av):
                return True, f"CONSENSUS_REACHED\n{payload}"
            return True, payload

        arch_agent = autogen.ConversableAgent(
            name="LeadArchitect", llm_config=False, human_input_mode="NEVER"
        )
        qa_agent = autogen.ConversableAgent(
            name="QATestStrategist", llm_config=False, human_input_mode="NEVER"
        )
        sec_agent = autogen.ConversableAgent(
            name="SecurityAuditor", llm_config=False, human_input_mode="NEVER"
        )
        arch_agent.register_reply([autogen.Agent, None], _arch_reply)
        qa_agent.register_reply([autogen.Agent, None], _qa_reply)
        sec_agent.register_reply([autogen.Agent, None], _sec_reply)

        initiator = autogen.ConversableAgent(
            name="DeliberationCoordinator", llm_config=False, human_input_mode="NEVER"
        )
        group_chat = autogen.GroupChat(
            agents=[arch_agent, qa_agent, sec_agent],
            messages=[],
            max_round=MAX_DEBATE_TURNS + 1,
            speaker_selection_method="round_robin",
        )
        manager = autogen.GroupChatManager(
            groupchat=group_chat,
            llm_config=False,
            is_termination_msg=lambda m: "CONSENSUS_REACHED" in str(m.get("content", "")),
        )
        initiator.initiate_chat(manager, message=f"Deliberate ticket {ticket_id}: {title}")

        spec = state["spec"]
        tp = state["test_plan"]
        av = state["audit"]
        converged = is_unanimous_consensus(spec, tp, av)
        return DeliberationResult(
            ticket_id=ticket_id,
            converged=converged,
            turns_used=len(state["transcript"]),
            transcript=state["transcript"],
            implementation_spec=spec,
            test_plan=tp,
            audit_verdict=av,
            requires_breaking_change_hitl=bool(spec and spec.breaking_change),
            deadlock_reason=None
            if converged
            else f"AG2 deliberation reached {len(state['transcript'])}/{MAX_DEBATE_TURNS} turns without unanimous sign-off.",
            discovered_insights=_dedupe_insights(state["insights"]),
            invalidated_knowledge_ids=list(dict.fromkeys(state["invalidated"])),
        )


def _dedupe_insights(insights: list[CandidateInsight]) -> list[CandidateInsight]:
    seen: set[tuple[str, tuple[str, ...], str]] = set()
    unique: list[CandidateInsight] = []
    for item in insights:
        key = (item.category, tuple(item.target_files), item.summary)
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique
