import logging
import re
from contextlib import nullcontext
from typing import Any, Literal

from pydantic import ValidationError

from batuta.gateway.model_registry import (
    ModelBindingMetadata,
    ModelRegistry,
    active_telemetry_context,
    get_active_telemetry_context,
)
from batuta.gateway.structured_json import extract_json_object, extract_message_content
from batuta.governance.policies import GovernancePolicyEngine
from batuta.triage.deduplicator import DeduplicationMatch
from batuta.triage.prompts import TRIAGE_ROUTER_SYSTEM_PROMPT, build_triage_prompt
from batuta.triage.schemas import IncomingWorkItem, TriageDecision

logger = logging.getLogger(__name__)

_SENSITIVE_PATH_PATTERNS = (
    "migrations/",
    "migration",
    "schema.sql",
    "alembic/",
    ".github/workflows/",
    "dockerfile",
    "docker-compose",
)
_SENSITIVE_SEGMENT_RE = re.compile(
    r"(?:^|[/_.-])(?:auth|crypto|rbac|jwt|oauth|security|billing|secrets)(?:$|[/_.-])",
    re.IGNORECASE,
)


def is_sensitive_governance_target(
    paths: list[str],
    policy_engine: GovernancePolicyEngine | None = None,
) -> bool:
    """Returns True if any target file matches governance policies or sensitive defaults."""
    if policy_engine is not None:
        return bool(policy_engine.evaluate_pre_flight_targets(paths))
    for raw in paths:
        low = raw.replace("\\", "/").lower()
        if any(pat in low for pat in _SENSITIVE_PATH_PATTERNS) or _SENSITIVE_SEGMENT_RE.search(low):
            return True
    return False


