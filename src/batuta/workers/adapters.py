import importlib.metadata
import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from batuta.gateway.agy_runner import AgyCliError, AgyTurnResult
from batuta.gateway.model_registry import (
    ModelBindingMetadata,
    ModelEndpointConfig,
    ModelRegistry,
)
from batuta.gateway.structured_json import extract_json_object
from batuta.governance.circuit_breaker import CircuitBreakerTrippedError
from batuta.knowledge.schemas import CandidateInsight
from batuta.sandbox.manager import DriverKind, SandboxManager
from batuta.security import resolve_repo_path, validate_cli_arg
from batuta.workers.acp_client import (
    AcpConfig,
    AcpSafetyPolicy,
    AcpSessionPool,
    AcpTurnResult,
    get_default_acp_pool,
    is_agy_acp_command,
)

_NATIVE_PATCH_SYSTEM_PROMPT = """You are Batuta's deterministic code patcher.
Return ONLY a valid JSON object matching this schema:
{
  "operations": [
    {
      "action": "PATCH" | "CREATE" | "DELETE",
      "file_path": "relative/path/to/file",
      "search": "exact substring to replace (required for PATCH)",
      "replace": "replacement text (required for PATCH)",
      "content": "full file contents (required for CREATE)"
    }
  ]
}
Rules:
- Never modify files outside the requested target_files (or corresponding test files under tests/).
- Never touch .git/ or paths containing '..'.
- Keep edits minimal, idiomatic, and syntactically valid."""


@dataclass
class WorkerExecutionContext:
    ticket_id: str
    session_id: str
    workspace_path: str
    driver: DriverKind
    target_files: list[str]
    prompt: str
    current_rank: int
    escalated_from_rank: int | None
    primary_model: ModelEndpointConfig
    model_registry: ModelRegistry
    sandbox_manager: SandboxManager
    extra_env: dict[str, str] = field(default_factory=dict)
    attempt_number: int = 1
    failure_diagnostics: list[str] = field(default_factory=list)
    on_progress: Callable[[dict[str, Any]], None] | None = None
    should_cancel: Callable[[], bool] | None = None


@dataclass
class WorkerRunOutcome:
    adapter_name: str
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    model_routing: ModelBindingMetadata | None = None
    discovered_insights: list[CandidateInsight] = field(default_factory=list)


class CodingWorkerAdapter(Protocol):
    """Pluggable coding worker interface (Aider, NativePatch, Generic CLI, or external plugins)."""

    name: str

    def run(self, ctx: WorkerExecutionContext) -> WorkerRunOutcome: ...


class AiderWorkerAdapter:
    """Executes headless Aider CLI inside the isolated sandbox."""

    name: str = "aider"

    @staticmethod
    def build_command(
        target_files: list[str],
        prompt: str,
        model_name: str | None = None,
    ) -> list[str]:
        cmd = [
            "aider",
            "--yes-always",
            "--no-git",
            "--no-auto-commits",
            "--no-check-update",
            "--analytics-disable",
            "--no-show-release-notes",
            "--no-show-model-warnings",
            "--chat-history-file",
            "/home/batuta/.aider.chat.history.md",
            "--input-history-file",
            "/home/batuta/.aider.input.history",
            "--map-tokens",
            "2048",
        ]
        if model_name:
            cmd.extend(["--model", f"openai/{model_name}"])
        safe_targets = [validate_cli_arg(tf, name="target_file") for tf in target_files]
        cmd.extend(["--message", prompt, *safe_targets])
        return cmd

    def run(self, ctx: WorkerExecutionContext) -> WorkerRunOutcome:
        cmd = self.build_command(
            target_files=ctx.target_files,
            prompt=ctx.prompt,
            model_name=ctx.primary_model.model,
        )
        res = ctx.sandbox_manager.exec_in_sandbox(ctx.session_id, cmd, env=ctx.extra_env or None)
        return WorkerRunOutcome(
            adapter_name=self.name,
            exit_code=res.exit_code,
            stdout=res.stdout,
            stderr=res.stderr,
        )


