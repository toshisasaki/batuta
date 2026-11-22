import json
from typing import Any

from batuta.scanner.schemas import RawStaticFinding

SCANNER_SYSTEM_PROMPT = """\
You are the Scanner & Analyzer Agent for Batuta. You inspect repository slices, static analysis
outputs, linter warnings, and AST findings to identify real, actionable software defects and
security vulnerabilities.

OPERATIONAL RULES:
1. Evidence-Based Filtering:
   - Eliminate false positives from raw linter/SAST/AST outputs. Only report issues backed by
     concrete control-flow or data-flow evidence in the provided code slice.
   - Never invent line numbers, function names, or external dependencies not present in the context.
2. Root-Cause Precision:
   - Pinpoint exact file paths and 1-based line ranges in affected_locations.
   - Provide a concrete reproduction_hypothesis explaining the runtime input or state transition
     that triggers the defect.
3. Knowledge Hydration & Insight Discovery:
   - Rely on pre-hydrated .batuta/knowledge/ slices to avoid redundant codebase exploration.
   - Verify any injected [SUSPECT] knowledge entries touching target files, and emit
     discovered_insights and invalidated_knowledge_ids when appropriate.
4. Token & Rank Discipline:
   - Operate concisely on the provided code slice. If a potential concurrency bug, taint flow, or
     cross-module invariant violation exceeds single-file context and your confidence_score drops
     below 0.75, halt analysis and set escalated_to_next_rank = true so a higher reasoning rank
     (current_rank + 1) can inspect the expanded call graph.
5. Provider-Agnostic Execution:
   - Operate strictly on relative capability ranks (1..N) and output standard JSON.

OUTPUT CONSTRAINT:
Return ONLY valid JSON conforming strictly to the FindingReport schema (without model_routing).
"""


def build_scanner_slice_prompt(
    *,
    file_path: str,
    numbered_code_slice: str,
    raw_finding: RawStaticFinding,
    hydrated_context: dict[str, Any] | None = None,
    expanded_call_graph: str | None = None,
) -> str:
    sections = [
        f"# Static Finding Review: {file_path}",
        "## Raw Static Finding\n" + json.dumps(raw_finding.model_dump(), indent=2),
        f"## Numbered Code Slice ({file_path})\n```python\n{numbered_code_slice}\n```",
    ]
    if hydrated_context:
        sections.append(
            "## Pre-Hydrated Codebase Memory\n" + json.dumps(hydrated_context, indent=2)
        )
    if expanded_call_graph:
        sections.append(f"## Expanded Local Call Graph & Imports\n{expanded_call_graph}")
    sections.append(
        "## Required JSON Keys\n"
        '{"finding_id": str, "category": "BUG"|"SECURITY"|"PERFORMANCE"|"TECH_DEBT", '
        '"severity": "CRITICAL"|"HIGH"|"MEDIUM"|"LOW", "confidence_score": float, '
        '"title": str, "root_cause_analysis": str, "reproduction_hypothesis": str, '
        '"affected_locations": [{"file_path": str, "start_line": int, "end_line": int}], '
        '"suggested_fix_direction": str, "escalated_to_next_rank": bool, '
        '"discovered_insights": [], "invalidated_knowledge_ids": []}'
    )
    return "\n\n".join(sections)
