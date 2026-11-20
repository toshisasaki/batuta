import inspect
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import litellm
import yaml
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

ProviderType = Literal["google", "openai", "anthropic", "openai_compatible"]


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
    if "missing api key" in msg:
        return "missing_credentials"
    if "429" in msg or "rate limit" in msg:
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


class TierConfig(BaseModel):
    rank: int = Field(ge=1)
    primary: ModelEndpointConfig
    fallbacks: list[ModelEndpointConfig] = Field(default_factory=list)


class EscalationPolicyConfig(BaseModel):
    max_rank: int = Field(ge=1)
    step_up_on_failure: bool = True
    request_timeout_seconds: int = 90


class ModelGatewayConfig(BaseModel):
    escalation_policy: EscalationPolicyConfig
    tiers: list[TierConfig]
    agent_overrides: dict[str, dict[str, int]] = Field(default_factory=dict)


def _normalize_litellm_response(raw_response: Any) -> dict[str, Any]:
    if isinstance(raw_response, dict):
        return raw_response
    if hasattr(raw_response, "model_dump"):
        return dict(raw_response.model_dump())
    choices = getattr(raw_response, "choices", [])
    norm_choices = []
    for idx, ch in enumerate(choices):
        msg = getattr(ch, "message", None)
        content = getattr(msg, "content", "") if msg is not None else ""
        role = getattr(msg, "role", "assistant") if msg is not None else "assistant"
        norm_choices.append(
            {
                "index": getattr(ch, "index", idx),
                "message": {"role": role, "content": content},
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
        raw = yaml.safe_load(Path(config_path).read_text())
        self.config = ModelGatewayConfig(**raw)
        self._tiers_by_rank: dict[int, TierConfig] = {t.rank: t for t in self.config.tiers}

    @property
    def max_rank(self) -> int:
        return self.config.escalation_policy.max_rank

    def step_up_rank(self, current_rank: int) -> int:
        return min(current_rank + 1, self.max_rank)

    def resolve_rank_for_agent(self, requested_rank: int, agent_name: str | None = None) -> int:
        rank = max(1, min(requested_rank, self.max_rank))
        if agent_name and agent_name in self.config.agent_overrides:
            override = self.config.agent_overrides[agent_name]
            min_r = override.get("min_rank", 1)
            max_r = min(override.get("max_rank", self.max_rank), self.max_rank)
            rank = max(min_r, min(rank, max_r))
        return rank

    def get_candidates(self, rank: int) -> list[ModelEndpointConfig]:
        clamped_rank = max(1, min(rank, self.max_rank))
        tier = self._tiers_by_rank[clamped_rank]
        return [tier.primary, *tier.fallbacks]

    def format_litellm_params(self, endpoint: ModelEndpointConfig) -> dict[str, Any]:
        params: dict[str, Any] = {
            "timeout": self.config.escalation_policy.request_timeout_seconds,
        }
        if endpoint.provider == "google":
            params["model"] = f"gemini/{endpoint.model}"
        elif endpoint.provider == "openai":
            params["model"] = f"openai/{endpoint.model}"
        elif endpoint.provider == "anthropic":
            params["model"] = f"anthropic/{endpoint.model}"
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

        api_key = os.environ.get(endpoint.api_key_env or "", "")
        if not api_key:
            raise RuntimeError(
                f"Missing API key env var {endpoint.api_key_env} "
                f"for {endpoint.provider}/{endpoint.model}"
            )
        params["api_key"] = api_key
        if endpoint.base_url:
            params["api_base"] = endpoint.base_url
        return params

    def invoke_with_failover(
        self,
        requested_rank: int,
        caller: Callable[[ModelEndpointConfig], Any],
        escalated_from_rank: int | None = None,
    ) -> tuple[Any, ModelBindingMetadata]:
        resolved_rank = max(1, min(requested_rank, self.max_rank))
        candidates = self.get_candidates(resolved_rank)
        last_error: Exception | None = None

        for idx, endpoint in enumerate(candidates):
            try:
                response = caller(endpoint)
                metadata = ModelBindingMetadata(
                    requested_rank=requested_rank,
                    resolved_rank=resolved_rank,
                    max_configured_rank=self.max_rank,
                    resolved_provider=endpoint.provider,
                    resolved_model=endpoint.model,
                    fallback_index=idx,
                    escalated_from_rank=escalated_from_rank,
                )
                return response, metadata
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Model candidate %s/%s failed (%s), failing over: %s",
                    endpoint.provider,
                    endpoint.model,
                    classify_gateway_error(exc),
                    exc,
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
    ) -> tuple[Any, ModelBindingMetadata]:
        resolved_rank = max(1, min(requested_rank, self.max_rank))
        candidates = self.get_candidates(resolved_rank)
        last_error: Exception | None = None

        for idx, endpoint in enumerate(candidates):
            try:
                maybe_awaitable = caller(endpoint)
                if inspect.isawaitable(maybe_awaitable):
                    response = await maybe_awaitable
                else:
                    response = maybe_awaitable
                metadata = ModelBindingMetadata(
                    requested_rank=requested_rank,
                    resolved_rank=resolved_rank,
                    max_configured_rank=self.max_rank,
                    resolved_provider=endpoint.provider,
                    resolved_model=endpoint.model,
                    fallback_index=idx,
                    escalated_from_rank=escalated_from_rank,
                )
                return response, metadata
            except Exception as exc:
                last_error = exc
                logger.warning(
                    "Model candidate %s/%s failed (%s), failing over: %s",
                    endpoint.provider,
                    endpoint.model,
                    classify_gateway_error(exc),
                    exc,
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
    ) -> tuple[dict[str, Any], ModelBindingMetadata]:
        effective_rank = self.resolve_rank_for_agent(requested_rank, agent_name)

        def _call(endpoint: ModelEndpointConfig) -> dict[str, Any]:
            params = self.format_litellm_params(endpoint)
            kwargs: dict[str, Any] = {
                **params,
                "messages": messages,
                "temperature": temperature,
            }
            if response_format is not None:
                kwargs["response_format"] = response_format
            raw = litellm.completion(**kwargs)
            return _normalize_litellm_response(raw)

        return self.invoke_with_failover(
            requested_rank=effective_rank,
            caller=_call,
            escalated_from_rank=escalated_from_rank,
        )

    async def achat_completion(
        self,
        requested_rank: int,
        messages: list[dict[str, Any]],
        agent_name: str | None = None,
        escalated_from_rank: int | None = None,
        temperature: float = 0.0,
        response_format: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], ModelBindingMetadata]:
        effective_rank = self.resolve_rank_for_agent(requested_rank, agent_name)

        async def _call(endpoint: ModelEndpointConfig) -> dict[str, Any]:
            params = self.format_litellm_params(endpoint)
            kwargs: dict[str, Any] = {
                **params,
                "messages": messages,
                "temperature": temperature,
            }
            if response_format is not None:
                kwargs["response_format"] = response_format
            raw = await litellm.acompletion(**kwargs)
            return _normalize_litellm_response(raw)

        return await self.invoke_with_failover_async(
            requested_rank=effective_rank,
            caller=_call,
            escalated_from_rank=escalated_from_rank,
        )
