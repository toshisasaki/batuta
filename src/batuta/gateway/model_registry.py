import asyncio
import contextlib
import contextvars
import inspect
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, Field

from batuta.defaults import resolve_config_path
from batuta.execution_trace import emit_trace_log
from batuta.gateway.agy_runner import (
    AgyCliError,
    AgyCliRunner,
    AgyEffort,
    AgyPermissionMode,
    AgyRuntimeConfig,
    AgyTurnResult,
    build_local_agy_tiers,
)

logger = logging.getLogger(__name__)


def _get_litellm() -> Any:
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    import litellm

    return litellm


ProviderType = Literal[
    "google", "openai", "anthropic", "deepseek", "openai_compatible", "agy_cli"
]


def classify_gateway_error(exc: Exception) -> str:
    """Classifies provider invocation errors for horizontal failover telemetry."""
    if isinstance(exc, TimeoutError):
        return "timeout"
    status_code = getattr(exc, "status_code", None)
    if status_code == 429:
        return "rate_limit"
    if isinstance(status_code, int) and 500 <= status_code < 600:
        return "server_error"
    msg = str(exc).lower()
    if "missing api key" in msg or "authentication error" in msg or "not authenticated" in msg:
        return "missing_credentials"
    if "429" in msg or "rate limit" in msg or "quota" in msg:
        return "rate_limit"
    if "timeout" in msg or "timed out" in msg:
        return "timeout"
    if any(code in msg for code in ("500", "502", "503", "504", "server error")):
        return "server_error"
    return "provider_error"


class ModelBindingMetadata(BaseModel):
    requested_rank: int = Field(ge=1)
    resolved_rank: int = Field(ge=1)
    max_configured_rank: int = Field(ge=1)
    resolved_provider: ProviderType
    resolved_model: str
    fallback_index: int = Field(
        default=0, ge=0, description="0 = primary model, >= 1 = Nth fallback"
    )
    escalated_from_rank: int | None = None


class ModelEndpointConfig(BaseModel):
    provider: ProviderType
    model: str
    base_url: str | None = None
    api_key_env: str | None = None
    effort: AgyEffort | None = None
    agy_binary: str | None = None
    timeout_seconds: int | None = None
    cost_per_1k_input_tokens: float | None = None
    cost_per_1k_output_tokens: float | None = None


_DEFAULT_TIER_RATES_PER_1K: dict[int, tuple[float, float]] = {
    1: (0.00015, 0.0006),
    2: (0.0003, 0.0012),
    3: (0.0025, 0.010),
    4: (0.003, 0.015),
}

_TELEMETRY_CONTEXT: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "batuta_telemetry_context", default=None
)


def get_active_telemetry_context() -> dict[str, str] | None:
    """Returns the currently bound telemetry context dict, or None if none is active."""
    return _TELEMETRY_CONTEXT.get()


@contextlib.contextmanager
def active_telemetry_context(
    *, ticket_id: str, thread_id: str, phase: str
) -> Iterator[dict[str, str]]:
    """Binds active ticket/thread/phase metadata for ModelRegistry telemetry & circuit breakers."""
    ctx = {"ticket_id": ticket_id, "thread_id": thread_id, "phase": phase}
    token = _TELEMETRY_CONTEXT.set(ctx)
    try:
        yield ctx
    finally:
        _TELEMETRY_CONTEXT.reset(token)


def estimate_call_cost_usd(
    endpoint: ModelEndpointConfig,
    rank: int,
    prompt_tokens: int,
    completion_tokens: int,
) -> float:
    """Estimates USD cost using explicit rates, local $0, dynamic litellm.model_cost, or tier defaults."""
    if (
        endpoint.cost_per_1k_input_tokens is not None
        and endpoint.cost_per_1k_output_tokens is not None
    ):
        in_rate = endpoint.cost_per_1k_input_tokens
        out_rate = endpoint.cost_per_1k_output_tokens
        return (prompt_tokens / 1000.0) * in_rate + (completion_tokens / 1000.0) * out_rate

    if endpoint.provider == "agy_cli":
        return 0.0

    if endpoint.provider == "openai_compatible" and endpoint.base_url:
        host = (urlparse(endpoint.base_url).hostname or "").lower()
        if host in ("localhost", "127.0.0.1", "::1"):
            return 0.0

    cost_map = getattr(_get_litellm(), "model_cost", None)
    if isinstance(cost_map, dict):
        lookup_keys = [f"{endpoint.provider}/{endpoint.model}", endpoint.model]
        if endpoint.provider == "google":
            lookup_keys.insert(0, f"gemini/{endpoint.model}")
        for key in lookup_keys:
            info = cost_map.get(key)
            if isinstance(info, dict):
                in_per_tok = info.get("input_cost_per_token")
                out_per_tok = info.get("output_cost_per_token")
                if in_per_tok is not None and out_per_tok is not None:
                    return (
                        float(in_per_tok) * prompt_tokens + float(out_per_tok) * completion_tokens
                    )

    in_rate, out_rate = _DEFAULT_TIER_RATES_PER_1K.get(rank, (0.003, 0.015))
    return (prompt_tokens / 1000.0) * in_rate + (completion_tokens / 1000.0) * out_rate


