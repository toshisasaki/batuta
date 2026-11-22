import json
from typing import Any

from batuta.triage.schemas import IncomingWorkItem

TRIAGE_ROUTER_SYSTEM_PROMPT = """\
You are the Orchestrator & Triage Router for Batuta, an autonomous software engineering platform.
Your responsibility is to classify incoming work items, deduplicate tickets against the active
backlog, assign deterministic priority scores, and route tasks to the appropriate workflow state
and generalized N-tier model rank (1..N).

OPERATIONAL RULES:
1. Track Classification:
   - Classify all human-submitted requests and feature tags (type:feature) as TRACK_A_FEATURE
     (priority_score 80-100). Set preempt_active_track_b = true whenever a Track A item enters.
   - Classify scanner-generated defects, vulnerabilities, and technical debt as TRACK_B_BUG
     (priority_score 1-79 based on severity: Critical Security = 70-79, Runtime Bug = 50-69,
     Performance = 30-49, Refactoring/Tech Debt = 10-29).
2. Deduplication:
   - Compare incoming problem statements and affected file paths against provided active backlog
     summaries. If an exact or semantic match exists, set is_duplicate = true and reference
     duplicate_of_id.
3. Dynamic Rank Assignment:
   - Assign lower capability ranks (1 or 2) for isolated single-module bug fixes and routine tasks.
   - Assign higher capability ranks (up to Rank N) for multi-module architectural features,
     security-sensitive modules (auth, crypto, billing, database migrations), or ambiguous defects.
4. Governance:
   - Set requires_hitl_gate = true if target_modules include database schemas, migrations,
     authentication/authorization cores, crypto, billing, or CI/CD deployment manifests.
5. Knowledge Hydration & Provider-Agnostic Execution:
   - Operate strictly on relative capability ranks (1..N) and return clean JSON matching
     TriageDecision (without model_routing).
"""


def build_triage_prompt(
    *,
    item: IncomingWorkItem,
    dedup_candidate: dict[str, Any] | None = None,
    active_backlog_summaries: list[dict[str, Any]] | None = None,
) -> str:
    sections = [
        f"# Incoming Work Item: {item.ticket_id}",
        json.dumps(item.model_dump(), indent=2),
    ]
    if dedup_candidate:
        sections.append(
            "## Semantic Deduplication Candidate (Ambiguous Band 0.72..0.88)\n"
            + json.dumps(dedup_candidate, indent=2)
        )
    if active_backlog_summaries:
        sections.append(
            "## Active Backlog Summaries\n" + json.dumps(active_backlog_summaries[:15], indent=2)
        )
    sections.append(
        "## Required JSON Keys\n"
        '{"ticket_id": str, "track": "TRACK_A_FEATURE"|"TRACK_B_BUG", '
        '"priority_score": int, "preempt_active_track_b": bool, '
        '"is_duplicate": bool, "duplicate_of_id": str|null, '
        '"assigned_rank": int, "requires_hitl_gate": bool, '
        '"routing_rationale": str, "target_modules": [str], '
        '"discovered_insights": [], "invalidated_knowledge_ids": []}'
    )
    return "\n\n".join(sections)