class TriageRouterAgent:
    """Orchestrator / Triage Router enforcing Track A/B priority bounds, dedup step-up & HITL."""

    agent_name: str = "triage_router"

    def __init__(
        self,
        model_registry: ModelRegistry,
        dry_run: bool = False,
        policy_engine: GovernancePolicyEngine | None = None,
    ) -> None:
        self.model_registry = model_registry
        self.dry_run = dry_run
        self.policy_engine = policy_engine

    @staticmethod
    def _classify_track(item: IncomingWorkItem) -> Literal["TRACK_A_FEATURE", "TRACK_B_BUG"]:
        labels_lower = {lbl.lower() for lbl in item.labels}
        if item.source == "HUMAN_CLI" or "type:feature" in labels_lower:
            return "TRACK_A_FEATURE"
        if (
            item.source == "AUTONOMOUS_SCANNER"
            or "type:bug" in labels_lower
            or "agent:queued" in labels_lower
        ):
            return "TRACK_B_BUG"
        return "TRACK_B_BUG"

    @staticmethod
    def _default_priority_and_bounds(
        item: IncomingWorkItem, track: Literal["TRACK_A_FEATURE", "TRACK_B_BUG"]
    ) -> tuple[int, int, int]:
        if track == "TRACK_A_FEATURE":
            return 90, 80, 100
        cat = item.finding_category
        sev = item.finding_severity
        if sev == "CRITICAL" or (cat == "SECURITY" and sev in (None, "CRITICAL", "HIGH")):
            return 75, 70, 79
        if sev == "HIGH" or cat == "BUG":
            return 60, 50, 69
        if sev == "MEDIUM" or cat == "PERFORMANCE":
            return 40, 30, 49
        return 20, 10, 29

    def _default_assigned_rank(self, item: IncomingWorkItem, sensitive: bool) -> int:
        if sensitive or len(item.target_files) > 3:
            return min(3, self.model_registry.max_rank)
        if item.finding_severity in ("CRITICAL", "HIGH"):
            return min(2, self.model_registry.max_rank)
        return 1

    def triage(
        self,
        item: IncomingWorkItem,
        dedup_match: DeduplicationMatch | None = None,
        active_backlog_summaries: list[dict[str, Any]] | None = None,
    ) -> TriageDecision:
        track = self._classify_track(item)
        default_prio, min_prio, max_prio = self._default_priority_and_bounds(item, track)
        preempt = track == "TRACK_A_FEATURE"
        sensitive = is_sensitive_governance_target(
            item.target_files, policy_engine=self.policy_engine
        )
        default_rank = self._default_assigned_rank(item, sensitive)

        needs_step_up = bool(
            (dedup_match is not None and dedup_match.ambiguous_band) or len(item.target_files) > 3
        )
        requested_rank = min(2, self.model_registry.max_rank) if needs_step_up else 1
        escalated_from = 1 if (needs_step_up and requested_rank > 1) else None

        # Short-circuit confirmed deterministic duplicates and agy_cli (which is reserved for
        # workspace-aware headless subagents, not raw stateless classification).
        if (
            self.dry_run
            or (dedup_match is not None and dedup_match.is_duplicate)
            or self.model_registry.resolves_to_agy_cli(requested_rank, self.agent_name)
        ):
            ep = self.model_registry.get_candidates(requested_rank)[0]
            routing = ModelBindingMetadata(
                requested_rank=requested_rank,
                resolved_rank=requested_rank,
                max_configured_rank=self.model_registry.max_rank,
                resolved_provider=ep.provider,
                resolved_model=ep.model,
                fallback_index=0,
                escalated_from_rank=escalated_from,
            )
            is_dup = bool(dedup_match and dedup_match.is_duplicate)
            dup_id = dedup_match.duplicate_of_id if is_dup and dedup_match else None
            return TriageDecision(
                model_routing=routing,
                ticket_id=item.ticket_id,
                track=track,
                priority_score=default_prio,
                preempt_active_track_b=preempt,
                is_duplicate=is_dup,
                duplicate_of_id=dup_id,
                assigned_rank=default_rank,
                requires_hitl_gate=sensitive,
                routing_rationale=(
                    f"Deterministic triage: {track} (priority={default_prio}, "
                    f"sensitive={sensitive}, dup={is_dup})."
                )[:300],
                target_modules=list(item.target_files),
            )

        dedup_payload: dict[str, Any] | None = None
        if dedup_match is not None and (dedup_match.ambiguous_band or dedup_match.is_duplicate):
            dedup_payload = {
                "candidate_duplicate_of_id": dedup_match.duplicate_of_id,
                "similarity_score": round(dedup_match.similarity_score, 4),
                "ambiguous_band": dedup_match.ambiguous_band,
            }

        user_prompt = build_triage_prompt(
            item=item,
            dedup_candidate=dedup_payload,
            active_backlog_summaries=active_backlog_summaries,
        )
        tel_ctx = (
            nullcontext()
            if get_active_telemetry_context() is not None
            else active_telemetry_context(
                ticket_id=item.ticket_id,
                thread_id=f"triage-{item.ticket_id}",
                phase="TRIAGE",
            )
        )
        with tel_ctx:
            resp, metadata = self.model_registry.chat_completion(
                requested_rank=requested_rank,
                messages=[
                    {"role": "system", "content": TRIAGE_ROUTER_SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                agent_name=self.agent_name,
                escalated_from_rank=escalated_from,
                temperature=0.0,
            )
        raw_text = extract_message_content(resp)

        try:
            parsed = extract_json_object(raw_text)
        except ValueError as exc:
            logger.warning("TriageRouterAgent JSON parse fallback for %s: %s", item.ticket_id, exc)
            parsed = {}

        # Enforce hard deterministic guardrails over LLM output
        raw_prio = parsed.get("priority_score", default_prio)
        try:
            prio_int = int(raw_prio)
        except (TypeError, ValueError):
            prio_int = default_prio
        clamped_prio = max(min_prio, min(prio_int, max_prio))

        raw_rank = parsed.get("assigned_rank", default_rank)
        try:
            rank_int = int(raw_rank)
        except (TypeError, ValueError):
            rank_int = default_rank
        clamped_rank = max(1, min(rank_int, self.model_registry.max_rank))

        valid_active_ids = {
            str(s.get("ticket_id"))
            for s in (active_backlog_summaries or [])
            if s.get("ticket_id") and str(s.get("ticket_id")) != item.ticket_id
        }
        if dedup_match is not None and dedup_match.is_duplicate:
            is_dup = True
            dup_id = dedup_match.duplicate_of_id
        elif dedup_match is not None and dedup_match.ambiguous_band:
            is_dup = bool(parsed.get("is_duplicate", False))
            dup_id = parsed.get("duplicate_of_id") or (
                dedup_match.duplicate_of_id if is_dup else None
            )
        else:
            is_dup = bool(parsed.get("is_duplicate", False))
            dup_id = parsed.get("duplicate_of_id") if is_dup else None
        if is_dup and dup_id and valid_active_ids and dup_id not in valid_active_ids:
            if dedup_match and dedup_match.duplicate_of_id in valid_active_ids:
                dup_id = dedup_match.duplicate_of_id
            else:
                is_dup = False
                dup_id = None

        rationale = str(parsed.get("routing_rationale") or f"Routed {item.ticket_id} to {track}")[
            :300
        ]
        raw_mods = parsed.get("target_modules")
        if isinstance(raw_mods, str):
            target_modules = [raw_mods.strip()] if raw_mods.strip() else list(item.target_files)
        elif isinstance(raw_mods, list):
            target_modules = [str(m) for m in raw_mods if str(m).strip()] or list(item.target_files)
        else:
            target_modules = list(item.target_files)

        # Re-evaluate governance sensitivity against LLM-discovered target_modules too
        sensitive = sensitive or is_sensitive_governance_target(
            target_modules, policy_engine=self.policy_engine
        )
        effective_hitl = sensitive or bool(parsed.get("requires_hitl_gate", False))

        try:
            return TriageDecision(
                model_routing=metadata,
                ticket_id=item.ticket_id,
                track=track,
                priority_score=clamped_prio,
                preempt_active_track_b=preempt,
                is_duplicate=is_dup,
                duplicate_of_id=dup_id,
                assigned_rank=clamped_rank,
                requires_hitl_gate=effective_hitl,
                routing_rationale=rationale,
                target_modules=list(target_modules),
                discovered_insights=parsed.get("discovered_insights") or [],
                invalidated_knowledge_ids=parsed.get("invalidated_knowledge_ids") or [],
            )
        except ValidationError as exc:
            logger.warning("TriageRouterAgent schema fallback for %s: %s", item.ticket_id, exc)
            return TriageDecision(
                model_routing=metadata,
                ticket_id=item.ticket_id,
                track=track,
                priority_score=clamped_prio,
                preempt_active_track_b=preempt,
                is_duplicate=is_dup,
                duplicate_of_id=dup_id,
                assigned_rank=clamped_rank,
                requires_hitl_gate=effective_hitl,
                routing_rationale=rationale,
                target_modules=list(target_modules),
            )