class TierConfig(BaseModel):
    rank: int = Field(ge=1)
    primary: ModelEndpointConfig
    fallbacks: list[ModelEndpointConfig] = Field(default_factory=list)


class EscalationPolicyConfig(BaseModel):
    max_rank: int = Field(ge=1)
    step_up_on_failure: bool = True
    request_timeout_seconds: int = Field(default=300, ge=1)


class EmbeddingsConfig(BaseModel):
    provider: Literal["hash", "litellm"] = "hash"
    model: str = "text-embedding-3-small"
    dimensions: int = Field(default=256, ge=16)


class ModelGatewayConfig(BaseModel):
    escalation_policy: EscalationPolicyConfig
    tiers: list[TierConfig]
    agent_overrides: dict[str, dict[str, int]] = Field(default_factory=dict)
    embeddings: EmbeddingsConfig = Field(default_factory=EmbeddingsConfig)
    agy: AgyRuntimeConfig = Field(default_factory=AgyRuntimeConfig)


def _normalize_litellm_response(raw_response: Any) -> dict[str, Any]:
    if isinstance(raw_response, dict):
        return raw_response
    if hasattr(raw_response, "model_dump"):
        return dict(raw_response.model_dump())
    choices = getattr(raw_response, "choices", [])
    norm_choices = []
    for idx, ch in enumerate(choices):
        msg = getattr(ch, "message", None)
        content = getattr(msg, "content", None) if msg is not None else ""
        role = getattr(msg, "role", "assistant") if msg is not None else "assistant"
        msg_dict: dict[str, Any] = {"role": role, "content": content}
        tool_calls = getattr(msg, "tool_calls", None) if msg is not None else None
        if tool_calls:
            msg_dict["tool_calls"] = [
                tc.model_dump() if hasattr(tc, "model_dump") else tc for tc in tool_calls
            ]
        norm_choices.append(
            {
                "index": getattr(ch, "index", idx),
                "message": msg_dict,
                "finish_reason": getattr(ch, "finish_reason", "stop"),
            }
        )
    usage_obj = getattr(raw_response, "usage", None)
    usage = (
        usage_obj.model_dump()
        if usage_obj is not None and hasattr(usage_obj, "model_dump")
        else (usage_obj if isinstance(usage_obj, dict) else {})
    )
    return {
        "id": getattr(raw_response, "id", "chatcmpl-batuta"),
        "object": "chat.completion",
        "model": getattr(raw_response, "model", ""),
        "choices": norm_choices,
        "usage": usage,
    }


