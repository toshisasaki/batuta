from types import SimpleNamespace

import httpx
import pytest

from batuta.gateway.model_registry import ModelRegistry
from batuta.gateway.proxy import ModelGatewayProxy


def test_litellm_provider_normalization_and_missing_key_failover(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")

    registry = ModelRegistry("config/models.yaml")

    # Verify parameter normalization across providers
    r1_candidates = registry.get_candidates(1)
    p_local = registry.format_litellm_params(r1_candidates[0])
    assert p_local["model"] == "openai/qwen2.5-coder-7b"
    assert p_local["api_base"] == "http://localhost:11434/v1"

    p_google = registry.format_litellm_params(r1_candidates[1])
    assert p_google["model"] == "gemini/gemini-2.5-flash-lite"
    assert p_google["api_key"] == "test-gemini-key"

    # Rank 3 primary is openai/gpt-4o (missing OPENAI_API_KEY -> fails over to anthropic fallback)
    captured_models = []

    def fake_completion(**kwargs):
        captured_models.append(kwargs["model"])
        return SimpleNamespace(
            id="cmpl-1",
            model=kwargs["model"],
            choices=[
                SimpleNamespace(
                    index=0,
                    message=SimpleNamespace(role="assistant", content="ok"),
                    finish_reason="stop",
                )
            ],
            usage={"total_tokens": 10},
        )

    monkeypatch.setattr("litellm.completion", fake_completion)
    resp, meta = registry.chat_completion(
        requested_rank=3,
        messages=[{"role": "user", "content": "hi"}],
    )
    assert resp["choices"][0]["message"]["content"] == "ok"
    assert meta.resolved_provider == "anthropic"
    assert meta.fallback_index == 1
    assert captured_models == ["anthropic/claude-3-5-sonnet-20241022"]


def test_agent_overrides_clamping():
    registry = ModelRegistry("config/models.yaml")
    assert registry.resolve_rank_for_agent(1, "security_auditor") == 3
    assert registry.resolve_rank_for_agent(99, "implementer_coder") == 4
    assert registry.resolve_rank_for_agent(1, "implementer_coder") == 2
    assert registry.resolve_rank_for_agent(1, "unknown_agent") == 1


@pytest.mark.asyncio
async def test_sandbox_proxy_bridge_uds_and_token_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    registry = ModelRegistry("config/models.yaml")

    async def fake_acompletion(**kwargs):
        return {
            "id": "chatcmpl-proxy-1",
            "object": "chat.completion",
            "model": kwargs["model"],
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "patched"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"total_tokens": 12},
        }

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    async with ModelGatewayProxy(registry, socket_dir=tmp_path) as proxy:
        transport = httpx.AsyncHTTPTransport(uds=str(proxy.socket_path))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            unauth_resp = await client.post(
                "/v1/chat/completions",
                json={"messages": [{"role": "user", "content": "hi"}]},
            )
            assert unauth_resp.status_code == 401

            token = proxy.set_session_routing(
                session_id="sb-test-1",
                rank=2,
                escalated_from_rank=1,
            )
            auth_resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"},
                json={"messages": [{"role": "user", "content": "apply fix"}]},
            )
            assert auth_resp.status_code == 200
            body = auth_resp.json()
            assert body["choices"][0]["message"]["content"] == "patched"

            meta = proxy.get_last_routing_metadata("sb-test-1")
            assert meta is not None
            assert meta.resolved_rank == 2
            assert meta.escalated_from_rank == 1

            # Verify SSE streaming response mode (used by Aider)
            sse_resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"},
                json={"messages": [{"role": "user", "content": "stream fix"}], "stream": True},
            )
            assert sse_resp.status_code == 200
            assert "text/event-stream" in sse_resp.headers.get("content-type", "")
            assert "data: [DONE]" in sse_resp.text


