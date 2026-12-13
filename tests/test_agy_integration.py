import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from batuta.cli import _cmd_serve, _load_model_registry, _resolve_worker_mode, build_parser
from batuta.cli_diagnostics import (
    format_config_show_text,
    run_config_show,
    run_doctor,
    run_interactive_init,
)
from batuta.deliberation.group_chat import BatutaGroupChatOrchestrator
from batuta.deliberation.peer_review import PostImplementationPeerReviewer
from batuta.deliberation.schemas import (
    FileModificationPlan,
    ImplementationSpec,
    TestCaseSpec,
    TestPlan,
)
from batuta.gateway.agy_runner import (
    AgyCliError,
    AgyCliRunner,
    AgyComplianceError,
    AgyRuntimeConfig,
    AgyTurnResult,
    build_agy_command,
    build_deliverable_json_schema,
    build_local_agy_tiers,
    build_subagent_prompt,
    check_agy_health,
    parse_agy_json_output,
    validate_agy_single_user_deployment,
)
from batuta.gateway.model_registry import (
    ModelBindingMetadata,
    ModelRegistry,
    active_telemetry_context,
    estimate_call_cost_usd,
)
from batuta.gateway.proxy import ModelGatewayProxy
from batuta.gateway.structured_json import invoke_structured_json
from batuta.governance.circuit_breaker import CircuitBreakerTrippedError, TicketCircuitBreaker
from batuta.governance.config import CircuitBreakerConfig
from batuta.knowledge.curator_agent import RetrospectiveCuratorAgent
from batuta.knowledge.store import KnowledgeStore
from batuta.sandbox.manager import SandboxManager
from batuta.scanner.analyzer import ScannerAnalyzerAgent
from batuta.scanner.schemas import RawStaticFinding
from batuta.telemetry.store import TelemetryStore
from batuta.triage.router import TriageRouterAgent
from batuta.triage.schemas import IncomingWorkItem
from batuta.workers.adapters import (
    AgyWorkerAdapter,
    resolve_coding_worker_adapter,
)
from batuta.workers.coding_harness import HeadlessCodingHarness


def _agy_json_stdout(
    response_text: str,
    *,
    status: str = "SUCCESS",
    input_tokens: int = 120,
    output_tokens: int = 45,
    structured_output: dict[str, Any] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "conversation_id": "conv-test-123",
        "status": status,
        "response": response_text,
        "duration_seconds": 1.25,
        "num_turns": 1,
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "thinking_tokens": 10,
            "cache_read_tokens": 0,
            "total_tokens": input_tokens + output_tokens,
        },
    }
    if structured_output is not None:
        payload["structured_output"] = structured_output
    return json.dumps(payload)


def _write_local_agy_models_yaml(
    path: Path,
    *,
    log_dir: Path,
    permission_mode: str = "accept-edits",
    max_retries: int = 1,
) -> Path:
    cfg = {
        "escalation_policy": {
            "max_rank": 4,
            "step_up_on_failure": True,
            "request_timeout_seconds": 90,
        },
        "tiers": build_local_agy_tiers(),
        "agent_overrides": {
            "security_auditor": {"min_rank": 3, "max_rank": 4},
            "implementer_coder": {"min_rank": 2, "max_rank": 4},
            "lead_architect": {"min_rank": 3, "max_rank": 4},
            "qa_strategist": {"min_rank": 3, "max_rank": 4},
            "triage_router": {"min_rank": 1, "max_rank": 4},
            "scanner_analyzer": {"min_rank": 1, "max_rank": 4},
            "knowledge_curator": {"min_rank": 1, "max_rank": 4},
        },
        "embeddings": {"provider": "hash", "model": "text-embedding-3-small", "dimensions": 256},
        "agy": {
            "binary": "agy",
            "planning_timeout_seconds": 120,
            "coding_timeout_seconds": 300,
            "kill_grace_seconds": 5,
            "max_retries": max_retries,
            "retry_backoff_seconds": 0.0,
            "max_concurrent_calls": 1,
            "cooldown_seconds": 0.0,
            "max_internal_subagents": 3,
            "permission_mode": permission_mode,
            "use_sandbox": True,
            "use_json_schema": True,
            "log_dir": str(log_dir),
        },
    }
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return path


def _init_git_repo(repo_dir: Path, files: dict[str, str]) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@batuta.dev"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Batuta Test"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    for rel, content in files.items():
        p = repo_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)


def test_build_local_agy_tiers_uses_distinct_models_and_efforts():
    tiers = build_local_agy_tiers()
    assert len(tiers) == 4
    primaries = [(t["rank"], t["primary"]["model"], t["primary"]["effort"]) for t in tiers]
    assert primaries == [
        (1, "gemini-4-carbon-low", "low"),
        (2, "gemini-4-carbon-high", "medium"),
        (3, "gemini-4-neon-high", "high"),
        (4, "gemini-4-neon-xhigh", "xhigh"),
    ]
    assert all(t["primary"]["provider"] == "agy_cli" for t in tiers)
    assert all(t["fallbacks"][-1]["model"] == "default" for t in tiers)

    overridden = build_local_agy_tiers(model_override="claude-sonnet-5-5-high")
    assert [t["primary"]["model"] for t in overridden] == ["claude-sonnet-5-5-high"] * 4
    assert [t["primary"]["effort"] for t in overridden] == ["low", "medium", "high", "xhigh"]


