import re
import shlex
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from batuta.defaults import resolve_config_path
from batuta.execution_trace import emit_trace_log
from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry
from batuta.knowledge.schemas import CandidateInsight
from batuta.sandbox.manager import DriverKind, SandboxManager
from batuta.verification.diff_validator import DiffSpecValidator
from batuta.verification.project_detector import detect_project_toolchain

GateName = Literal[
    "BUILD",
    "LINTER",
    "GITLEAKS_SECRETS",
    "SEMGREP_SAST",
    "UNIT_TESTS",
    "INTEGRATION_TESTS",
]

MANDATORY_GATE_SEQUENCE: list[GateName] = [
    "BUILD",
    "LINTER",
    "GITLEAKS_SECRETS",
    "SEMGREP_SAST",
    "UNIT_TESTS",
    "INTEGRATION_TESTS",
]

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_NOISE_LINE_PATTERNS = (
    re.compile(r"^=+ test session starts =+"),
    re.compile(r"^platform "),
    re.compile(r"^cachedir:"),
    re.compile(r"^rootdir:"),
    re.compile(r"^collected \d+ item"),
    re.compile(r".*\s+PASSED(\s+\[\s*\d+%\])?$"),
)
_SIGNAL_LINE_PATTERNS = (
    re.compile(r"\b(FAILED|ERROR|AssertionError|SyntaxError|TypeError|NameError|ImportError)\b"),
    re.compile(r"^E\s{2,}"),
    re.compile(r"\berror:", re.IGNORECASE),
    re.compile(r"(Rule ID|Secret|Finding|leak)", re.IGNORECASE),
    re.compile(r"^[^:\s]+:\d+:"),
)


class GateCheckResult(BaseModel):
    gate_name: GateName
    passed: bool
    exit_code: int
    concise_error_summary: str
    command: list[str] = Field(default_factory=list)
    duration_ms: float = 0.0
    output_excerpt: str = ""


class VerificationReport(BaseModel):
    model_routing: ModelBindingMetadata
    ticket_id: str
    attempt_number: int
    overall_passed: bool
    gate_results: list[GateCheckResult]
    actionable_fix_diagnostics: list[str]
    recommended_next_step: Literal[
        "PROCEED_TO_SECURITY_DIFF_AUDIT",
        "RETRY_SAME_RANK",
        "STEP_UP_NEXT_RANK",
        "ESCALATE_HITL",
    ]
    discovered_insights: list[CandidateInsight] = Field(default_factory=list)
    invalidated_knowledge_ids: list[str] = Field(default_factory=list)


