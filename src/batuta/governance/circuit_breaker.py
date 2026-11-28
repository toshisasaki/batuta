import time
from typing import Literal

from batuta.governance.config import CircuitBreakerConfig
from batuta.telemetry.store import TelemetryStore

BreakerReason = Literal["MAX_TOKENS", "MAX_COST_USD", "MAX_WALL_TIME", "MAX_DAILY_COST_USD"]


class CircuitBreakerTrippedError(RuntimeError):
    """Raised when a ticket exceeds token, cost, wall-time, or daily USD budget limits."""

    def __init__(
        self,
        ticket_id: str,
        reason: BreakerReason,
        observed_value: float,
        limit_value: float,
    ) -> None:
        self.ticket_id = ticket_id
        self.reason = reason
        self.observed_value = observed_value
        self.limit_value = limit_value
        super().__init__(
            f"Circuit breaker tripped for {ticket_id} ({reason}): "
            f"observed={observed_value:.4f} >= limit={limit_value:.4f}"
        )


class TicketCircuitBreaker:
    """Enforces per-ticket token, cost, wall-time, and daily spend circuit breakers."""

    def __init__(
        self,
        config: CircuitBreakerConfig,
        telemetry_store: TelemetryStore,
    ) -> None:
        self.config = config
        self.telemetry_store = telemetry_store
        self._ticket_started_at: dict[str, float] = {}
        self._ticket_token_offsets: dict[str, int] = {}
        self._ticket_cost_offsets: dict[str, float] = {}

    def start_ticket_timer(self, ticket_id: str, *, reset: bool = False) -> None:
        if reset or ticket_id not in self._ticket_started_at:
            self._ticket_started_at[ticket_id] = time.monotonic()

    def clear_ticket_timer(self, ticket_id: str) -> None:
        self._ticket_started_at.pop(ticket_id, None)
        self._ticket_token_offsets.pop(ticket_id, None)
        self._ticket_cost_offsets.pop(ticket_id, None)

    def reset_ticket_budget_window(self, ticket_id: str) -> None:
        """Grants a fresh per-ticket token/cost/wall-time window after human HITL REVISE."""
        self.start_ticket_timer(ticket_id, reset=True)
        usage = self.telemetry_store.get_ticket_usage(ticket_id)
        self._ticket_token_offsets[ticket_id] = usage.total_tokens
        self._ticket_cost_offsets[ticket_id] = usage.total_cost_usd

    def check_before_step(self, ticket_id: str) -> None:
        started = self._ticket_started_at.get(ticket_id)
        if started is None:
            self._ticket_started_at[ticket_id] = time.monotonic()
            started = self._ticket_started_at[ticket_id]

        elapsed = time.monotonic() - started
        if elapsed > self.config.max_wall_time_seconds_per_ticket:
            raise CircuitBreakerTrippedError(
                ticket_id=ticket_id,
                reason="MAX_WALL_TIME",
                observed_value=elapsed,
                limit_value=self.config.max_wall_time_seconds_per_ticket,
            )

        usage = self.telemetry_store.get_ticket_usage(ticket_id)
        effective_tokens = max(0, usage.total_tokens - self._ticket_token_offsets.get(ticket_id, 0))
        if effective_tokens >= self.config.max_tokens_per_ticket:
            raise CircuitBreakerTrippedError(
                ticket_id=ticket_id,
                reason="MAX_TOKENS",
                observed_value=float(effective_tokens),
                limit_value=float(self.config.max_tokens_per_ticket),
            )
        effective_cost = max(
            0.0, usage.total_cost_usd - self._ticket_cost_offsets.get(ticket_id, 0.0)
        )
        if effective_cost >= self.config.max_cost_usd_per_ticket:
            raise CircuitBreakerTrippedError(
                ticket_id=ticket_id,
                reason="MAX_COST_USD",
                observed_value=effective_cost,
                limit_value=self.config.max_cost_usd_per_ticket,
            )

        daily = self.telemetry_store.get_daily_cost_usd()
        if daily >= self.config.max_daily_cost_usd:
            raise CircuitBreakerTrippedError(
                ticket_id=ticket_id,
                reason="MAX_DAILY_COST_USD",
                observed_value=daily,
                limit_value=self.config.max_daily_cost_usd,
            )