def test_build_agy_command_flags_plan_mode_schema_agent_and_coding_modes(tmp_path: Path):
    log_path = tmp_path / "run.agy.log"
    schema_path = tmp_path / "spec.schema.json"

    # Read-only planning/review subagent uses --mode plan, --sandbox, --json-schema, --agent
    plan_cmd = build_agy_command(
        log_file=log_path,
        timeout_seconds=120,
        model="gemini-4-neon-high",
        effort="high",
        allow_edits=False,
        use_sandbox=True,
        agent="architect-custom",
        json_schema_path=schema_path,
    )
    assert plan_cmd[0] == "agy"
    assert "--input-format" in plan_cmd and "text" in plan_cmd
    assert "--output-format" in plan_cmd and "json" in plan_cmd
    # --disable-slash-commands must NOT be paired with --mode plan (agy warns it disables plan mode)
    assert "--disable-slash-commands" not in plan_cmd
    assert "--print-timeout" in plan_cmd and "120s" in plan_cmd
    assert "--model" in plan_cmd and "gemini-4-neon-high" in plan_cmd
    assert "--effort" in plan_cmd and "high" in plan_cmd
    assert "--agent" in plan_cmd and "architect-custom" in plan_cmd
    assert "--json-schema" in plan_cmd and str(schema_path) in plan_cmd
    assert "--mode" in plan_cmd and plan_cmd[plan_cmd.index("--mode") + 1] == "plan"
    assert "--sandbox" in plan_cmd
    assert "--settings" in plan_cmd
    assert json.loads(plan_cmd[plan_cmd.index("--settings") + 1]) == {
        "toolPermission": "proceed-in-sandbox"
    }
    assert "--dangerously-skip-permissions" not in plan_cmd

    # "default" model omits --model so agy uses its configured default
    default_cmd = build_agy_command(
        log_file=log_path,
        timeout_seconds=180,
        model="default",
        effort="medium",
        allow_edits=True,
        permission_mode="accept-edits",
        use_sandbox=True,
    )
    assert "--model" not in default_cmd
    assert "--disable-slash-commands" in default_cmd
    assert (
        "--mode" in default_cmd and default_cmd[default_cmd.index("--mode") + 1] == "accept-edits"
    )
    assert "--sandbox" in default_cmd
    assert "--settings" in default_cmd
    assert "--dangerously-skip-permissions" not in default_cmd

    # Opt-in VM mode passes --dangerously-skip-permissions without --mode
    vm_cmd = build_agy_command(
        log_file=log_path,
        timeout_seconds=600,
        model="gemini-4-neon-high",
        effort="high",
        allow_edits=True,
        permission_mode="dangerously-skip-permissions",
        use_sandbox=True,
    )
    assert "--dangerously-skip-permissions" in vm_cmd
    assert "--mode" not in vm_cmd
    assert "--settings" not in vm_cmd


def test_subagent_prompt_deliverable_schema_and_parse_json_output():
    prompt = build_subagent_prompt(
        role_instructions="Act as Lead Architect.",
        task_brief="Design safe None handling for app.py.",
        max_internal_subagents=3,
    )
    assert "--mode plan" in prompt
    assert "inspect files, symbols, tests, and diffs directly in the workspace" in prompt.lower()
    assert "Do NOT execute shell commands" not in prompt
    assert "Act as Lead Architect." in prompt
    assert "Design safe None handling for app.py." in prompt

    # Deliverable JSON schema strips host-injected model_routing AND orphaned $defs
    schema = build_deliverable_json_schema(ImplementationSpec)
    assert "model_routing" not in schema.get("properties", {})
    assert "model_routing" not in schema.get("required", [])
    assert "ModelBindingMetadata" not in schema.get("$defs", {})
    assert "FileModificationPlan" in schema.get("$defs", {})
    assert "architectural_summary" in schema.get("properties", {})

    # Parses both structured_output and response text
    raw, text, struct, usage = parse_agy_json_output(
        _agy_json_stdout('{"ok": true}', structured_output={"ok": True})
    )
    assert raw["conversation_id"] == "conv-test-123"
    assert text == '{"ok": true}'
    assert struct == {"ok": True}
    assert usage == {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165}

    # Structured output alone populates response_text as well
    _, text2, struct2, _ = parse_agy_json_output(
        _agy_json_stdout("", structured_output={"verdict": "APPROVED"})
    )
    assert struct2 == {"verdict": "APPROVED"}
    assert json.loads(text2) == {"verdict": "APPROVED"}

    with pytest.raises(AgyCliError) as empty_exc:
        parse_agy_json_output("   ")
    assert empty_exc.value.error_kind == "empty_stdout"

    with pytest.raises(AgyCliError) as bad_json_exc:
        parse_agy_json_output("not-json")
    assert bad_json_exc.value.error_kind == "invalid_json"

    with pytest.raises(AgyCliError) as err_status_exc:
        parse_agy_json_output(_agy_json_stdout("failed", status="FAILED"))
    assert err_status_exc.value.error_kind == "cli_error"


def test_agy_runner_has_no_raw_chat_completion_and_requires_real_workspace(tmp_path: Path):
    runner = AgyCliRunner(AgyRuntimeConfig(log_dir=str(tmp_path / "logs"), max_retries=0))
    # Section 6(b) compliance: raw OpenAI chat_completion shim must not exist
    assert not hasattr(runner, "chat_completion")
    assert not hasattr(runner, "achat_completion")

    missing_dir = tmp_path / "does-not-exist"
    with pytest.raises(AgyCliError) as exc_info:
        runner.run_subagent_task(
            workspace_path=missing_dir,
            role_instructions="Review code",
            task_brief="Inspect app.py",
            agent_name="security_auditor",
        )
    assert exc_info.value.error_kind == "invalid_workspace"

    # Legacy config key reasoning_timeout_seconds still maps to planning_timeout_seconds
    legacy_cfg = AgyRuntimeConfig(reasoning_timeout_seconds=240)  # type: ignore[call-arg]
    assert legacy_cfg.planning_timeout_seconds == 240