class ModelRegistry:
    """Provider-agnostic N-tier model router with horizontal failover and vertical step-up."""

    def __init__(self, config_path: str | Path = "config/models.yaml") -> None:
        resolved = resolve_config_path(config_path, "models.yaml")
        raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
        self.config = ModelGatewayConfig(**raw)
        self._tiers_by_rank: dict[int, TierConfig] = {t.rank: t for t in self.config.tiers}
        self._telemetry_store: Any | None = None
        self._circuit_breaker: Any | None = None
        self._agy_runner: AgyCliRunner = AgyCliRunner(self.config.agy)

    @property
    def agy_config(self) -> AgyRuntimeConfig:
        return self.config.agy

    @property
    def agy_runner(self) -> AgyCliRunner:
        return self._agy_runner

    @property
    def has_agy_cli(self) -> bool:
        return any(
            ep.provider == "agy_cli"
            for tier in self.config.tiers
            for ep in (tier.primary, *tier.fallbacks)
        )

    @property
    def uses_agy_cli_only(self) -> bool:
        endpoints = [
            ep for tier in self.config.tiers for ep in (tier.primary, *tier.fallbacks)
        ]
        return bool(endpoints) and all(ep.provider == "agy_cli" for ep in endpoints)

    def apply_local_agy_override(
        self,
        *,
        model: str | None = None,
        permission_mode: AgyPermissionMode | None = None,
        binary: str | None = None,
    ) -> None:
        """Overrides all routing tiers to local `agy_cli` and forces offline hash embeddings."""
        effective_bin = binary or self.config.agy.binary
        raw_tiers = build_local_agy_tiers(model_override=model, binary=effective_bin)
        new_tiers = [TierConfig(**t) for t in raw_tiers]
        self.config.tiers = new_tiers
        self._tiers_by_rank = {t.rank: t for t in new_tiers}
        self.config.escalation_policy.max_rank = len(new_tiers)
        self.config.embeddings.provider = "hash"
        if binary:
            self.config.agy.binary = binary
        if permission_mode:
            self.config.agy.permission_mode = permission_mode
        self._agy_runner = AgyCliRunner(self.config.agy)

    def resolves_to_agy_cli(self, requested_rank: int, agent_name: str | None = None) -> bool:
        """Returns True if the primary endpoint for this rank/role is `agy_cli`."""
        effective_rank = self.resolve_rank_for_agent(requested_rank, agent_name)
        candidates = self.get_candidates(effective_rank)
        return bool(candidates) and candidates[0].provider == "agy_cli"

    def invoke_agy_subagent(
        self,
        *,
        requested_rank: int,
        workspace_path: str | Path,
        role_instructions: str,
        task_brief: str,
        agent_name: str,
        escalated_from_rank: int | None = None,
        json_schema: dict[str, Any] | None = None,
    ) -> tuple[AgyTurnResult, ModelBindingMetadata]:
        """Delegates a workspace-aware read-only planning/review subagent turn to local `agy`."""
        self._check_breaker()
        started_iso = datetime.now(UTC).isoformat()
        t0 = time.monotonic()
        effective_rank = self.resolve_rank_for_agent(requested_rank, agent_name)
        timeout_s = max(
            self.config.escalation_policy.request_timeout_seconds,
            self.config.agy.planning_timeout_seconds,
        )

        ctx = _TELEMETRY_CONTEXT.get()
        active_ticket_id = ctx["ticket_id"] if ctx is not None else None

        def _call(endpoint: ModelEndpointConfig) -> AgyTurnResult:
            if endpoint.provider != "agy_cli":
                raise RuntimeError(
                    f"Skipping non-agy_cli candidate {endpoint.provider}/{endpoint.model} "
                    "during agy subagent delegation"
                )
            return self._agy_runner.run_subagent_task(
                workspace_path=workspace_path,
                role_instructions=role_instructions,
                task_brief=task_brief,
                agent_name=agent_name,
                model=endpoint.model,
                effort=endpoint.effort,
                timeout_seconds=timeout_s,
                binary_override=endpoint.agy_binary,
                json_schema=json_schema,
                ticket_id=active_ticket_id,
            )

        turn_res, meta = self.invoke_with_failover(
            requested_rank=effective_rank,
            caller=_call,
            escalated_from_rank=escalated_from_rank,
            original_requested_rank=requested_rank,
            agent_name=agent_name,
        )
        self.record_external_worker_telemetry(
            prompt=task_brief,
            response_text=turn_res.response_text,
            usage=turn_res.usage,
            metadata=meta,
            agent_name=agent_name,
            started_iso=started_iso,
            duration_ms=(time.monotonic() - t0) * 1000.0,
            status="OK",
        )
        return turn_res, meta

    def record_external_worker_telemetry(
        self,
        *,
        prompt: str,
        response_text: str,
        usage: dict[str, int] | None,
        metadata: ModelBindingMetadata,
        agent_name: str,
        started_iso: str,
        duration_ms: float,
        status: Literal["OK", "ERROR"] = "OK",
        error_message: str | None = None,
    ) -> None:
        """Records telemetry for host-side coding workers (e.g., AgyWorkerAdapter)."""
        self._record_completion_telemetry(
            messages=[{"role": "user", "content": prompt}],
            response={
                "choices": [{"message": {"content": response_text}}],
                "usage": dict(usage or {}),
            },
            metadata=metadata,
            agent_name=agent_name,
            started_iso=started_iso,
            duration_ms=duration_ms,
            status=status,
            error_message=error_message,
        )

    def attach_telemetry(
        self, telemetry_store: Any | None, circuit_breaker: Any | None = None
    ) -> None:
        """Attaches optional TelemetryStore and TicketCircuitBreaker hooks to this registry."""
        self._telemetry_store = telemetry_store
        self._circuit_breaker = circuit_breaker

    def _check_breaker(self) -> None:
        ctx = _TELEMETRY_CONTEXT.get()
        if ctx is not None and self._circuit_breaker is not None:
            self._circuit_breaker.check_before_step(ctx["ticket_id"])

    def _record_completion_telemetry(
        self,
        *,
        messages: list[dict[str, Any]],
        response: dict[str, Any],
        metadata: ModelBindingMetadata,
        agent_name: str | None,
        started_iso: str,
        duration_ms: float,
        status: Literal["OK", "ERROR"] = "OK",
        error_message: str | None = None,
        ctx_override: dict[str, str] | None = None,
    ) -> None:
        ctx = ctx_override if ctx_override is not None else _TELEMETRY_CONTEXT.get()
        if ctx is None or self._telemetry_store is None:
            return
        from batuta.telemetry.schemas import SpanRecord

        usage = response.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        total_tokens = int(usage.get("total_tokens") or 0)

        if total_tokens == 0 and prompt_tokens == 0 and completion_tokens == 0:
            prompt_chars = sum(len(str(m.get("content", ""))) for m in messages)
            choices = response.get("choices") or []
            comp_chars = (
                len(str((choices[0].get("message") or {}).get("content", ""))) if choices else 0
            )
            prompt_tokens = max(1, prompt_chars // 4) if prompt_chars else 0
            completion_tokens = max(1, comp_chars // 4) if comp_chars else 0
            total_tokens = prompt_tokens + completion_tokens
        elif total_tokens == 0:
            total_tokens = prompt_tokens + completion_tokens
        elif prompt_tokens == 0 and completion_tokens == 0:
            prompt_tokens = total_tokens

        candidates = self.get_candidates(metadata.resolved_rank)
        ep = candidates[min(metadata.fallback_index, len(candidates) - 1)]
        cost_usd = estimate_call_cost_usd(
            ep, metadata.resolved_rank, prompt_tokens, completion_tokens
        )
        span = SpanRecord(
            trace_id=uuid.uuid4().hex,
            span_id=uuid.uuid4().hex[:16],
            ticket_id=ctx["ticket_id"],
            thread_id=ctx["thread_id"],
            agent_role=agent_name or "gateway_caller",
            phase=ctx["phase"],
            requested_rank=metadata.requested_rank,
            resolved_rank=metadata.resolved_rank,
            provider=metadata.resolved_provider,
            model=metadata.resolved_model,
            fallback_index=metadata.fallback_index,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            estimated_cost_usd=cost_usd,
            duration_ms=round(duration_ms, 2),
            status=status,
            error_message=error_message,
            started_at=started_iso,
            ended_at=datetime.now(UTC).isoformat(),
        )
        self._telemetry_store.record_span(span)
        emit_trace_log(
            ctx["phase"],
            f"LLM {span.agent_role} -> {span.provider}/{span.model} "
            f"(rank {span.resolved_rank}) · {span.total_tokens} tok · {span.duration_ms:.0f}ms",
            category="llm",
            level="error" if status == "ERROR" else "info",
        )

    def _record_failover_error_span(
        self,
        *,
        endpoint: ModelEndpointConfig,
        requested_rank: int,
        resolved_rank: int,
        fallback_index: int,
        agent_name: str | None,
        error_message: str,
        ctx_override: dict[str, str] | None = None,
    ) -> None:
        ctx = ctx_override if ctx_override is not None else _TELEMETRY_CONTEXT.get()
        if ctx is None or self._telemetry_store is None:
            return
        from batuta.telemetry.schemas import SpanRecord

        now = datetime.now(UTC).isoformat()
        self._telemetry_store.record_span(
            SpanRecord(
                trace_id=uuid.uuid4().hex,
                span_id=uuid.uuid4().hex[:16],
                ticket_id=ctx["ticket_id"],
                thread_id=ctx["thread_id"],
                agent_role=agent_name or "gateway_caller",
                phase=ctx["phase"],
                requested_rank=requested_rank,
                resolved_rank=resolved_rank,
                provider=endpoint.provider,
                model=endpoint.model,
                fallback_index=fallback_index,
                status="ERROR",
                error_message=error_message[:400],
                started_at=now,
                ended_at=now,
            )
        )

    @property
    def max_rank(self) -> int:
        return self.config.escalation_policy.max_rank

    def build_embedder(self) -> Any:
        """Builds configured TextEmbedder (LiteLLMEmbedder or DeterministicHashEmbedder)."""
        from batuta.backlog.embeddings import DeterministicHashEmbedder, LiteLLMEmbedder

        cfg = self.config.embeddings
        if cfg.provider == "litellm":
            return LiteLLMEmbedder(model=cfg.model, dimensions=cfg.dimensions)
        return DeterministicHashEmbedder(dimensions=cfg.dimensions)

    def step_up_rank(self, current_rank: int) -> int:
        return min(current_rank + 1, self.max_rank)

    def resolve_rank_for_agent(self, requested_rank: int, agent_name: str | None = None) -> int:
        rank = max(1, min(requested_rank, self.max_rank))
        if agent_name and agent_name in self.config.agent_overrides:
            override = self.config.agent_overrides[agent_name]
            max_r = max(1, min(override.get("max_rank", self.max_rank), self.max_rank))
            min_r = min(max(1, override.get("min_rank", 1)), max_r)
            rank = max(min_r, min(rank, max_r))
        return rank

    def get_candidates(self, rank: int) -> list[ModelEndpointConfig]:
        clamped_rank = max(1, min(rank, self.max_rank))
        tier = self._tiers_by_rank.get(clamped_rank)
        if tier is None:
            if not self._tiers_by_rank:
                raise RuntimeError("No model tiers configured in models.yaml")
            nearest_rank = min(
                self._tiers_by_rank.keys(),
                key=lambda r: (abs(r - clamped_rank), r),
            )
            tier = self._tiers_by_rank[nearest_rank]
        return [tier.primary, *tier.fallbacks]

    def format_litellm_params(self, endpoint: ModelEndpointConfig) -> dict[str, Any]:
        params: dict[str, Any] = {
            "timeout": (
                endpoint.timeout_seconds
                if endpoint.timeout_seconds is not None
                else self.config.escalation_policy.request_timeout_seconds
            ),
        }
        if endpoint.provider == "google":
            params["model"] = f"gemini/{endpoint.model}"
        elif endpoint.provider == "openai":
            params["model"] = f"openai/{endpoint.model}"
        elif endpoint.provider == "anthropic":
            params["model"] = f"anthropic/{endpoint.model}"
        elif endpoint.provider == "deepseek":
            params["model"] = f"deepseek/{endpoint.model}"
        elif endpoint.provider == "openai_compatible":
            params["model"] = f"openai/{endpoint.model}"
            if endpoint.base_url:
                params["api_base"] = endpoint.base_url
            params["api_key"] = (
                os.environ.get(endpoint.api_key_env, "local-no-key")
                if endpoint.api_key_env
                else "local-no-key"
            )
            return params
        else:
            raise ValueError(f"Unsupported provider: {endpoint.provider}")

        default_env_by_provider = {
            "openai": "OPENAI_API_KEY",
            "anthropic": "ANTHROPIC_API_KEY",
            "google": "GEMINI_API_KEY",
            "deepseek": "DEEPSEEK_API_KEY",
        }
        api_key_env = endpoint.api_key_env or default_env_by_provider.get(endpoint.provider, "")
        api_key = os.environ.get(api_key_env, "")
        if not api_key:
            raise RuntimeError(
                f"Missing API key env var {api_key_env or endpoint.api_key_env} "
                f"for {endpoint.provider}/{endpoint.model}"
            )
        params["api_key"] = api_key
        if endpoint.base_url:
            params["api_base"] = endpoint.base_url
        return params

    def _build_binding_metadata(
        self,
        *,
        reported_req_rank: int,
        resolved_rank: int,
        endpoint: ModelEndpointConfig,
        fallback_index: int,
        escalated_from_rank: int | None,
    ) -> ModelBindingMetadata:
        return ModelBindingMetadata(
            requested_rank=reported_req_rank,
            resolved_rank=resolved_rank,
            max_configured_rank=self.max_rank,
            resolved_provider=endpoint.provider,
            resolved_model=endpoint.model,
            fallback_index=fallback_index,
            escalated_from_rank=escalated_from_rank,
        )

    def _on_failover_exception(
        self,
        *,
        endpoint: ModelEndpointConfig,
        reported_req_rank: int,
        resolved_rank: int,
        fallback_index: int,
        agent_name: str | None,
        exc: Exception,
        ctx_override: dict[str, Any] | None = None,
    ) -> None:
        logger.warning(
            "Model candidate %s/%s failed (%s), failing over: %s",
            endpoint.provider,
            endpoint.model,
            classify_gateway_error(exc),
            exc,
        )
        try:
            if ctx_override is not None:
                with active_telemetry_context(
                    ticket_id=str(ctx_override.get("ticket_id", "")),
                    thread_id=str(ctx_override.get("thread_id", "")),
                    phase=str(ctx_override.get("phase", "LLM")),
                ):
                    self._record_failover_error_span(
                        endpoint=endpoint,
                        requested_rank=reported_req_rank,
                        resolved_rank=resolved_rank,
                        fallback_index=fallback_index,
                        agent_name=agent_name,
                        error_message=str(exc),
                    )
            else:
                self._record_failover_error_span(
                    endpoint=endpoint,
                    requested_rank=reported_req_rank,
                    resolved_rank=resolved_rank,
                    fallback_index=fallback_index,
                    agent_name=agent_name,
                    error_message=str(exc),
                )
        except Exception as tel_exc:
            logger.warning("Failed to record failover telemetry span: %s", tel_exc)

    def _on_failover_exception_with_ctx(
        self,
        *,
        endpoint: ModelEndpointConfig,
        reported_req_rank: int,
        resolved_rank: int,
        fallback_index: int,
        agent_name: str | None,
        exc: Exception,
        ctx_override: dict[str, Any] | None,
    ) -> None:
        self._on_failover_exception(
            endpoint=endpoint,
            reported_req_rank=reported_req_rank,
            resolved_rank=resolved_rank,
            fallback_index=fallback_index,
            agent_name=agent_name,
            exc=exc,
            ctx_override=ctx_override,
        )

    def _build_completion_kwargs(
        self,
        endpoint: ModelEndpointConfig,
        messages: list[dict[str, Any]],
        temperature: float,
        response_format: dict[str, Any] | None,
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        parallel_tool_calls: bool | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            **self.format_litellm_params(endpoint),
            "messages": messages,
            "temperature": temperature,
        }
        if response_format is not None:
            kwargs["response_format"] = response_format
        if tools is not None:
            kwargs["tools"] = tools
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice
        if parallel_tool_calls is not None:
            kwargs["parallel_tool_calls"] = parallel_tool_calls
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        return kwargs

    def invoke_with_failover(
        self,
        requested_rank: int,
        caller: Callable[[ModelEndpointConfig], Any],
        escalated_from_rank: int | None = None,
        *,
        original_requested_rank: int | None = None,
        agent_name: str | None = None,
    ) -> tuple[Any, ModelBindingMetadata]:
        resolved_rank = max(1, min(requested_rank, self.max_rank))
        reported_req_rank = max(
            1, original_requested_rank if original_requested_rank is not None else requested_rank
        )
        candidates = self.get_candidates(resolved_rank)
        last_error: Exception | None = None

        for idx, endpoint in enumerate(candidates):
            try:
                response = caller(endpoint)
                return response, self._build_binding_metadata(
                    reported_req_rank=reported_req_rank,
                    resolved_rank=resolved_rank,
                    endpoint=endpoint,
                    fallback_index=idx,
                    escalated_from_rank=escalated_from_rank,
                )
            except (TypeError, ValueError):
                raise
            except AgyCliError as exc:
                if exc.error_kind in ("forbidden", "auth_expired", "quota_exhausted", "halted"):
                    raise
                last_error = exc
                self._on_failover_exception(
                    endpoint=endpoint,
                    reported_req_rank=reported_req_rank,
                    resolved_rank=resolved_rank,
                    fallback_index=idx,
                    agent_name=agent_name,
                    exc=exc,
                )
                continue
            except Exception as exc:
                if type(exc).__name__ == "CircuitBreakerTrippedError":
                    raise
                last_error = exc
                self._on_failover_exception(
                    endpoint=endpoint,
                    reported_req_rank=reported_req_rank,
                    resolved_rank=resolved_rank,
                    fallback_index=idx,
                    agent_name=agent_name,
                    exc=exc,
                )
                continue

        raise RuntimeError(
            f"All model candidates exhausted for rank {resolved_rank}"
        ) from last_error

    async def invoke_with_failover_async(
        self,
        requested_rank: int,
        caller: Callable[[ModelEndpointConfig], Awaitable[Any] | Any],
        escalated_from_rank: int | None = None,
        *,
        original_requested_rank: int | None = None,
        agent_name: str | None = None,
    ) -> tuple[Any, ModelBindingMetadata]:
        resolved_rank = max(1, min(requested_rank, self.max_rank))
        reported_req_rank = max(
            1, original_requested_rank if original_requested_rank is not None else requested_rank
        )
        candidates = self.get_candidates(resolved_rank)
        last_error: Exception | None = None

        for idx, endpoint in enumerate(candidates):
            try:
                maybe_awaitable = caller(endpoint)
                response = (
                    await maybe_awaitable
                    if inspect.isawaitable(maybe_awaitable)
                    else maybe_awaitable
                )
                return response, self._build_binding_metadata(
                    reported_req_rank=reported_req_rank,
                    resolved_rank=resolved_rank,
                    endpoint=endpoint,
                    fallback_index=idx,
                    escalated_from_rank=escalated_from_rank,
                )
            except (TypeError, ValueError):
                raise
            except AgyCliError as exc:
                if exc.error_kind in ("forbidden", "auth_expired", "quota_exhausted", "halted"):
                    raise
                last_error = exc
                self._on_failover_exception(
                    endpoint=endpoint,
                    reported_req_rank=reported_req_rank,
                    resolved_rank=resolved_rank,
                    fallback_index=idx,
                    agent_name=agent_name,
                    exc=exc,
                )
                continue
            except Exception as exc:
                if type(exc).__name__ == "CircuitBreakerTrippedError":
                    raise
                last_error = exc
                captured_ctx = get_active_telemetry_context()
                await asyncio.to_thread(
                    self._on_failover_exception_with_ctx,
                    endpoint=endpoint,
                    reported_req_rank=reported_req_rank,
                    resolved_rank=resolved_rank,
                    fallback_index=idx,
                    agent_name=agent_name,
                    exc=exc,
                    ctx_override=captured_ctx,
                )
                continue

        raise RuntimeError(
            f"All model candidates exhausted for rank {resolved_rank}"
        ) from last_error

    def chat_completion(
        self,
        requested_rank: int,
        messages: list[dict[str, Any]],
        agent_name: str | None = None,
        escalated_from_rank: int | None = None,
        temperature: float = 0.0,
        response_format: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        parallel_tool_calls: bool | None = None,
        max_tokens: int | None = None,
    ) -> tuple[dict[str, Any], ModelBindingMetadata]:
        self._check_breaker()
        started_iso = datetime.now(UTC).isoformat()
        t0 = time.monotonic()
        effective_rank = self.resolve_rank_for_agent(requested_rank, agent_name)

        def _call(endpoint: ModelEndpointConfig) -> dict[str, Any]:
            if endpoint.provider == "agy_cli":
                raise ValueError(
                    "Refusing to invoke local agy_cli through raw chat_completion(): "
                    "Antigravity CLI must be delegated as a workspace-aware headless subagent "
                    "(via invoke_agy_subagent or AgyWorkerAdapter), not a raw inference backend."
                )
            raw = _get_litellm().completion(
                **self._build_completion_kwargs(endpoint, messages, temperature, response_format)
            )
            return _normalize_litellm_response(raw)

        resp, meta = self.invoke_with_failover(
            requested_rank=effective_rank,
            caller=_call,
            escalated_from_rank=escalated_from_rank,
            original_requested_rank=requested_rank,
            agent_name=agent_name,
        )
        self._record_completion_telemetry(
            messages=messages,
            response=resp,
            metadata=meta,
            agent_name=agent_name,
            started_iso=started_iso,
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )
        return resp, meta

    async def achat_completion(
        self,
        requested_rank: int,
        messages: list[dict[str, Any]],
        agent_name: str | None = None,
        escalated_from_rank: int | None = None,
        temperature: float = 0.0,
        response_format: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        parallel_tool_calls: bool | None = None,
        max_tokens: int | None = None,
    ) -> tuple[dict[str, Any], ModelBindingMetadata]:
        captured_ctx = _TELEMETRY_CONTEXT.get()
        if captured_ctx is not None and self._circuit_breaker is not None:
            await asyncio.to_thread(
                self._circuit_breaker.check_before_step, captured_ctx["ticket_id"]
            )
        started_iso = datetime.now(UTC).isoformat()
        t0 = time.monotonic()
        effective_rank = self.resolve_rank_for_agent(requested_rank, agent_name)

        async def _call(endpoint: ModelEndpointConfig) -> dict[str, Any]:
            if endpoint.provider == "agy_cli":
                raise ValueError(
                    "Refusing to invoke local agy_cli through raw achat_completion(): "
                    "Antigravity CLI must be delegated as a workspace-aware headless subagent "
                    "(via invoke_agy_subagent or AgyWorkerAdapter), not a raw inference backend."
                )
            raw = await _get_litellm().acompletion(
                **self._build_completion_kwargs(
                    endpoint,
                    messages,
                    temperature,
                    response_format,
                    tools=tools,
                    tool_choice=tool_choice,
                    parallel_tool_calls=parallel_tool_calls,
                    max_tokens=max_tokens,
                )
            )
            return _normalize_litellm_response(raw)

        resp, meta = await self.invoke_with_failover_async(
            requested_rank=effective_rank,
            caller=_call,
            escalated_from_rank=escalated_from_rank,
            original_requested_rank=requested_rank,
            agent_name=agent_name,
        )
        await asyncio.to_thread(
            self._record_completion_telemetry,
            messages=messages,
            response=resp,
            metadata=meta,
            agent_name=agent_name,
            started_iso=started_iso,
            duration_ms=(time.monotonic() - t0) * 1000.0,
            ctx_override=captured_ctx,
        )
        return resp, meta

    async def achat_completion_stream(
        self,
        requested_rank: int,
        messages: list[dict[str, Any]],
        agent_name: str | None = None,
        escalated_from_rank: int | None = None,
        temperature: float = 0.0,
        response_format: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        parallel_tool_calls: bool | None = None,
        max_tokens: int | None = None,
    ) -> tuple[AsyncIterator[dict[str, Any]], ModelBindingMetadata]:
        """Streams SSE completion chunks while recording exact or estimated token telemetry."""
        captured_ctx = _TELEMETRY_CONTEXT.get()
        if captured_ctx is not None and self._circuit_breaker is not None:
            await asyncio.to_thread(
                self._circuit_breaker.check_before_step, captured_ctx["ticket_id"]
            )
        started_iso = datetime.now(UTC).isoformat()
        t0 = time.monotonic()
        effective_rank = self.resolve_rank_for_agent(requested_rank, agent_name)

        async def _call(endpoint: ModelEndpointConfig) -> Any:
            if endpoint.provider == "agy_cli":
                raise ValueError(
                    "Local agy_cli endpoints cannot be streamed through OpenAI-compatible proxy "
                    "endpoints; use coding_worker='agy' for headless coding delegation instead."
                )
            params = self.format_litellm_params(endpoint)
            kwargs: dict[str, Any] = {
                **params,
                "messages": messages,
                "temperature": temperature,
                "stream": True,
                "stream_options": {"include_usage": True},
            }
            if response_format is not None:
                kwargs["response_format"] = response_format
            if tools is not None:
                kwargs["tools"] = tools
            if tool_choice is not None:
                kwargs["tool_choice"] = tool_choice
            if parallel_tool_calls is not None:
                kwargs["parallel_tool_calls"] = parallel_tool_calls
            if max_tokens is not None:
                kwargs["max_tokens"] = max_tokens
            return await _get_litellm().acompletion(**kwargs)

        raw_stream, meta = await self.invoke_with_failover_async(
            requested_rank=effective_rank,
            caller=_call,
            escalated_from_rank=escalated_from_rank,
            original_requested_rank=requested_rank,
            agent_name=agent_name,
        )

        async def _metered_stream() -> AsyncIterator[dict[str, Any]]:
            accumulated_parts: list[str] = []
            seen_usage: dict[str, Any] = {}
            stream_error: str | None = None
            try:
                if hasattr(raw_stream, "__aiter__"):
                    async for raw_chunk in raw_stream:
                        chunk = (
                            raw_chunk.model_dump()
                            if hasattr(raw_chunk, "model_dump")
                            else (
                                dict(raw_chunk)
                                if isinstance(raw_chunk, dict)
                                else _normalize_litellm_response(raw_chunk)
                            )
                        )
                        if chunk.get("usage"):
                            seen_usage = dict(chunk["usage"])
                        for ch in chunk.get("choices") or []:
                            delta = ch.get("delta") or ch.get("message") or {}
                            if isinstance(delta, dict):
                                if delta.get("content"):
                                    accumulated_parts.append(str(delta["content"]))
                                if delta.get("tool_calls"):
                                    accumulated_parts.append(str(delta["tool_calls"]))
                        yield chunk
                else:
                    norm = _normalize_litellm_response(raw_stream)
                    if norm.get("usage"):
                        seen_usage = dict(norm["usage"])
                    choices = norm.get("choices") or []
                    first = choices[0] if choices else {}
                    msg = first.get("message") or {}
                    content = msg.get("content")
                    if content:
                        accumulated_parts.append(str(content))
                    delta_out: dict[str, Any] = {"role": "assistant", "content": content}
                    if msg.get("tool_calls"):
                        delta_out["tool_calls"] = msg["tool_calls"]
                        accumulated_parts.append(str(msg["tool_calls"]))
                    yield {
                        "id": norm.get("id", "chatcmpl-batuta"),
                        "object": "chat.completion.chunk",
                        "model": norm.get("model", meta.resolved_model),
                        "choices": [
                            {
                                "index": 0,
                                "delta": delta_out,
                                "finish_reason": first.get("finish_reason", "stop"),
                            }
                        ],
                        "usage": seen_usage or None,
                    }
            except Exception as exc:
                stream_error = str(exc)
                raise
            finally:
                aclose = getattr(raw_stream, "aclose", None)
                if callable(aclose):
                    try:
                        await aclose()
                    except Exception:
                        pass
                accumulated_text = "".join(accumulated_parts)
                prompt_tokens = int(seen_usage.get("prompt_tokens") or 0)
                completion_tokens = int(seen_usage.get("completion_tokens") or 0)
                if prompt_tokens == 0 and completion_tokens == 0:
                    total_seen = int(seen_usage.get("total_tokens") or 0)
                    if total_seen > 0:
                        completion_tokens = total_seen
                    else:
                        prompt_chars = sum(len(str(m.get("content", ""))) for m in messages)
                        prompt_tokens = max(1, prompt_chars // 4) if prompt_chars else 0
                        completion_tokens = (
                            max(1, len(accumulated_text) // 4) if accumulated_text else 0
                        )
                synthetic_resp = {
                    "choices": [{"message": {"content": accumulated_text}}],
                    "usage": {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                    },
                }
                try:
                    await asyncio.to_thread(
                        self._record_completion_telemetry,
                        messages=messages,
                        response=synthetic_resp,
                        metadata=meta,
                        agent_name=agent_name,
                        started_iso=started_iso,
                        duration_ms=(time.monotonic() - t0) * 1000.0,
                        status="ERROR" if stream_error is not None else "OK",
                        error_message=stream_error,
                        ctx_override=captured_ctx,
                    )
                except Exception as tel_exc:
                    logger.warning("Failed to record stream completion telemetry: %s", tel_exc)

        return _metered_stream(), meta
