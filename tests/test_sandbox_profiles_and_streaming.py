import json
from pathlib import Path

import httpx
import litellm
import pytest

from batuta.cli import main as cli_main
from batuta.gateway.model_registry import (
    ModelEndpointConfig,
    ModelRegistry,
    active_telemetry_context,
    estimate_call_cost_usd,
)
from batuta.gateway.proxy import ModelGatewayProxy
from batuta.governance.circuit_breaker import CircuitBreakerTrippedError, TicketCircuitBreaker
from batuta.governance.config import CircuitBreakerConfig
from batuta.sandbox.profiles import build_sandbox_image
from batuta.telemetry.store import TelemetryStore


def test_sandbox_profiles_build_commands_and_cli_dry_run(capsys) -> None:
    res_poly = build_sandbox_image(profile="polyglot", dry_run=True)
    assert res_poly.exit_code == 0
    assert "PROFILE=polyglot" in res_poly.command
    assert "batuta-sandbox:polyglot" in res_poly.command

    res_rust = build_sandbox_image(profile="rust", dry_run=True)
    assert "PROFILE=rust" in res_rust.command
    assert "batuta-sandbox:rust" in res_rust.command

    assert cli_main(["sandbox", "build", "--profile", "node", "--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["event"] == "sandbox_build_complete"
    assert out["profile"] == "node"
    assert "PROFILE=node" in out["command"]


def test_dockerfile_sandbox_multiarch_checksummed_and_pinned(tmp_path: Path) -> None:
    repo_df = Path("docker/Dockerfile.sandbox").read_text(encoding="utf-8")
    bundled_df = Path("src/batuta/defaults/Dockerfile.sandbox").read_text(encoding="utf-8")
    assert repo_df == bundled_df

    for marker in (
        "ARG TARGETARCH",
        "arm64)",
        "amd64)",
        "checksums.txt",
        "sha256sum -c",
        "aider-chat==",
        "ruff==",
        "mypy==",
        "pytest==",
        "semgrep==",
        "typescript@",
        "eslint@",
        "rust-clippy",
    ):
        assert marker in repo_df
    assert "cargo rustc clippy" not in repo_df

    # Bundled fallback build context also succeeds in dry-run mode
    fallback_res = build_sandbox_image(profile="python", docker_dir=tmp_path, dry_run=True)
    assert fallback_res.exit_code == 0
    assert "PROFILE=python" in fallback_res.command


def test_dynamic_litellm_model_cost_lookup_and_local_zero(monkeypatch) -> None:
    monkeypatch.setattr(
        litellm,
        "model_cost",
        {
            "openai/gpt-4o": {
                "input_cost_per_token": 0.000005,
                "output_cost_per_token": 0.000015,
            }
        },
        raising=False,
    )
    ep = ModelEndpointConfig(provider="openai", model="gpt-4o", api_key_env="OPENAI_API_KEY")
    cost = estimate_call_cost_usd(ep, rank=3, prompt_tokens=1000, completion_tokens=500)
    assert pytest.approx(cost, rel=1e-6) == 0.005 + 0.0075

    local_ep = ModelEndpointConfig(
        provider="openai_compatible",
        model="qwen2.5-coder-7b",
        base_url="http://localhost:11434/v1",
    )
    assert (
        estimate_call_cost_usd(local_ep, rank=1, prompt_tokens=5000, completion_tokens=5000) == 0.0
    )


@pytest.mark.asyncio
async def test_proxy_sse_streaming_accounts_exact_tokens_and_trips_circuit_breaker(
    tmp_path: Path, monkeypatch
) -> None:
    registry = ModelRegistry("config/models.yaml")
    telemetry = TelemetryStore(tmp_path / "tel.db")
    breaker = TicketCircuitBreaker(
        CircuitBreakerConfig(max_tokens_per_ticket=100, max_cost_usd_per_ticket=5.0),
        telemetry,
    )
    registry.attach_telemetry(telemetry, breaker)

    async def _fake_acompletion(**kwargs):
        assert kwargs.get("stream") is True

        async def _gen():
            yield {
                "id": "chatcmpl-stream-1",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"content": "Hello "}, "finish_reason": None}],
            }
            yield {
                "id": "chatcmpl-stream-1",
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {"content": "world!"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 80, "completion_tokens": 45},
            }

        return _gen()

    monkeypatch.setattr(litellm, "acompletion", _fake_acompletion)

    async with ModelGatewayProxy(registry, socket_dir=None, tcp_port=0) as proxy:
        assert proxy.bound_tcp_port is not None
        token = proxy.set_session_routing(
            "sess-stream",
            rank=1,
            agent_name="implementer_coder",
            ticket_id="STREAM-1",
            thread_id="batuta-STREAM-1",
        )
        with active_telemetry_context(
            ticket_id="STREAM-1", thread_id="batuta-STREAM-1", phase="IMPLEMENT"
        ):
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{proxy.bound_tcp_port}"
            ) as client:
                resp = await client.post(
                    "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {token}"},
                    json={
                        "model": "qwen2.5-coder-7b",
                        "messages": [{"role": "user", "content": "Say hi"}],
                        "stream": True,
                    },
                )
                assert resp.status_code == 200
                assert "Hello " in resp.text
                assert "world!" in resp.text
                assert "data: [DONE]" in resp.text

    usage = telemetry.get_ticket_usage("STREAM-1")
    assert usage.total_tokens == 125

    with pytest.raises(CircuitBreakerTrippedError):
        breaker.check_before_step("STREAM-1")


def test_version_flag_podman_runtime_fallback_and_postgres_extra_hint(monkeypatch, capsys) -> None:
    import importlib

    from batuta import __version__
    from batuta.sandbox.manager import resolve_container_runtime_binary
    from batuta.storage import create_backlog_store

    # 1. batuta --version exits cleanly with version string
    with pytest.raises(SystemExit) as exc_info:
        cli_main(["--version"])
    assert exc_info.value.code == 0
    assert f"batuta {__version__}" in capsys.readouterr().out

    # 2. Podman fallback when docker is absent from PATH
    monkeypatch.setattr(
        "shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None
    )
    assert resolve_container_runtime_binary() == "podman"
    res = build_sandbox_image(profile="python", dry_run=True)
    assert res.command[0] == "podman"

    # 3. Clear actionable error when BATUTA_POSTGRES_DSN is set without optional [postgres] extra
    real_import = importlib.import_module

    def _missing_pg(name: str, package=None):
        if name == "batuta.storage.postgres_backends":
            raise ModuleNotFoundError("No module named 'psycopg'")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _missing_pg)
    with pytest.raises(RuntimeError, match=r"batuta\[postgres\]"):
        create_backlog_store(postgres_dsn="postgresql://user:pass@localhost/batuta")