class VerificationGateRunner:
    """Executes deterministic verification gates in strict sequence and calculates escalation routing."""

    def __init__(self, max_configured_rank: int = 4, max_attempts: int = 3) -> None:
        self.max_configured_rank = max_configured_rank
        self.max_attempts = max_attempts

    @staticmethod
    def extract_concise_error_summary(
        gate_name: GateName,
        stdout: str,
        stderr: str,
        max_lines: int = 25,
        max_chars: int = 1500,
    ) -> str:
        combined = "\n".join(part for part in (stdout, stderr) if part).strip()
        if not combined:
            return f"{gate_name} failed with no terminal output."

        cleaned = _ANSI_ESCAPE_RE.sub("", combined)
        non_noise: list[str] = []
        signal_lines: list[str] = []

        for raw_line in cleaned.splitlines():
            line = raw_line.rstrip()
            if not line.strip():
                continue
            if any(pat.match(line) for pat in _NOISE_LINE_PATTERNS):
                continue
            non_noise.append(line)
            if any(pat.search(line) for pat in _SIGNAL_LINE_PATTERNS):
                signal_lines.append(line)

        chosen = signal_lines[-max_lines:] if signal_lines else non_noise[-max_lines:]
        summary = "\n".join(chosen).strip()
        if len(summary) > max_chars:
            summary = summary[: max_chars - 3] + "..."
        return summary or f"{gate_name} failed."

    @staticmethod
    def _detect_toolchain_for_task(
        task: dict[str, Any], workspace_path: str | None = None
    ) -> dict[str, Any] | None:
        detect_root: str | None = None
        if workspace_path and Path(workspace_path).is_dir():
            detect_root = workspace_path
        elif isinstance(task.get("repo_url"), str) and Path(task["repo_url"]).is_dir():
            detect_root = task["repo_url"]
        if detect_root is None:
            return None
        return detect_project_toolchain(detect_root, target_files=task.get("target_files"))

    @staticmethod
    def resolve_gate_commands(
        gate: GateName,
        task: dict[str, Any],
        driver: DriverKind = "docker",
        test_plan: dict[str, Any] | None = None,
        workspace_path: str | None = None,
        detected_toolchain: dict[str, Any] | None = None,
    ) -> list[list[str]]:
        detected = (
            detected_toolchain
            if detected_toolchain is not None
            else VerificationGateRunner._detect_toolchain_for_task(task, workspace_path)
        )

        def _safe_split(cmds: list[str]) -> list[list[str]]:
            out: list[list[str]] = []
            for c in cmds:
                try:
                    parts = shlex.split(c)
                except ValueError:
                    continue
                if parts:
                    out.append(parts)
            return out

        if gate == "BUILD":
            build_cmds = task.get("build_commands") or []
            if build_cmds:
                return _safe_split(build_cmds)
            if detected is not None:
                return _safe_split(detected["build_commands"])
            return [["python", "-m", "compileall", "-q", "."]]

        if gate == "LINTER":
            lint_cmds = task.get("lint_commands") or []
            if lint_cmds:
                return _safe_split(lint_cmds)
            if detected is not None:
                return _safe_split(detected["lint_commands"])
            return [["ruff", "check", "."]]

        if gate == "GITLEAKS_SECRETS":
            return [["gitleaks", "detect", "--source", ".", "--no-git", "--redact"]]

        if gate == "SEMGREP_SAST":
            rules_path = "/etc/batuta/semgrep-rules.yaml"
            if driver == "arapuca_process" and not Path(rules_path).exists():
                resolved_rules = resolve_config_path(
                    "docker/semgrep-rules.yaml", "semgrep-rules.yaml"
                )
                if resolved_rules.exists():
                    rules_path = str(resolved_rules.resolve())
            return [["semgrep", "scan", "--config", rules_path, "--error", "--quiet", "."]]

        if gate == "UNIT_TESTS":
            test_cmds = list(task.get("test_commands") or [])
            if test_plan and test_plan.get("required_commands"):
                safe_plan_cmds = DiffSpecValidator.sanitize_test_plan_commands(
                    list(test_plan["required_commands"])
                )
                test_cmds = list(dict.fromkeys([*test_cmds, *safe_plan_cmds]))
            if test_cmds:
                return _safe_split(test_cmds)
            if detected is not None:
                return _safe_split(detected["test_commands"])
            return [["pytest", "-q"]]

        if gate == "INTEGRATION_TESTS":
            integ_cmds = task.get("integration_test_commands") or []
            return _safe_split(integ_cmds)

        raise ValueError(f"Unsupported gate: {gate}")

    def evaluate_gates(
        self,
        ticket_id: str,
        attempt_number: int,
        current_rank: int,
        model_routing: ModelBindingMetadata,
        executor: Callable[[GateName], GateCheckResult],
    ) -> VerificationReport:
        results: list[GateCheckResult] = []
        diagnostics: list[str] = []
        secrets_leaked = False
        build_failed = False

        for gate in MANDATORY_GATE_SEQUENCE:
            if build_failed and gate in ("UNIT_TESTS", "INTEGRATION_TESTS"):
                res = GateCheckResult(
                    gate_name=gate,
                    passed=False,
                    exit_code=1,
                    concise_error_summary="Skipped because BUILD gate failed.",
                )
            else:
                res = executor(gate)
            results.append(res)
            if not res.passed:
                diagnostics.append(f"[{gate}] (exit {res.exit_code}): {res.concise_error_summary}")
                if gate == "GITLEAKS_SECRETS":
                    secrets_leaked = True
                if gate == "BUILD":
                    build_failed = True

        overall_passed = all(r.passed for r in results)

        if overall_passed:
            next_step: Literal[
                "PROCEED_TO_SECURITY_DIFF_AUDIT",
                "RETRY_SAME_RANK",
                "STEP_UP_NEXT_RANK",
                "ESCALATE_HITL",
            ] = "PROCEED_TO_SECURITY_DIFF_AUDIT"
        elif secrets_leaked or attempt_number >= self.max_attempts:
            next_step = "ESCALATE_HITL"
        elif attempt_number == 1:
            next_step = "RETRY_SAME_RANK"
        elif current_rank < self.max_configured_rank:
            next_step = "STEP_UP_NEXT_RANK"
        else:
            next_step = "ESCALATE_HITL"

        return VerificationReport(
            model_routing=model_routing,
            ticket_id=ticket_id,
            attempt_number=attempt_number,
            overall_passed=overall_passed,
            gate_results=results,
            actionable_fix_diagnostics=diagnostics,
            recommended_next_step=next_step,
        )

    def run_in_sandbox(
        self,
        ticket_id: str,
        attempt_number: int,
        current_rank: int,
        task: dict[str, Any],
        sandbox_manager: SandboxManager,
        session_id: str,
        model_registry: ModelRegistry,
        test_plan: dict[str, Any] | None = None,
    ) -> VerificationReport:
        session = sandbox_manager.get_session(session_id)
        candidates = model_registry.get_candidates(1)
        primary_r1 = candidates[0]
        model_routing = ModelBindingMetadata(
            requested_rank=1,
            resolved_rank=1,
            max_configured_rank=model_registry.max_rank,
            resolved_provider=primary_r1.provider,
            resolved_model=primary_r1.model,
            fallback_index=0,
            escalated_from_rank=None,
        )

        detected = self._detect_toolchain_for_task(task, session.workspace_path)

        def _format_gate_output(stdout: str, stderr: str, *, max_chars: int = 4000) -> str:
            combined = "\n".join(p.strip() for p in (stdout, stderr) if p and p.strip())
            if not combined:
                return ""
            cleaned = _ANSI_ESCAPE_RE.sub("", combined)
            if len(cleaned) <= max_chars:
                return cleaned
            return "...(truncated)...\n" + cleaned[-max_chars:]

        def _execute_gate(gate: GateName) -> GateCheckResult:
            commands = self.resolve_gate_commands(
                gate,
                task,
                driver=session.driver,
                test_plan=test_plan,
                workspace_path=session.workspace_path,
                detected_toolchain=detected,
            )
            if not commands:
                emit_trace_log(
                    "run_verification", f"Gate {gate} skipped (no command)", category="gate"
                )
                return GateCheckResult(
                    gate_name=gate,
                    passed=True,
                    exit_code=0,
                    concise_error_summary="",
                )

            started = time.monotonic()
            last_cmd: list[str] = []
            output_chunks: list[str] = []
            for cmd in commands:
                last_cmd = list(cmd)
                emit_trace_log(
                    "run_verification",
                    f"Running gate {gate}: {' '.join(cmd[:8])}",
                    category="gate",
                )
                res = sandbox_manager.exec_in_sandbox(session_id, cmd)
                excerpt = _format_gate_output(res.stdout, res.stderr)
                if excerpt:
                    output_chunks.append(excerpt)
                if res.exit_code != 0:
                    elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
                    summary = self.extract_concise_error_summary(
                        gate_name=gate,
                        stdout=res.stdout,
                        stderr=res.stderr,
                    )
                    emit_trace_log(
                        "run_verification",
                        f"Gate {gate} FAILED (exit {res.exit_code}, {elapsed_ms:.0f}ms)",
                        category="gate",
                        level="error",
                    )
                    return GateCheckResult(
                        gate_name=gate,
                        passed=False,
                        exit_code=res.exit_code,
                        concise_error_summary=summary,
                        command=last_cmd,
                        duration_ms=elapsed_ms,
                        output_excerpt="\n".join(output_chunks)[-4000:],
                    )

            elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
            emit_trace_log(
                "run_verification",
                f"Gate {gate} PASSED ({elapsed_ms:.0f}ms)",
                category="gate",
            )
            return GateCheckResult(
                gate_name=gate,
                passed=True,
                exit_code=0,
                concise_error_summary="",
                command=last_cmd,
                duration_ms=elapsed_ms,
                output_excerpt="\n".join(output_chunks)[-4000:],
            )

        return self.evaluate_gates(
            ticket_id=ticket_id,
            attempt_number=attempt_number,
            current_rank=current_rank,
            model_routing=model_routing,
            executor=_execute_gate,
        )
