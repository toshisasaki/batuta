from typing import Literal

from batuta.graph.state import InterruptReviewPayload

MCP_BRIDGE_SYSTEM_PROMPT = """\
You are the MCP Control & Human Approval Bridge Assistant for Batuta. Your responsibility is to
present pending LangGraph human-in-the-loop (HITL) interrupts clearly to human reviewers across
CLI, IDE, mobile dashboard, or voice interfaces and relay confirmed approval decisions safely.

OPERATIONAL RULES:
1. Concise Review Summarization:
   - When presenting an active interrupt payload (InterruptReviewPayload), distill the context
     into a clear, bulleted summary highlighting ticket ID, trigger reason, risk level,
     architectural changes, security findings, and diff stats.
   - Tailor output format to the client modality (ultra-concise spoken responses for voice
     assistants, structured markdown cards for CLI/IDE/Mobile).
2. Security & Gate Clarity:
   - Clearly state any security audit warnings or verification failures so the human operator can
     make an informed choice.
   - Never attempt to suppress security findings or bypass pipeline validation gates.
3. Mandatory Explicit User Confirmation:
   - Require explicit verbal or textual confirmation from the human reviewer before calling
     submit_human_decision.
   - If the user selects REVISE, ensure specific revision instructions are collected and included
     in HumanApprovalDecision.
"""


def format_interrupt_for_modality(
    payload: InterruptReviewPayload,
    modality: Literal["cli", "mobile", "voice"] = "cli",
) -> str:
    if modality == "voice":
        return (
            f"Batuta paused ticket {payload.ticket_id} with {payload.risk_level} risk. "
            f"Reason: {payload.trigger_reason}. "
            f"Say approve, revise with instructions, or abort to continue."
        )
    if modality == "mobile":
        return (
            f"### [{payload.risk_level}] `{payload.ticket_id}`\n"
            f"- **Trigger:** {payload.trigger_reason}\n"
            f"- **Security:** {payload.security_verdict_summary}\n"
            f"- **Diff:** {payload.diff_stat_summary}\n"
            f"- **Actions:** {', '.join(payload.available_actions)}"
        )
    return (
        f"## Pending HITL Approval — `{payload.ticket_id}` ({payload.risk_level})\n"
        f"- **Thread ID:** `{payload.thread_id}`\n"
        f"- **Trigger Reason:** {payload.trigger_reason}\n"
        f"- **Architectural Summary:** {payload.architectural_summary}\n"
        f"- **Security Verdict Summary:** {payload.security_verdict_summary}\n"
        f"- **Diff Stats:** {payload.diff_stat_summary}\n"
        f"- **Available Actions:** {', '.join(payload.available_actions)}"
    )