class NativePatchWorkerAdapter:
    """Zero-CLI structured SEARCH/REPLACE patcher routed directly through ModelRegistry."""

    name: str = "native_patch"

    @staticmethod
    def _safe_resolve(workspace_root: Path, rel_path: str) -> Path:
        return resolve_repo_path(
            workspace_root,
            rel_path,
            allow_git=False,
            reject_symlinks=True,
        )

    @staticmethod
    def _leading_ws(line: str) -> str:
        return line[: len(line) - len(line.lstrip(" \t"))]

    @classmethod
    def _apply_patch_operation(
        cls,
        current: str,
        search: str,
        replace: str,
        rel_path: str,
    ) -> str:
        if not search:
            raise ValueError(f"Empty SEARCH block for {rel_path}")

        # 1. Exact substring match (rejecting ambiguous multi-matches)
        exact_count = current.count(search)
        if exact_count == 1:
            return current.replace(search, replace, 1)
        if exact_count > 1:
            raise ValueError(
                f"Ambiguous SEARCH block in {rel_path}: matched {exact_count} locations"
            )

        # 2. CRLF/LF normalized match
        uses_crlf = "\r\n" in current
        norm_current = current.replace("\r\n", "\n")
        norm_search = search.replace("\r\n", "\n")
        norm_replace = replace.replace("\r\n", "\n")

        norm_count = norm_current.count(norm_search)
        if norm_count == 1:
            updated = norm_current.replace(norm_search, norm_replace, 1)
            return updated.replace("\n", "\r\n") if uses_crlf else updated
        if norm_count > 1:
            raise ValueError(
                f"Ambiguous SEARCH block in {rel_path}: matched {norm_count} locations"
            )

        # 3. Whitespace-stripped unique line-block match
        cur_lines = norm_current.splitlines(keepends=True)
        search_lines = norm_search.splitlines()
        if not search_lines:
            raise ValueError(f"SEARCH block not found in {rel_path}")
        stripped_search = [ln.strip() for ln in search_lines]
        n = len(stripped_search)
        matches: list[int] = []
        for idx in range(len(cur_lines) - n + 1):
            window = [cur_lines[idx + off].strip() for off in range(n)]
            if window == stripped_search:
                matches.append(idx)

        if len(matches) > 1:
            raise ValueError(
                f"Ambiguous fuzzy SEARCH block in {rel_path}: matched {len(matches)} blocks"
            )
        if len(matches) == 1:
            start = matches[0]
            orig_first = next((ln for ln in cur_lines[start : start + n] if ln.strip()), "")
            search_first = next((ln for ln in search_lines if ln.strip()), "")
            orig_indent = cls._leading_ws(orig_first)
            search_indent = cls._leading_ws(search_first)

            rep_lines = norm_replace.splitlines()
            if orig_indent != search_indent:
                adjusted: list[str] = []
                for rln in rep_lines:
                    if not rln.strip():
                        adjusted.append(rln)
                    elif not search_indent:
                        # Preserve relative nested indentation inside replacement block
                        adjusted.append(orig_indent + rln)
                    elif rln.startswith(search_indent):
                        adjusted.append(orig_indent + rln[len(search_indent) :])
                    elif orig_indent and rln.startswith(orig_indent):
                        adjusted.append(rln)
                    else:
                        adjusted.append(orig_indent + rln.lstrip(" \t"))
                rep_lines = adjusted

            had_trailing_nl = cur_lines[start + n - 1].endswith("\n")
            if not rep_lines:
                replacement_block = ""
            else:
                replacement_block = "\n".join(rep_lines) + ("\n" if had_trailing_nl else "")
            updated = (
                "".join(cur_lines[:start]) + replacement_block + "".join(cur_lines[start + n :])
            )
            return updated.replace("\n", "\r\n") if uses_crlf else updated

        raise ValueError(f"SEARCH block not found in {rel_path}")

    def run(self, ctx: WorkerExecutionContext) -> WorkerRunOutcome:
        if ctx.sandbox_manager.dry_run:
            return WorkerRunOutcome(
                adapter_name=self.name,
                exit_code=0,
                stdout="DRY_RUN_NATIVE_PATCH_OK",
            )

        ws = Path(ctx.workspace_path)
        file_sections: list[str] = []
        total_chars = 0
        for rel in ctx.target_files:
            try:
                p = self._safe_resolve(ws, rel)
            except ValueError:
                continue
            if p.is_file() and total_chars < 48000:
                raw_content = p.read_text(encoding="utf-8", errors="replace")
                if len(raw_content) > 16000:
                    content = raw_content[:16000] + "\n... [FILE TRUNCATED AT 16000 CHARS]"
                else:
                    content = raw_content
                file_sections.append(f"### File: {rel}\n```\n{content}\n```")
                total_chars += len(content)

        user_msg = ctx.prompt
        if file_sections:
            user_msg = f"{user_msg}\n\n## Current Target File Contents\n\n" + "\n\n".join(
                file_sections
            )

        convo: list[dict[str, Any]] = [
            {"role": "system", "content": _NATIVE_PATCH_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ]

        last_err: Exception | None = None
        for attempt in range(2):
            raw_text = ""
            try:
                resp, routing = ctx.model_registry.chat_completion(
                    requested_rank=ctx.current_rank,
                    messages=convo,
                    agent_name="implementer_coder",
                    escalated_from_rank=ctx.escalated_from_rank,
                    temperature=0.0,
                )
                choices = resp.get("choices") or []
                raw_text = (
                    str((choices[0].get("message") or {}).get("content", "")) if choices else ""
                )
                payload = extract_json_object(raw_text)
                operations = payload.get("operations")
                if not isinstance(operations, list) or not operations:
                    raise ValueError("Missing or empty operations list in native_patch response")

                # Stage all edits in memory before flushing so failed attempts leave workspace clean
                staged: dict[Path, str | None] = {}
                applied: list[str] = []
                for op in operations:
                    if not isinstance(op, dict):
                        continue
                    action = str(op.get("action") or "PATCH").upper()
                    rel_path = str(op.get("file_path") or "")
                    target = self._safe_resolve(ws, rel_path)
                    if action == "CREATE":
                        staged[target] = str(op.get("content") or "")
                        applied.append(f"CREATE {rel_path}")
                    elif action == "DELETE":
                        staged[target] = None
                        applied.append(f"DELETE {rel_path}")
                    elif action == "PATCH":
                        if target in staged:
                            current_opt = staged[target]
                            if current_opt is None:
                                raise FileNotFoundError(f"PATCH target deleted: {rel_path}")
                            current = current_opt
                        else:
                            if not target.is_file():
                                raise FileNotFoundError(f"PATCH target not found: {rel_path}")
                            with target.open(
                                "r", encoding="utf-8", errors="replace", newline=""
                            ) as handle:
                                current = handle.read()
                        if "replace" not in op or op.get("replace") is None:
                            raise ValueError(f"Missing 'replace' field in PATCH op for {rel_path}")
                        search = str(op.get("search") or "")
                        replace = str(op["replace"])
                        staged[target] = self._apply_patch_operation(
                            current, search, replace, rel_path
                        )
                        applied.append(f"PATCH {rel_path}")
                    else:
                        raise ValueError(f"Unsupported native_patch action: {action}")
                if not applied:
                    raise ValueError("No valid patch operations in native_patch response")

                for target_path, new_content in staged.items():
                    if new_content is None:
                        target_path.unlink(missing_ok=True)
                    else:
                        target_path.parent.mkdir(parents=True, exist_ok=True)
                        fd, tmp_name = tempfile.mkstemp(
                            dir=str(target_path.parent),
                            prefix=f".{target_path.name}.",
                            suffix=".tmp",
                        )
                        try:
                            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                                handle.write(new_content)
                            os.replace(tmp_name, target_path)
                        except Exception:
                            try:
                                os.unlink(tmp_name)
                            except OSError:
                                pass
                            raise

                return WorkerRunOutcome(
                    adapter_name=self.name,
                    exit_code=0,
                    stdout="\n".join(applied),
                    model_routing=routing,
                )
            except (ValueError, TypeError, FileNotFoundError) as exc:
                last_err = exc
                if attempt == 0:
                    convo.append({"role": "assistant", "content": raw_text})
                    convo.append(
                        {
                            "role": "user",
                            "content": (
                                f"Patch application error: {exc}. Fix the JSON or SEARCH anchor "
                                "so it uniquely matches the target file and return ONLY the corrected JSON."
                            ),
                        }
                    )
                    continue
                return WorkerRunOutcome(
                    adapter_name=self.name,
                    exit_code=1,
                    stderr=f"NativePatchWorkerAdapter failed: {exc}",
                )
            except Exception as exc:
                return WorkerRunOutcome(
                    adapter_name=self.name,
                    exit_code=1,
                    stderr=f"NativePatchWorkerAdapter failed: {exc}",
                )

        return WorkerRunOutcome(
            adapter_name=self.name,
            exit_code=1,
            stderr=f"NativePatchWorkerAdapter failed: {last_err}",
        )


class AgyWorkerAdapter:
    """Bounded local Antigravity CLI (`agy`) coding worker running against the isolated workspace."""

    name: str = "agy"

    @staticmethod
    def build_guarded_prompt(
        prompt: str,
        *,
        target_files: list[str],
        max_internal_subagents: int = 3,
    ) -> str:
        scope_list = ", ".join(target_files) if target_files else "(repository target files)"
        guardrails = (
            "## Execution Guardrails\n"
            "- Work strictly within the current repository workspace; do not touch files outside it.\n"
            f"- Modify ONLY these target files (plus corresponding tests): {scope_list}.\n"
            "- Never modify `.git/` metadata, hooks, or configuration.\n"
            f"- Keep internal parallel subagents to at most {max_internal_subagents} at a time, "
            "each scoped to a single read/test task with a concise summary back.\n"
            "- Do not repeat the same failing command or edit more than twice without changing "
            "approach or reporting a blocker.\n"
            "- End with a concise summary of changes made and files modified."
        )
        return f"{prompt.rstrip()}\n\n{guardrails}"

    def run(self, ctx: WorkerExecutionContext) -> WorkerRunOutcome:
        if ctx.sandbox_manager.dry_run:
            return WorkerRunOutcome(
                adapter_name=self.name,
                exit_code=0,
                stdout="DRY_RUN_AGY_OK",
            )

        ctx.model_registry._check_breaker()
        agy_cfg = ctx.model_registry.agy_config
        runner = ctx.model_registry.agy_runner
        guarded_prompt = self.build_guarded_prompt(
            ctx.prompt,
            target_files=ctx.target_files,
            max_internal_subagents=agy_cfg.max_internal_subagents,
        )
        effective_rank = ctx.model_registry.resolve_rank_for_agent(
            ctx.current_rank, "implementer_coder"
        )
        started_iso = datetime.now(UTC).isoformat()
        t0 = time.monotonic()

        def _invoke(endpoint: ModelEndpointConfig) -> AgyTurnResult:
            model = endpoint.model if endpoint.provider == "agy_cli" else None
            effort = endpoint.effort if endpoint.provider == "agy_cli" else None
            binary = endpoint.agy_binary if endpoint.provider == "agy_cli" else None
            configured_agent = agy_cfg.agent_map.get("implementer_coder") or None
            return runner.run_turn(
                prompt=guarded_prompt,
                cwd=Path(ctx.workspace_path),
                timeout_seconds=agy_cfg.coding_timeout_seconds,
                model=model,
                effort=effort,
                allow_edits=True,
                permission_mode=agy_cfg.permission_mode,
                binary_override=binary,
                agent=configured_agent,
                label=f"code-{ctx.ticket_id}",
                ticket_id=ctx.ticket_id,
            )

        try:
            turn_res, routing = ctx.model_registry.invoke_with_failover(
                requested_rank=effective_rank,
                caller=_invoke,
                escalated_from_rank=ctx.escalated_from_rank,
                original_requested_rank=ctx.current_rank,
                agent_name="implementer_coder",
            )
            ctx.model_registry.record_external_worker_telemetry(
                prompt=guarded_prompt,
                response_text=turn_res.response_text,
                usage=turn_res.usage,
                metadata=routing,
                agent_name="implementer_coder",
                started_iso=started_iso,
                duration_ms=(time.monotonic() - t0) * 1000.0,
                status="OK",
            )
            return WorkerRunOutcome(
                adapter_name=self.name,
                exit_code=0,
                stdout=turn_res.response_text,
                stderr=turn_res.stderr,
                model_routing=routing,
            )
        except CircuitBreakerTrippedError:
            raise
        except Exception as exc:
            exit_code = exc.returncode if isinstance(exc, AgyCliError) else 1
            cause = exc.__cause__
            if isinstance(cause, AgyCliError) and cause.returncode:
                exit_code = cause.returncode
            fallback_routing = ModelBindingMetadata(
                requested_rank=ctx.current_rank,
                resolved_rank=effective_rank,
                max_configured_rank=ctx.model_registry.max_rank,
                resolved_provider=ctx.primary_model.provider,
                resolved_model=ctx.primary_model.model,
                fallback_index=0,
                escalated_from_rank=ctx.escalated_from_rank,
            )
            ctx.model_registry.record_external_worker_telemetry(
                prompt=guarded_prompt,
                response_text="",
                usage={},
                metadata=fallback_routing,
                agent_name="implementer_coder",
                started_iso=started_iso,
                duration_ms=(time.monotonic() - t0) * 1000.0,
                status="ERROR",
                error_message=str(exc)[:400],
            )
            return WorkerRunOutcome(
                adapter_name=self.name,
                exit_code=exit_code or 1,
                stderr=f"AgyWorkerAdapter failed: {exc}",
                model_routing=fallback_routing,
            )


class AcpWorkerAdapter:
    """Whole-task Agent Client Protocol (`agy acp` or compatible ACP) coding worker adapter.

    Delegates complete coding goals over JSON-RPC 2.0 stdio while letting the ACP agent own its
    native tool loop and session history across verification retry attempts.
    """

    name: str = "acp"

    def __init__(
        self,
        acp_config: AcpConfig | dict[str, Any] | None = None,
        *,
        pool: AcpSessionPool | None = None,
    ) -> None:
        if isinstance(acp_config, AcpConfig):
            self.config = acp_config
        elif isinstance(acp_config, dict):
            self.config = AcpConfig(**acp_config)
        else:
            self.config = AcpConfig()
        self.pool = pool or get_default_acp_pool()

    @staticmethod
    def build_retry_prompt(
        failure_diagnostics: list[str],
        *,
        target_files: list[str],
    ) -> str:
        scope_list = ", ".join(target_files) if target_files else "(repository target files)"
        diag_lines = "\n".join(f"- {d}" for d in failure_diagnostics)
        return (
            "## Verification Failure Follow-Up\n"
            "The previous patch failed automated verification. Fix the root causes without "
            "weakening tests, staying strictly within target files "
            f"({scope_list} plus corresponding tests):\n\n"
            f"{diag_lines}\n\n"
            "End with a concise summary of changes made."
        )

    def run(self, ctx: WorkerExecutionContext) -> WorkerRunOutcome:
        if ctx.sandbox_manager.dry_run:
            return WorkerRunOutcome(
                adapter_name=self.name,
                exit_code=0,
                stdout="DRY_RUN_ACP_OK",
            )

        ctx.model_registry._check_breaker()
        agy_cfg = ctx.model_registry.agy_config
        workspace = Path(ctx.workspace_path)
        effective_cfg = self.config.model_copy()
        if (
            is_agy_acp_command(effective_cfg.command, agy_binary=agy_cfg.binary)
            and agy_cfg.permission_mode in ("accept-edits", "auto")
            and effective_cfg.session_mode == "accept-edits"
            and agy_cfg.permission_mode != "accept-edits"
        ):
            effective_cfg.session_mode = agy_cfg.permission_mode
        if (
            is_agy_acp_command(effective_cfg.command, agy_binary=agy_cfg.binary)
            and agy_cfg.permission_mode == "dangerously-skip-permissions"
        ):
            effective_cfg.dangerously_skip_permissions = True

        # Reuse native ACP session history on retry attempts instead of re-sending full spec
        warm_retry = (
            effective_cfg.reuse_session_across_retries
            and ctx.attempt_number > 1
            and bool(ctx.failure_diagnostics)
            and self.pool.has_warm_session(ctx.session_id, workspace)
        )
        if warm_retry:
            turn_prompt = self.build_retry_prompt(
                ctx.failure_diagnostics, target_files=ctx.target_files
            )
        else:
            turn_prompt = AgyWorkerAdapter.build_guarded_prompt(
                ctx.prompt,
                target_files=ctx.target_files,
                max_internal_subagents=agy_cfg.max_internal_subagents,
            )

        ctx.sandbox_manager.register_destroy_hook(self.pool.close_session)
        safety_policy = AcpSafetyPolicy(
            workspace_root=workspace,
            allowed_target_files=ctx.target_files,
        )
        effective_rank = ctx.model_registry.resolve_rank_for_agent(
            ctx.current_rank, "implementer_coder"
        )
        started_iso = datetime.now(UTC).isoformat()
        t0 = time.monotonic()
        uses_agy_acp = is_agy_acp_command(effective_cfg.command, agy_binary=agy_cfg.binary)
        turn_guard = ctx.model_registry.agy_runner.turn_guard if uses_agy_acp else None

        def _invoke(endpoint: ModelEndpointConfig) -> AcpTurnResult:
            model = endpoint.model if endpoint.provider == "agy_cli" else None
            effort = endpoint.effort if endpoint.provider == "agy_cli" else None
            configured_agent = agy_cfg.agent_map.get("implementer_coder") or None
            return self.pool.run_turn(
                sandbox_session_id=ctx.session_id,
                workspace_path=workspace,
                prompt=turn_prompt,
                config=effective_cfg,
                safety_policy=safety_policy,
                model=model,
                effort=effort,
                agent=configured_agent,
                ticket_id=ctx.ticket_id,
                turn_guard=turn_guard,
                on_progress=ctx.on_progress,
                should_cancel=ctx.should_cancel,
            )

        try:
            turn_res, routing = ctx.model_registry.invoke_with_failover(
                requested_rank=effective_rank,
                caller=_invoke,
                escalated_from_rank=ctx.escalated_from_rank,
                original_requested_rank=ctx.current_rank,
                agent_name="implementer_coder",
            )
            ctx.model_registry.record_external_worker_telemetry(
                prompt=turn_prompt,
                response_text=turn_res.response_text,
                usage=turn_res.usage,
                metadata=routing,
                agent_name="implementer_coder",
                started_iso=started_iso,
                duration_ms=(time.monotonic() - t0) * 1000.0,
                status="OK" if not turn_res.cancelled else "ERROR",
                error_message="ACP session cancelled" if turn_res.cancelled else None,
            )
            if turn_res.cancelled:
                return WorkerRunOutcome(
                    adapter_name=self.name,
                    exit_code=130,
                    stdout=turn_res.response_text,
                    stderr="ACP session cancelled (preempted or aborted)",
                    model_routing=routing,
                )
            return WorkerRunOutcome(
                adapter_name=self.name,
                exit_code=0,
                stdout=turn_res.response_text,
                stderr="",
                model_routing=routing,
            )
        except CircuitBreakerTrippedError:
            raise
        except Exception as exc:
            exit_code = exc.returncode if isinstance(exc, AgyCliError) else 1
            cause = exc.__cause__
            if isinstance(cause, AgyCliError) and cause.returncode:
                exit_code = cause.returncode
            fallback_routing = ModelBindingMetadata(
                requested_rank=ctx.current_rank,
                resolved_rank=effective_rank,
                max_configured_rank=ctx.model_registry.max_rank,
                resolved_provider=ctx.primary_model.provider,
                resolved_model=ctx.primary_model.model,
                fallback_index=0,
                escalated_from_rank=ctx.escalated_from_rank,
            )
            ctx.model_registry.record_external_worker_telemetry(
                prompt=turn_prompt,
                response_text="",
                usage={},
                metadata=fallback_routing,
                agent_name="implementer_coder",
                started_iso=started_iso,
                duration_ms=(time.monotonic() - t0) * 1000.0,
                status="ERROR",
                error_message=str(exc)[:400],
            )
            return WorkerRunOutcome(
                adapter_name=self.name,
                exit_code=exit_code or 1,
                stderr=f"AcpWorkerAdapter failed: {exc}",
                model_routing=fallback_routing,
            )


class GenericCliWorkerAdapter:
    """Template-driven CLI adapter supporting OpenCode, Claude Code, Codex CLI, or custom tools."""

    def __init__(
        self,
        command_template: list[str],
        *,
        adapter_name: str = "custom_cli",
    ) -> None:
        if not command_template:
            raise ValueError("command_template must be non-empty for GenericCliWorkerAdapter")
        self.command_template = list(command_template)
        self.name = adapter_name

    def build_command(self, ctx: WorkerExecutionContext) -> list[str]:
        replacements = {
            "{prompt}": ctx.prompt,
            "{model}": ctx.primary_model.model,
            "{provider}": ctx.primary_model.provider,
        }
        placeholder_re = re.compile(r"\{(?:prompt|model|provider)\}")
        cmd: list[str] = []
        for token in self.command_template:
            if token == "{files}":
                cmd.extend(validate_cli_arg(tf, name="target_file") for tf in ctx.target_files)
            else:
                cmd.append(placeholder_re.sub(lambda m: replacements[m.group(0)], token))
        return cmd

    def run(self, ctx: WorkerExecutionContext) -> WorkerRunOutcome:
        cmd = self.build_command(ctx)
        res = ctx.sandbox_manager.exec_in_sandbox(ctx.session_id, cmd, env=ctx.extra_env or None)
        return WorkerRunOutcome(
            adapter_name=self.name,
            exit_code=res.exit_code,
            stdout=res.stdout,
            stderr=res.stderr,
        )


_CUSTOM_ADAPTER_REGISTRY: dict[str, Callable[..., CodingWorkerAdapter]] = {}


def register_worker_adapter(name: str, factory: Callable[..., CodingWorkerAdapter]) -> None:
    """Registers a custom coding worker adapter factory by name."""
    _CUSTOM_ADAPTER_REGISTRY[name.strip().lower()] = factory


def _discover_entrypoint_adapter(name: str) -> CodingWorkerAdapter | None:
    try:
        eps = importlib.metadata.entry_points(group="batuta.coding_workers")
        for ep in eps:
            if ep.name.lower() == name:
                loaded = ep.load()
                return loaded() if callable(loaded) else loaded
    except Exception:
        pass
    return None


def resolve_coding_worker_adapter(
    mode: str = "auto",
    *,
    driver: DriverKind = "docker",
    dry_run: bool = False,
    custom_cli_config: dict[str, Any] | None = None,
    acp_config: dict[str, Any] | None = None,
    primary_provider: str | None = None,
) -> CodingWorkerAdapter:
    """Resolves the active CodingWorkerAdapter (auto: agy for agy_cli, aider/native_patch otherwise)."""
    normalized = (mode or "auto").strip().lower()

    if normalized == "auto":
        if primary_provider == "agy_cli":
            return AgyWorkerAdapter()
        if driver in ("docker", "arapuca_vm") or dry_run or shutil.which("aider") is not None:
            return AiderWorkerAdapter()
        return NativePatchWorkerAdapter()

    if normalized == "agy":
        return AgyWorkerAdapter()

    if normalized == "acp":
        return AcpWorkerAdapter(acp_config=acp_config)

    if normalized == "aider":
        return AiderWorkerAdapter()

    if normalized == "native_patch":
        return NativePatchWorkerAdapter()

    if normalized == "custom_cli":
        cfg = custom_cli_config or {}
        template = list(cfg.get("command_template") or [])
        cli_name = str(cfg.get("name") or "custom_cli")
        return GenericCliWorkerAdapter(template, adapter_name=cli_name)

    if normalized in _CUSTOM_ADAPTER_REGISTRY:
        return _CUSTOM_ADAPTER_REGISTRY[normalized]()

    ep_adapter = _discover_entrypoint_adapter(normalized)
    if ep_adapter is not None:
        return ep_adapter

    raise ValueError(f"Unknown coding_worker adapter: {mode}")