def test_agy_runner_timeout_kills_process_group_and_retries(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/agy" if b == "agy" else None)

    killed_pids: list[int] = []
    monkeypatch.setattr(
        "batuta.gateway.agy_runner._kill_process_group_sync",
        lambda proc: killed_pids.append(proc.pid),
    )

    attempts = {"count": 0}
    seen_logs: list[str] = []

    class FakePopen:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            attempts["count"] += 1
            self.pid = 42000 + attempts["count"]
            self.returncode = 0
            self._cmd = cmd
            log_idx = cmd.index("--log-file") + 1
            seen_logs.append(cmd[log_idx])

        def communicate(self, input: str | None = None, timeout: float | None = None):
            if attempts["count"] == 1:
                raise subprocess.TimeoutExpired(self._cmd, timeout or 1)
            return _agy_json_stdout("recovered"), ""

    monkeypatch.setattr("subprocess.Popen", FakePopen)

    runner = AgyCliRunner(
        AgyRuntimeConfig(
            planning_timeout_seconds=10,
            kill_grace_seconds=2,
            max_retries=2,
            retry_backoff_seconds=0.0,
            cooldown_seconds=0.0,
            log_dir=str(tmp_path / "logs"),
        )
    )
    res = runner.run_turn(prompt="- hello", cwd=tmp_path, label="timeout-test")
    assert res.response_text == "recovered"
    assert attempts["count"] == 2
    assert killed_pids == [42001]
    assert len(set(seen_logs)) == 2


def test_agy_runner_fail_fast_on_auth_and_break_on_repeated_error(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/agy" if b == "agy" else None)

    auth_attempts = {"count": 0}

    class AuthFailPopen:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            auth_attempts["count"] += 1
            self.pid = 50001
            self.returncode = 1

        def communicate(self, input: str | None = None, timeout: float | None = None):
            return "", "Error: not authenticated. Please sign in."

    monkeypatch.setattr("subprocess.Popen", AuthFailPopen)
    runner = AgyCliRunner(
        AgyRuntimeConfig(
            max_retries=3,
            retry_backoff_seconds=0.0,
            cooldown_seconds=0.0,
            log_dir=str(tmp_path / "logs"),
        )
    )
    with pytest.raises(AgyCliError) as exc_info:
        runner.run_turn(prompt="hi", cwd=tmp_path)
    assert exc_info.value.error_kind == "auth_expired"
    assert auth_attempts["count"] == 1

    rep_attempts = {"count": 0}

    class RepeatFailPopen:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            rep_attempts["count"] += 1
            self.pid = 50010 + rep_attempts["count"]
            self.returncode = 1

        def communicate(self, input: str | None = None, timeout: float | None = None):
            return "", "transient backend failure xyz"

    monkeypatch.setattr("subprocess.Popen", RepeatFailPopen)
    runner2 = AgyCliRunner(
        AgyRuntimeConfig(
            max_retries=4,
            retry_backoff_seconds=0.0,
            cooldown_seconds=0.0,
            log_dir=str(tmp_path / "logs"),
        )
    )
    with pytest.raises(AgyCliError):
        runner2.run_turn(prompt="hi", cwd=tmp_path)
    assert rep_attempts["count"] == 2


def test_agy_runner_concurrency_semaphore(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/agy" if b == "agy" else None)

    active = {"now": 0, "peak": 0}
    lock = threading.Lock()

    class SlowPopen:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            self.pid = 60001
            self.returncode = 0

        def communicate(self, input: str | None = None, timeout: float | None = None):
            with lock:
                active["now"] += 1
                active["peak"] = max(active["peak"], active["now"])
            time.sleep(0.05)
            with lock:
                active["now"] -= 1
            return _agy_json_stdout("ok"), ""

    monkeypatch.setattr("subprocess.Popen", SlowPopen)
    runner = AgyCliRunner(
        AgyRuntimeConfig(
            max_concurrent_calls=2,
            max_retries=0,
            cooldown_seconds=0.0,
            log_dir=str(tmp_path / "logs"),
        )
    )

    errors: list[Exception] = []

    def _worker(i: int) -> None:
        try:
            runner.run_turn(prompt=f"job-{i}", cwd=tmp_path, label=f"job-{i}")
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert active["peak"] <= 2


@pytest.mark.asyncio
async def test_model_registry_subagent_failover_telemetry_and_raw_completion_refusals(
    tmp_path: Path, monkeypatch
):
    models_path = _write_local_agy_models_yaml(
        tmp_path / "models.yaml", log_dir=tmp_path / "agy-logs", max_retries=0
    )
    registry = ModelRegistry(models_path)
    assert registry.uses_agy_cli_only is True
    assert estimate_call_cost_usd(registry.get_candidates(3)[0], 3, 5000, 1000) == 0.0

    telemetry = TelemetryStore(tmp_path / "tel.db")
    breaker = TicketCircuitBreaker(
        CircuitBreakerConfig(max_tokens_per_ticket=500, max_cost_usd_per_ticket=1.0),
        telemetry,
    )
    registry.attach_telemetry(telemetry, breaker)

    # Section 6(b) guardrail: raw chat_completion & achat_completion MUST refuse agy_cli
    with pytest.raises(ValueError, match="Refusing to invoke local agy_cli"):
        registry.chat_completion(
            requested_rank=3,
            messages=[{"role": "user", "content": "hi"}],
            agent_name="lead_architect",
        )
    with pytest.raises(ValueError, match="Refusing to invoke local agy_cli"):
        await registry.achat_completion(
            requested_rank=3,
            messages=[{"role": "user", "content": "hi"}],
            agent_name="lead_architect",
        )

    # Workspace-aware subagent invocation with failover & telemetry
    calls: list[tuple[str | None, str | None, Path]] = []

    def fake_run_subagent_task(**kwargs: Any) -> AgyTurnResult:
        calls.append((kwargs.get("model"), kwargs.get("effort"), Path(kwargs["workspace_path"])))
        if kwargs.get("model") == "gemini-4-neon-high":
            raise AgyCliError("unknown model", error_kind="invalid_model", returncode=1)
        return AgyTurnResult(
            returncode=0,
            response_text='{"ok": true}',
            structured_output={"ok": True},
            usage={"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
            status="SUCCESS",
        )

    monkeypatch.setattr(registry.agy_runner, "run_subagent_task", fake_run_subagent_task)

    ws = tmp_path / "repo"
    ws.mkdir()
    with active_telemetry_context(ticket_id="AGY-1", thread_id="batuta-AGY-1", phase="DEBATE"):
        turn_res, meta = registry.invoke_agy_subagent(
            requested_rank=3,
            workspace_path=ws,
            role_instructions="Act as Lead Architect",
            task_brief="Review architecture in repo",
            agent_name="lead_architect",
        )
    assert turn_res.structured_output == {"ok": True}
    assert meta.resolved_provider == "agy_cli"
    assert meta.resolved_model == "claude-sonnet-5-5-high"
    assert meta.fallback_index == 1
    assert calls == [
        ("gemini-4-neon-high", "high", ws),
        ("claude-sonnet-5-5-high", "high", ws),
    ]
    usage = telemetry.get_ticket_usage("AGY-1")
    assert usage.total_tokens == 150
    assert usage.total_cost_usd == 0.0

    # Section 6(b) guardrail: ModelGatewayProxy MUST refuse to proxy agy_cli
    async with ModelGatewayProxy(registry, socket_dir=None, tcp_port=0) as proxy:
        assert proxy.bound_tcp_port is not None
        token = proxy.set_session_routing("sess-agy", rank=2)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{proxy.bound_tcp_port}") as client:
            models_resp = await client.get(
                "/v1/models", headers={"Authorization": f"Bearer {token}"}
            )
            assert models_resp.status_code == 200
            assert models_resp.json()["data"] == []

            chat_resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"},
                json={"messages": [{"role": "user", "content": "hi"}]},
            )
            assert chat_resp.status_code == 400
            assert "Refusing to proxy local agy_cli" in chat_resp.text
            assert "native_patch" not in chat_resp.text

            stream_resp = await client.post(
                "/v1/chat/completions",
                headers={"Authorization": f"Bearer {token}"},
                json={"messages": [{"role": "user", "content": "hi"}], "stream": True},
            )
            assert stream_resp.status_code == 400


def test_planning_review_scan_use_workspace_subagents_and_triage_curator_stay_deterministic(
    tmp_path: Path, monkeypatch
):
    models_path = _write_local_agy_models_yaml(
        tmp_path / "models.yaml", log_dir=tmp_path / "agy-logs", max_retries=0
    )
    registry = ModelRegistry(models_path)

    repo = tmp_path / "repo"
    _init_git_repo(repo, {"app.py": "def fn(x):\n    return x + 1\n"})

    invoked_subagents: list[tuple[str, Path, bool]] = []

    def fake_run_subagent_task(**kwargs: Any) -> AgyTurnResult:
        agent = str(kwargs.get("agent_name") or "")
        ws = Path(kwargs["workspace_path"]).resolve()
        has_schema = isinstance(kwargs.get("json_schema"), dict)
        assert ws == repo.resolve()
        assert has_schema
        assert "model_routing" not in kwargs["json_schema"].get("properties", {})
        invoked_subagents.append((agent, ws, has_schema))

        if agent == "scanner_analyzer":
            data: dict[str, Any] = {
                "finding_id": "FIND-0001",
                "category": "BUG",
                "severity": "HIGH",
                "confidence_score": 0.92,
                "title": "Null dereference",
                "root_cause_analysis": "Missing guard",
                "reproduction_hypothesis": "Pass None",
                "affected_locations": [{"file_path": "app.py", "start_line": 1, "end_line": 2}],
                "suggested_fix_direction": "Add None check",
                "escalated_to_next_rank": False,
            }
        elif agent == "lead_architect":
            data = {
                "spec_id": "SPEC-1",
                "ticket_id": "T-1",
                "architectural_summary": "Add guard",
                "design_patterns_applied": ["Guard Clause"],
                "file_plans": [
                    {
                        "file_path": "app.py",
                        "action": "MODIFY",
                        "responsibilities": "Add guard",
                    }
                ],
                "step_by_step_instructions": ["Check None"],
                "modularity_and_complexity_notes": "Minimal",
                "breaking_change": False,
                "implementer_min_rank": 2,
                "consensus_status": "FINALIZED",
            }
        elif agent == "qa_strategist":
            brief = str(kwargs.get("task_brief") or "").lower()
            if "diff" in brief and "review" in brief:
                data = {
                    "ticket_id": "T-1",
                    "qa_sign_off": "APPROVED",
                    "review_notes": "Looks good",
                }
            else:
                data = {
                    "plan_id": "PLAN-1",
                    "ticket_id": "T-1",
                    "acceptance_criteria": ["Handles None"],
                    "test_cases": [
                        {
                            "test_name": "test_none",
                            "test_type": "UNIT",
                            "target_file": "tests/test_app.py",
                            "given_preconditions": "None input",
                            "when_action": "call fn(None)",
                            "then_expected_outcome": "returns 0",
                        }
                    ],
                    "required_commands": ["pytest -q"],
                    "minimum_coverage_expectations": "100%",
                    "qa_sign_off": "APPROVED",
                    "blocking_concerns": [],
                }
        elif agent == "security_auditor":
            data = {
                "audit_id": "AUD-1",
                "ticket_id": "T-1",
                "phase": "PRE_IMPLEMENTATION_DESIGN",
                "verdict": "APPROVED",
                "findings": [],
                "standards_compliance_notes": "Clean",
                "veto_reason": "",
            }
        else:
            raise AssertionError(f"Unexpected agy subagent invocation for {agent}")

        return AgyTurnResult(
            returncode=0,
            response_text=json.dumps(data),
            structured_output=data,
            usage={"prompt_tokens": 50, "completion_tokens": 30, "total_tokens": 80},
            status="SUCCESS",
        )

    monkeypatch.setattr(registry.agy_runner, "run_subagent_task", fake_run_subagent_task)

    # 1. Triage stays deterministic under agy_cli (never invokes agy as a raw classifier)
    triage = TriageRouterAgent(registry)
    decision = triage.triage(
        IncomingWorkItem(
            ticket_id="T-1",
            source="HUMAN_CLI",
            title="Fix None handling",
            description="Handle None safely",
            repo_url=str(repo),
            target_files=["app.py"],
            labels=["type:feature"],
        )
    )
    assert decision.track == "TRACK_A_FEATURE"
    assert decision.model_routing.resolved_provider == "agy_cli"
    assert invoked_subagents == []

    # 2. Knowledge Curator stays deterministic under agy_cli (never invokes agy as a text summarizer)
    kstore = KnowledgeStore(tmp_path / "knowledge")
    curator = RetrospectiveCuratorAgent(kstore, model_registry=registry)
    insight = curator._distill_failure_lesson("T-1", ["app.py"], ["TypeError on None"])
    assert insight.category == "FAILURE_LESSON"
    assert invoked_subagents == []

    # 3. Scanner delegates to workspace-aware agy subagent
    class FakeCollector:
        def collect_all(self, *args: Any, **kwargs: Any):
            return ["app.py"], [
                RawStaticFinding(
                    tool="ruff",
                    rule_id="B001",
                    file_path="app.py",
                    start_line=1,
                    end_line=2,
                    category="BUG",
                    severity="HIGH",
                    message="Potential None dereference",
                )
            ]

    scanner = ScannerAnalyzerAgent(registry, collector=FakeCollector())  # type: ignore[arg-type]
    scan_summary = scanner.scan_repository(repo)
    assert len(scan_summary.vetted_findings) == 1
    assert scan_summary.vetted_findings[0].model_routing.resolved_provider == "agy_cli"

    # 4. Planning / Deliberation (Lead Architect + QA + Security) runs in real repo workspace
    orchestrator = BatutaGroupChatOrchestrator(registry)
    delib = orchestrator.run_debate(
        ticket_id="T-1",
        title="Fix None handling",
        description="Handle None safely",
        target_files=["app.py"],
        repo_path=str(repo),
    )
    assert delib.converged is True
    assert delib.implementation_spec is not None
    assert delib.implementation_spec.model_routing.resolved_provider == "agy_cli"

    # 5. Post-Implementation Peer Review runs in real workspace
    reviewer = PostImplementationPeerReviewer(registry)
    routing_meta = ModelBindingMetadata(
        requested_rank=3,
        resolved_rank=3,
        max_configured_rank=4,
        resolved_provider="agy_cli",
        resolved_model="gemini-4-neon-high",
        fallback_index=0,
    )
    spec = ImplementationSpec(
        model_routing=routing_meta,
        spec_id="SPEC-1",
        ticket_id="T-1",
        architectural_summary="Add guard",
        file_plans=[
            FileModificationPlan(file_path="app.py", action="MODIFY", responsibilities="Guard")
        ],
        step_by_step_instructions=["Guard None"],
        modularity_and_complexity_notes="Simple",
        consensus_status="FINALIZED",
    )
    tplan = TestPlan(
        model_routing=routing_meta,
        plan_id="PLAN-1",
        ticket_id="T-1",
        acceptance_criteria=["Handles None"],
        test_cases=[
            TestCaseSpec(
                test_name="test_none",
                test_type="UNIT",
                target_file="tests/test_app.py",
                given_preconditions="None",
                when_action="call fn",
                then_expected_outcome="returns 0",
            )
        ],
        required_commands=["pytest -q"],
        minimum_coverage_expectations="100%",
        qa_sign_off="APPROVED",
    )
    (repo / "app.py").write_text(
        "def fn(x):\n    return 0 if x is None else x + 1\n", encoding="utf-8"
    )
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "test_app.py").write_text("def test_none(): assert True\n", encoding="utf-8")
    peer_res = reviewer.review_patch(
        ticket_id="T-1",
        workspace_path=str(repo),
        spec=spec,
        test_plan=tplan,
        patch_result={"modified_files": ["app.py"], "added_test_files": ["tests/test_app.py"]},
        verification_report={"overall_passed": True},
    )
    assert peer_res.approved is True

    invoked_roles = {role for role, _, _ in invoked_subagents}
    assert invoked_roles == {
        "scanner_analyzer",
        "lead_architect",
        "qa_strategist",
        "security_auditor",
    }

    # Missing workspace_path is rejected (never falls back to empty scratch dir)
    with pytest.raises(ValueError, match="Workspace directory is required"):
        invoke_structured_json(
            registry,
            requested_rank=3,
            agent_name="lead_architect",
            messages=[{"role": "user", "content": "plan without workspace"}],
            schema_cls=ImplementationSpec,
            workspace_path=None,
        )


def test_agy_worker_adapter_blocks_aider_and_native_patch_and_enforces_scope_and_telemetry(
    tmp_path: Path, monkeypatch
):
    auto_adapter = resolve_coding_worker_adapter("auto", primary_provider="agy_cli")
    assert isinstance(auto_adapter, AgyWorkerAdapter)

    models_path = _write_local_agy_models_yaml(
        tmp_path / "models.yaml", log_dir=tmp_path / "agy-logs", max_retries=0
    )
    registry = ModelRegistry(models_path)
    tel_store = TelemetryStore(tmp_path / "tel.db")
    breaker = TicketCircuitBreaker(
        CircuitBreakerConfig(max_tokens_per_ticket=100, max_cost_usd_per_ticket=1.0),
        tel_store,
    )
    registry.attach_telemetry(tel_store, breaker)

    repo = tmp_path / "ws"
    _init_git_repo(
        repo,
        {
            "app.py": "def add(a, b):\n    return a - b\n",
            "secret_other.py": "ORIGINAL = 1\n",
        },
    )

    captured_calls: list[dict[str, Any]] = []

    def fake_run_turn(**kwargs: Any):
        captured_calls.append(kwargs)
        cwd = Path(kwargs["cwd"])
        (cwd / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (cwd / "secret_other.py").write_text("TAMPERED = 2\n", encoding="utf-8")
        return AgyTurnResult(
            returncode=0,
            response_text="Updated app.py",
            usage={"prompt_tokens": 80, "completion_tokens": 40, "total_tokens": 120},
            status="SUCCESS",
        )

    monkeypatch.setattr(registry.agy_runner, "run_turn", fake_run_turn)

    mgr = SandboxManager("config/sandbox.yaml", dry_run=False)
    session = mgr.provision("AGY-CODE-1", str(repo), "batuta/AGY-CODE-1", driver="arapuca_process")
    harness = HeadlessCodingHarness()

    with active_telemetry_context(
        ticket_id="AGY-CODE-1", thread_id="batuta-AGY-CODE-1", phase="IMPLEMENT"
    ):
        result = harness.execute_patch(
            ticket_id="AGY-CODE-1",
            title="Fix add()",
            description="Change minus to plus",
            target_files=["app.py"],
            current_rank=2,
            attempt_number=1,
            sandbox_manager=mgr,
            session_id=session.sandbox_id,
            model_registry=registry,
            proxy=None,
        )

    assert result.worker_adapter == "agy"
    assert result.ready_for_verification is True
    assert result.modified_files == ["app.py"]
    assert result.model_routing.resolved_provider == "agy_cli"
    assert result.model_routing.resolved_model == "gemini-4-carbon-high"
    assert (repo / "secret_other.py").read_text(encoding="utf-8") == "ORIGINAL = 1\n"
    assert any("Reverted unauthorized edit" in item for item in result.spec_adherence_checklist)
    assert captured_calls[0]["allow_edits"] is True
    assert captured_calls[0]["permission_mode"] == "accept-edits"
    assert captured_calls[0]["effort"] == "medium"

    assert tel_store.get_ticket_usage("AGY-CODE-1").total_tokens == 120
    with (
        active_telemetry_context(
            ticket_id="AGY-CODE-1", thread_id="batuta-AGY-CODE-1", phase="IMPLEMENT"
        ),
        pytest.raises(CircuitBreakerTrippedError),
    ):
        harness.execute_patch(
            ticket_id="AGY-CODE-1",
            title="Second turn",
            description="Should trip breaker",
            target_files=["app.py"],
            current_rank=2,
            attempt_number=2,
            sandbox_manager=mgr,
            session_id=session.sandbox_id,
            model_registry=registry,
            proxy=None,
        )

    # Section 6(b) guardrail: BOTH aider AND native_patch are blocked when agy_cli is active
    for forbidden_worker in ("aider", "native_patch"):
        bad_harness = HeadlessCodingHarness(worker_mode=forbidden_worker)
        with pytest.raises(RuntimeError, match="Section 6\\(b\\)"):
            bad_harness.execute_patch(
                ticket_id=f"AGY-{forbidden_worker.upper()}-ERR",
                title="Bad combo",
                description="Should fail",
                target_files=["app.py"],
                current_rank=2,
                attempt_number=1,
                sandbox_manager=mgr,
                session_id=session.sandbox_id,
                model_registry=registry,
                proxy=None,
            )


@pytest.mark.asyncio
async def test_section_6c_single_user_deployment_guardrails(tmp_path: Path, monkeypatch):
    # Loopback local SQLite single-user deployment is allowed
    validate_agy_single_user_deployment(
        command="serve",
        host="127.0.0.1",
        postgres_dsn=None,
        require_signed_reviewer_tokens=False,
        webhooks_configured=False,
    )

    # Non-loopback host is rejected
    with pytest.raises(AgyComplianceError, match="Section 6\\(c\\)"):
        validate_agy_single_user_deployment(command="serve", host="0.0.0.0")

    # Multi-user signed reviewer tokens are rejected
    with pytest.raises(AgyComplianceError, match="Section 6\\(c\\)"):
        validate_agy_single_user_deployment(
            command="serve", host="127.0.0.1", require_signed_reviewer_tokens=True
        )

    # Shared PostgreSQL cluster is rejected
    with pytest.raises(AgyComplianceError, match="Section 6\\(c\\)"):
        validate_agy_single_user_deployment(
            command="worker", postgres_dsn="postgresql://batuta:pw@db:5432/batuta"
        )

    # Inbound webhooks from team contributors are rejected
    with pytest.raises(AgyComplianceError, match="Section 6\\(c\\)"):
        validate_agy_single_user_deployment(
            command="serve", host="127.0.0.1", webhooks_configured=True
        )

    # CLI _cmd_serve fails closed (exit code 2) on non-loopback host with --use-local-agy
    parser = build_parser()
    serve_args = parser.parse_args(
        [
            "serve",
            "--host",
            "0.0.0.0",
            "--auth-token",
            "secret-tok",
            "--use-local-agy",
            "--repo",
            str(tmp_path),
            "--backlog-db",
            str(tmp_path / "backlog.db"),
        ]
    )
    rc = await _cmd_serve(serve_args)
    assert rc == 2

    # CLI _load_model_registry rejects --postgres-dsn with --use-local-agy
    pg_args = parser.parse_args(
        [
            "fix",
            "Fix bug",
            "--use-local-agy",
            "--postgres-dsn",
            "postgresql://u:p@host:5432/db",
        ]
    )
    with pytest.raises(AgyComplianceError, match="Section 6\\(c\\)"):
        _load_model_registry(pg_args)

    # BATUTA_AGY_CODING_MODE=native_patch is rejected by _resolve_worker_mode
    monkeypatch.setenv("BATUTA_AGY_CODING_MODE", "native_patch")
    with pytest.raises(AgyComplianceError, match="Section 6\\(b\\)"):
        _resolve_worker_mode(parser.parse_args(["fix", "Fix bug", "--use-local-agy"]))
    monkeypatch.delenv("BATUTA_AGY_CODING_MODE", raising=False)


def test_cli_flags_env_setup_doctor_and_config_show(tmp_path: Path, monkeypatch):
    parser = build_parser()
    args = parser.parse_args(
        [
            "fix",
            "Fix bug",
            "--use-local-agy",
            "--agy-model",
            "gemini-4-neon-high",
            "--agy-permission-mode",
            "auto",
        ]
    )
    reg = _load_model_registry(args)
    assert reg.uses_agy_cli_only is True
    assert reg.config.embeddings.provider == "hash"
    assert reg.get_candidates(1)[0].model == "gemini-4-neon-high"
    assert reg.get_candidates(1)[0].effort == "low"
    assert reg.get_candidates(4)[0].effort == "xhigh"
    assert reg.agy_config.permission_mode == "auto"

    # Environment variable override BATUTA_USE_LOCAL_AGY=1
    monkeypatch.setenv("BATUTA_USE_LOCAL_AGY", "1")
    monkeypatch.delenv("BATUTA_AGY_MODEL", raising=False)
    args_env = parser.parse_args(["scan", "--repo", str(tmp_path)])
    reg_env = _load_model_registry(args_env)
    assert reg_env.uses_agy_cli_only is True
    assert reg_env.get_candidates(1)[0].model == "gemini-4-carbon-low"
    assert reg_env.get_candidates(3)[0].model == "gemini-4-neon-high"
    monkeypatch.delenv("BATUTA_USE_LOCAL_AGY", raising=False)

    # Interactive setup wizard with local-agy preset
    repo = tmp_path / "wizard-repo"
    _init_git_repo(repo, {"pyproject.toml": "[project]\nname='demo'\n"})
    answers = iter(["local-agy", "python", "n", "n"])
    outputs: list[str] = []
    wizard_res = run_interactive_init(
        repo,
        input_fn=lambda _: next(answers),
        output_fn=outputs.append,
    )
    assert wizard_res["preset"] == "local-agy"
    written_models = yaml.safe_load((repo / ".batuta/config/models.yaml").read_text("utf-8"))
    written_sandbox = yaml.safe_load((repo / ".batuta/config/sandbox.yaml").read_text("utf-8"))
    assert written_models["tiers"][0]["primary"]["provider"] == "agy_cli"
    assert written_models["tiers"][0]["primary"]["model"] == "gemini-4-carbon-low"
    assert written_models["tiers"][3]["primary"]["model"] == "gemini-4-neon-xhigh"
    assert written_sandbox["coding_worker"] == "agy"
    assert ".batuta/logs/" in (repo / ".gitignore").read_text("utf-8")

    # config show with local-agy
    cfg_report = run_config_show(
        repo,
        models_config=str(repo / ".batuta/config/models.yaml"),
        sandbox_config=str(repo / ".batuta/config/sandbox.yaml"),
    )
    assert "agy" in cfg_report
    assert cfg_report["sandbox"]["coding_worker"] == "agy"
    assert "[effort=low]" in cfg_report["models"]["tiers"][0]["primary"]
    rendered = format_config_show_text(cfg_report)
    assert "Local Antigravity CLI (agy) Headless Subagents:" in rendered
    assert "planning=" in rendered

    # doctor check when agy is authenticated & ready
    monkeypatch.setattr(
        "batuta.gateway.agy_runner.check_agy_health",
        lambda binary="agy": {
            "ready": True,
            "binary": binary,
            "resolved_path": "/usr/local/bin/agy",
            "available_models": ["gemini-4-carbon-low", "gemini-4-neon-high"],
            "detail": "Local `agy` ready",
            "fix": "",
        },
    )
    monkeypatch.setattr("shutil.which", lambda b: "/usr/local/bin/agy" if b == "agy" else None)
    doc = run_doctor(repo, use_local_agy=True)
    checks_by_name = {c["name"]: c for c in doc["checks"]}
    assert checks_by_name["model_gateway"]["status"] == "PASS"
    assert checks_by_name["coding_worker"]["status"] == "PASS"
    assert "permission_mode=accept-edits" in checks_by_name["coding_worker"]["detail"]

    # doctor FAILS when incompatible coding_worker (native_patch) is paired with local agy
    monkeypatch.setenv("BATUTA_AGY_CODING_MODE", "native_patch")
    doc_fail = run_doctor(repo, use_local_agy=True)
    fail_checks = {c["name"]: c for c in doc_fail["checks"]}
    assert fail_checks["coding_worker"]["status"] == "FAIL"
    assert "Section 6(b)" in fail_checks["coding_worker"]["detail"]
    monkeypatch.delenv("BATUTA_AGY_CODING_MODE", raising=False)

    # doctor warns when dangerously-skip-permissions is active
    doc_warn = run_doctor(
        repo, use_local_agy=True, agy_permission_mode="dangerously-skip-permissions"
    )
    warn_checks = {c["name"]: c for c in doc_warn["checks"]}
    assert warn_checks["coding_worker"]["status"] == "WARN"
    assert "dangerously-skip-permissions" in warn_checks["coding_worker"]["detail"]


def test_check_agy_health_parses_models_output(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda b: "/usr/bin/agy" if b == "agy" else None)

    class FakeRunResult:
        returncode = 0
        stdout = (
            "\r⠋ Fetching available models...\rgemini-4-carbon-low  Gemini 4 Carbon (Low)\n"
            "gemini-4-neon-high   Gemini 4 Neon (High)\n"
        )
        stderr = ""

    monkeypatch.setattr("subprocess.run", lambda *a, **kw: FakeRunResult())
    health = check_agy_health("agy")
    assert health["ready"] is True
    assert health["available_models"] == ["gemini-4-carbon-low", "gemini-4-neon-high"]


def test_agy_soft_deny_cancel_detection_structured_retry_and_native_tool_investigation(
    tmp_path: Path, monkeypatch
):
    # 1. Detect print-mode soft-deny cancellation on rc=0 with missing structured_output
    log_file = tmp_path / "soft-deny.agy.log"
    log_file.write_text(
        'I1213 12:26:03 tool_confirmation_manager.go:261] Print mode: soft-denying tool confirmation "Bash" at step 2\n'
        'I1213 12:26:03 rpcs_backend.go:997] CancelCascadeInvocation requested: cascade_id="abc"\n',
        encoding="utf-8",
    )
    with pytest.raises(AgyCliError) as denied_exc:
        AgyCliRunner._validate_turn_output(
            returncode=0,
            timed_out=False,
            stdout=_agy_json_stdout(""),
            stderr="",
            log_file=log_file,
            expect_structured=True,
        )
    assert denied_exc.value.error_kind == "tool_denied_cancelled"
    assert str(log_file) in str(denied_exc.value)

    # 2. Empty response without soft-deny marker raises empty_response AgyCliError
    empty_log = tmp_path / "empty.agy.log"
    empty_log.write_text("ok\n", encoding="utf-8")
    with pytest.raises(AgyCliError) as empty_exc:
        AgyCliRunner._validate_turn_output(
            returncode=0,
            timed_out=False,
            stdout=_agy_json_stdout("   "),
            stderr="",
            log_file=empty_log,
            expect_structured=False,
        )
    assert empty_exc.value.error_kind == "empty_response"

    # 3. invoke_structured_json retries with repair feedback under agy_cli
    models_path = _write_local_agy_models_yaml(
        tmp_path / "models.yaml", log_dir=tmp_path / "agy-logs", max_retries=0
    )
    registry = ModelRegistry(models_path)
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"app.py": "SECRET_SENTINEL_CODE = 42\n"})

    briefs_seen: list[str] = []

    def fake_subagent(**kwargs: Any) -> AgyTurnResult:
        briefs_seen.append(str(kwargs.get("task_brief") or ""))
        if len(briefs_seen) == 1:
            return AgyTurnResult(
                returncode=0,
                response_text="not json on first try",
                structured_output=None,
                log_file=str(tmp_path / "turn1.log"),
                status="SUCCESS",
            )
        valid = {
            "spec_id": "SPEC-R1",
            "ticket_id": "T-RETRY",
            "architectural_summary": "Recovered after repair",
            "file_plans": [
                {"file_path": "app.py", "action": "MODIFY", "responsibilities": "Update"}
            ],
            "step_by_step_instructions": ["Edit app.py"],
            "modularity_and_complexity_notes": "Clean",
            "consensus_status": "FINALIZED",
        }
        return AgyTurnResult(
            returncode=0,
            response_text=json.dumps(valid),
            structured_output=valid,
            log_file=str(tmp_path / "turn2.log"),
            status="SUCCESS",
        )

    monkeypatch.setattr(registry.agy_runner, "run_subagent_task", fake_subagent)
    spec = invoke_structured_json(
        registry,
        requested_rank=3,
        agent_name="lead_architect",
        messages=[
            {"role": "system", "content": "Act as Lead Architect."},
            {"role": "user", "content": "Design change for T-RETRY"},
        ],
        schema_cls=ImplementationSpec,
        workspace_path=repo,
        max_attempts=2,
    )
    assert spec.architectural_summary == "Recovered after repair"
    assert len(briefs_seen) == 2
    assert "Schema Repair Follow-Up" in briefs_seen[1]

    # 4. Section 6(b): agy_cli deliberation & scanner do NOT pre-dump raw source file contents
    delib_briefs: list[str] = []

    def fake_delib_subagent(**kwargs: Any) -> AgyTurnResult:
        delib_briefs.append(str(kwargs.get("task_brief") or ""))
        agent = str(kwargs.get("agent_name") or "")
        if agent == "lead_architect":
            data: dict[str, Any] = {
                "spec_id": "SPEC-S6",
                "ticket_id": "T-S6",
                "architectural_summary": "Use native tools",
                "file_plans": [
                    {"file_path": "app.py", "action": "MODIFY", "responsibilities": "Update"}
                ],
                "step_by_step_instructions": ["Update app.py"],
                "modularity_and_complexity_notes": "Clean",
                "consensus_status": "FINALIZED",
            }
        elif agent == "qa_strategist":
            data = {
                "plan_id": "PLAN-S6",
                "ticket_id": "T-S6",
                "acceptance_criteria": ["Works"],
                "test_cases": [],
                "required_commands": ["pytest -q"],
                "minimum_coverage_expectations": "100%",
                "qa_sign_off": "APPROVED",
            }
        else:
            data = {
                "audit_id": "AUD-S6",
                "ticket_id": "T-S6",
                "phase": "PRE_IMPLEMENTATION_DESIGN",
                "verdict": "APPROVED",
                "standards_compliance_notes": "OK",
            }
        return AgyTurnResult(
            returncode=0, response_text=json.dumps(data), structured_output=data, status="SUCCESS"
        )

    monkeypatch.setattr(registry.agy_runner, "run_subagent_task", fake_delib_subagent)
    orchestrator = BatutaGroupChatOrchestrator(registry)
    orchestrator.run_debate(
        ticket_id="T-S6",
        title="Verify native tool investigation",
        description="Inspect app.py directly",
        target_files=["app.py"],
        repo_path=str(repo),
    )
    assert delib_briefs
    assert all("SECRET_SENTINEL_CODE" not in brief for brief in delib_briefs)
    assert any("built-in tools" in brief for brief in delib_briefs)
