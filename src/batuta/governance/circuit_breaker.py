import threading
import time
from collections import OrderedDict
from typing import Literal

from batuta.governance.config import CircuitBreakerConfig
from batuta.telemetry.store import TelemetryStore

BreakerReason = Literal[
    "MAX_TOKENS",
    "MAX_COST_USD",
    "MAX_WALL_TIME",
    "MAX_DAILY_COST_USD",
    "MAX_AGY_TURNS",
    "MAX_DAILY_AGY_TURNS",
]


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
    """Thread-safe per-ticket token, cost, wall-time, and daily spend circuit breakers."""

    _MAX_TRACKED_TICKETS = 512

    def __init__(
        self,
        config: CircuitBreakerConfig,
        telemetry_store: TelemetryStore,
    ) -> None:
        self.config = config
        self.telemetry_store = telemetry_store
        self._lock = threading.Lock()
        self._ticket_started_at: OrderedDict[str, float] = OrderedDict()
        self._ticket_token_offsets: dict[str, int] = {}
        self._ticket_cost_offsets: dict[str, float] = {}

    def _evict_if_needed_locked(self) -> None:
        while len(self._ticket_started_at) > self._MAX_TRACKED_TICKETS:
            oldest, _ = self._ticket_started_at.popitem(last=False)
            self._ticket_token_offsets.pop(oldest, None)
            self._ticket_cost_offsets.pop(oldest, None)

    def start_ticket_timer(self, ticket_id: str, *, reset: bool = False) -> None:
        with self._lock:
            if reset or ticket_id not in self._ticket_started_at:
                self._ticket_started_at[ticket_id] = time.monotonic()
            self._ticket_started_at.move_to_end(ticket_id)
            self._evict_if_needed_locked()

    def clear_ticket_timer(self, ticket_id: str) -> None:
        with self._lock:
            self._ticket_started_at.pop(ticket_id, None)
            self._ticket_token_offsets.pop(ticket_id, None)
            self._ticket_cost_offsets.pop(ticket_id, None)

    def reset_ticket_budget_window(self, ticket_id: str) -> None:
        """Grants a fresh per-ticket token/cost/wall-time window after human HITL REVISE."""
        usage = self.telemetry_store.get_ticket_usage(ticket_id)
        with self._lock:
            self._ticket_started_at[ticket_id] = time.monotonic()
            self._ticket_started_at.move_to_end(ticket_id)
            self._ticket_token_offsets[ticket_id] = usage.total_tokens
            self._ticket_cost_offsets[ticket_id] = usage.total_cost_usd
            self._evict_if_needed_locked()

    def check_before_step(self, ticket_id: str) -> None:
        with self._lock:
            started = self._ticket_started_at.get(ticket_id)
            if started is None:
                started = time.monotonic()
                self._ticket_started_at[ticket_id] = started
                self._evict_if_needed_locked()
            else:
                self._ticket_started_at.move_to_end(ticket_id)
            token_offset = self._ticket_token_offsets.get(ticket_id, 0)
            cost_offset = self._ticket_cost_offsets.get(ticket_id, 0.0)

        elapsed = time.monotonic() - started
        if elapsed > self.config.max_wall_time_seconds_per_ticket:
            raise CircuitBreakerTrippedError(
                ticket_id=ticket_id,
                reason="MAX_WALL_TIME",
                observed_value=elapsed,
                limit_value=self.config.max_wall_time_seconds_per_ticket,
            )

        usage = self.telemetry_store.get_ticket_usage(ticket_id)
        effective_tokens = max(0, usage.total_tokens - token_offset)
        if effective_tokens >= self.config.max_tokens_per_ticket:
            raise CircuitBreakerTrippedError(
                ticket_id=ticket_id,
                reason="MAX_TOKENS",
                observed_value=float(effective_tokens),
                limit_value=float(self.config.max_tokens_per_ticket),
            )
        effective_cost = max(0.0, usage.total_cost_usd - cost_offset)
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
