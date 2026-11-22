from typing import Literal

from pydantic import BaseModel, Field


class SpanRecord(BaseModel):
    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    ticket_id: str
    thread_id: str
    agent_role: str
    phase: str
    requested_rank: int | None = None
    resolved_rank: int | None = None
    provider: str | None = None
    model: str | None = None
    fallback_index: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    hydrated_entries_used: int = 0
    estimated_tokens_saved: int = 0
    duration_ms: float = 0.0
    status: Literal["OK", "ERROR", "CIRCUIT_TRIPPED", "HITL_PAUSED"] = "OK"
    error_message: str | None = None
    started_at: str
    ended_at: str


class TicketBudgetSnapshot(BaseModel):
    ticket_id: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    total_cost_usd: float = 0.0
    span_count: int = 0


class TelemetryDashboardMetrics(BaseModel):
    total_tickets_tracked: int
    total_spans: int
    total_tokens: int
    total_cost_usd: float
    daily_cost_usd: float
    estimated_tokens_saved_by_hydration: int
    debate_average_turns: float
    debate_deadlock_rate: float
    verification_pass_rate: float
    by_agent_role: dict[str, dict[str, float | int]] = Field(default_factory=dict)