@pytest.mark.asyncio
async def test_horizontal_failover_on_http_429_and_tcp_proxy(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic")
    registry = ModelRegistry("config/models.yaml")

    class RateLimitErr(RuntimeError):
        status_code = 429

    calls = []

    async def flaky_acompletion(**kwargs):
        calls.append(kwargs["model"])
        if kwargs["model"] == "openai/gpt-4o":
            raise RateLimitErr("HTTP 429 rate limit exceeded")
        return {
            "id": "chatcmpl-fallback-429",
            "object": "chat.completion",
            "model": kwargs["model"],
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "fallback-ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"total_tokens": 5},
        }

    monkeypatch.setattr("litellm.acompletion", flaky_acompletion)

    async with ModelGatewayProxy(registry, socket_dir=None, tcp_port=0) as proxy:
        assert proxy.bound_tcp_port is not None
        token = proxy.set_session_routing(session_id="sb-tcp", rank=3)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{proxy.bound_tcp_port}") as client:
            resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"},
                json={"messages": [{"role": "user", "content": "hi"}]},
            )
            assert resp.status_code == 200
            assert resp.json()["choices"][0]["message"]["content"] == "fallback-ok"
            meta = proxy.get_last_routing_metadata("sb-tcp")
            assert meta is not None
            assert meta.fallback_index == 1
            assert meta.resolved_provider == "anthropic"
            assert calls == ["openai/gpt-4o", "anthropic/claude-3-5-sonnet-20241022"]


@pytest.mark.asyncio
async def test_coding_harness_wires_ticket_telemetry_and_circuit_breaker_through_proxy(
    tmp_path, monkeypatch
):
    from batuta.governance.circuit_breaker import TicketCircuitBreaker
    from batuta.governance.config import CircuitBreakerConfig
    from batuta.sandbox.manager import CommandResult, SandboxManager
    from batuta.telemetry.store import TelemetryStore
    from batuta.workers.coding_harness import HeadlessCodingHarness

    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    registry = ModelRegistry("config/models.yaml")
    telemetry = TelemetryStore(tmp_path / "tel.db")
    breaker = TicketCircuitBreaker(
        CircuitBreakerConfig(max_tokens_per_ticket=50, max_cost_usd_per_ticket=5.0),
        telemetry,
    )
    registry.attach_telemetry(telemetry, breaker)

    async def fake_acompletion(**kwargs):
        return {
            "id": "chatcmpl-metered-1",
            "object": "chat.completion",
            "model": kwargs["model"],
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 30, "completion_tokens": 30, "total_tokens": 60},
        }

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    async with ModelGatewayProxy(registry, socket_dir=None, tcp_port=0) as proxy:
        mgr = SandboxManager("config/sandbox.yaml", dry_run=True)
        session = mgr.provision("MET-1", str(tmp_path), "batuta/MET-1", driver="arapuca_process")
        captured_env: dict[str, str] = {}

        def fake_exec(session_id: str, cmd: list[str], env=None, timeout_seconds=None):
            del session_id, timeout_seconds
            if env:
                captured_env.update(env)
            return CommandResult(command=cmd, exit_code=0, stdout="ok", stderr="")

        monkeypatch.setattr(mgr, "exec_in_sandbox", fake_exec)

        harness = HeadlessCodingHarness()
        harness.execute_patch(
            ticket_id="MET-1",
            title="Metered patch",
            description="Patch app.py",
            target_files=["app.py"],
            current_rank=2,
            attempt_number=1,
            sandbox_manager=mgr,
            session_id=session.sandbox_id,
            model_registry=registry,
            proxy=proxy,
            thread_id="batuta-MET-1",
        )

        assert "OPENAI_API_KEY" in captured_env
        assert "OPENAI_API_BASE" in captured_env

        base_url = captured_env["OPENAI_API_BASE"].removesuffix("/v1")
        token = captured_env["OPENAI_API_KEY"]
        async with httpx.AsyncClient(base_url=base_url) as client:
            # First call succeeds (paid completion is not discarded) and records 60 tokens (> limit 50)
            resp1 = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"},
                json={"messages": [{"role": "user", "content": "patch"}]},
            )
            assert resp1.status_code == 200
            assert resp1.json()["choices"][0]["message"]["content"] == "ok"

            # Subsequent call is blocked pre-call by the circuit breaker
            resp2 = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"},
                json={"messages": [{"role": "user", "content": "patch again"}]},
            )
            assert resp2.status_code == 502
            assert "Circuit breaker tripped" in resp2.text

        usage = telemetry.get_ticket_usage("MET-1")
        assert usage.total_tokens == 60
        assert usage.span_count == 1


@pytest.mark.asyncio
async def test_proxy_revokes_previous_token_on_rotation_and_handles_null_temperature(
    monkeypatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini")
    registry = ModelRegistry("config/models.yaml")

    async def fake_acompletion(**kwargs):
        return {
            "id": "chatcmpl-rot-1",
            "object": "chat.completion",
            "model": kwargs["model"],
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"total_tokens": 5},
        }

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    async with ModelGatewayProxy(registry, socket_dir=None, tcp_port=0) as proxy:
        assert proxy.bound_tcp_port is not None
        tok1 = proxy.set_session_routing("sess-rot", rank=2, token="tok-first")
        tok2 = proxy.set_session_routing("sess-rot", rank=2, token="tok-second")
        assert tok1 == "tok-first" and tok2 == "tok-second"

        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{proxy.bound_tcp_port}") as client:
            # Rotated-out token is immediately rejected
            r_old = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {tok1}"},
                json={"messages": [{"role": "user", "content": "hi"}]},
            )
            assert r_old.status_code == 401

            # Active token with temperature=null succeeds; malformed JSON returns 400
            r_new = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {tok2}"},
                json={"messages": [{"role": "user", "content": "hi"}], "temperature": None},
            )
            assert r_new.status_code == 200

            r_bad = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {tok2}", "Content-Type": "application/json"},
                content=b"{bad-json",
            )
            assert r_bad.status_code == 400


@pytest.mark.asyncio
async def test_proxy_forwards_tools_tool_choice_and_stream_tool_calls(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")
    registry = ModelRegistry("src/batuta/defaults/models.yaml")

    captured_calls: list[dict] = []

    async def fake_acompletion(**kwargs):
        captured_calls.append(dict(kwargs))
        if kwargs.get("stream"):

            async def _gen():
                yield {
                    "id": "chatcmpl-tool-stream",
                    "object": "chat.completion.chunk",
                    "model": kwargs["model"],
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "read_file",
                                            "arguments": '{"path":"a.py"}',
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                }

            return _gen()

        return {
            "id": "chatcmpl-tool-1",
            "object": "chat.completion",
            "model": kwargs["model"],
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "read_file", "arguments": '{"path":"a.py"}'},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
        }

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    tool_defs = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
            },
        }
    ]

    async with ModelGatewayProxy(registry, socket_dir=None, tcp_port=0) as proxy:
        token = proxy.set_session_routing(session_id="sb-tools", rank=3)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{proxy.bound_tcp_port}") as client:
            # 1. Non-streaming tool call passthrough
            resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "messages": [{"role": "user", "content": "read a.py"}],
                    "tools": tool_defs,
                    "tool_choice": "auto",
                    "parallel_tool_calls": False,
                    "max_tokens": 512,
                },
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "read_file"
            assert captured_calls[0]["tools"] == tool_defs
            assert captured_calls[0]["tool_choice"] == "auto"
            assert captured_calls[0]["parallel_tool_calls"] is False
            assert captured_calls[0]["max_tokens"] == 512

            # 2. Streaming tool call delta passthrough
            stream_resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "messages": [{"role": "user", "content": "read a.py"}],
                    "tools": tool_defs,
                    "tool_choice": {"type": "function", "function": {"name": "read_file"}},
                    "stream": True,
                },
            )
            assert stream_resp.status_code == 200
            assert "read_file" in stream_resp.text
            assert "data: [DONE]" in stream_resp.text
            assert captured_calls[1]["tools"] == tool_defs
            assert captured_calls[1]["tool_choice"] == {
                "type": "function",
                "function": {"name": "read_file"},
            }

            # 3. Invalid tools type rejected with 400
            bad = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"},
                json={"messages": [{"role": "user", "content": "hi"}], "tools": "not-a-list"},
            )
            assert bad.status_code == 400
