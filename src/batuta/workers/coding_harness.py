import logging
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from batuta.execution_trace import emit_trace_log
from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry
from batuta.gateway.proxy import ModelGatewayProxy, parse_proxy_url
from batuta.knowledge.schemas import CandidateInsight
from batuta.sandbox.manager import SandboxManager
from batuta.vcs.git_safe import (
    parse_porcelain_changes,
    safe_git_env,
    safe_host_git_cmd,
    snapshot_git_metadata,
    verify_git_metadata_unchanged,
)
from batuta.workers.adapters import (
    AiderWorkerAdapter,
    CodingWorkerAdapter,
    NativePatchWorkerAdapter,
    WorkerExecutionContext,
    resolve_coding_worker_adapter,
)

logger = logging.getLogger(__name__)
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _format_worker_log(stdout: str, stderr: str, *, max_chars: int = 8000) -> str:
    parts = [p.strip() for p in (stdout, stderr) if p and p.strip()]
    if not parts:
        return ""
    cleaned = _ANSI_RE.sub("", "\n".join(parts))
    if len(cleaned) <= max_chars:
        return cleaned
    return "...(truncated)...\n" + cleaned[-max_chars:]


class PatchExecutionResult(BaseModel):
    model_routing: ModelBindingMetadata
    ticket_id: str
    current_rank: int = Field(ge=1)
    attempt_number: int = Field(ge=1)
    worker_adapter: str = "aider"
    modified_files: list[str]
    added_test_files: list[str]
    spec_adherence_checklist: list[str]
    unresolved_blockers: list[str] = Field(default_factory=list)
    ready_for_verification: bool = True
    worker_log: str = ""
    discovered_insights: list[CandidateInsight] = Field(default_factory=list)
    invalidated_knowledge_ids: list[str] = Field(default_factory=list)


class HeadlessCodingHarness:
    """Wraps pluggable coding workers (auto/aider/native_patch/custom_cli) inside the sandbox."""

    def __init__(
        self,
        adapter: CodingWorkerAdapter | None = None,
        worker_mode: str | None = None,
    ) -> None:
        self.adapter = adapter
        self.worker_mode = worker_mode

    def build_implementer_prompt(
        self,
        title: str,
        description: str,
        target_files: list[str],
        hydrated_context: dict[str, Any] | None = None,
        failure_diagnostics: list[str] | None = None,
        implementation_spec: dict[str, Any] | None = None,
        test_plan: dict[str, Any] | None = None,
    ) -> str:
        sections: list[str] = [
            f"# Task: {title}",
            description.strip(),
            f"## Scope Constraint\nModify ONLY these target files (plus corresponding unit test files under `tests/`): {', '.join(target_files)}",
        ]

        if implementation_spec:
            spec_id = implementation_spec.get("spec_id", "SPEC")
            arch_summary = implementation_spec.get("architectural_summary", "")
            file_plans = implementation_spec.get("file_plans") or []
            steps = implementation_spec.get("step_by_step_instructions") or []
            spec_lines = [f"## Signed-Off ImplementationSpec ({spec_id})"]
            if arch_summary:
                spec_lines.append(arch_summary)
            if file_plans:
                spec_lines.append("### Planned File Changes")
                for fp in file_plans:
                    spec_lines.append(
                        f"- [{fp.get('action', 'MODIFY')}] {fp.get('file_path')}: "
                        f"{fp.get('responsibilities', '')}"
                    )
            if steps:
                spec_lines.append("### Step-by-Step Instructions")
                for idx, step in enumerate(steps, start=1):
                    spec_lines.append(f"{idx}. {step}")
            sections.append("\n".join(spec_lines))

        if test_plan:
            plan_id = test_plan.get("plan_id", "PLAN")
            criteria = test_plan.get("acceptance_criteria") or []
            cases = test_plan.get("test_cases") or []
            tp_lines = [f"## Signed-Off TestPlan ({plan_id})"]
            if criteria:
                tp_lines.append("### Acceptance Criteria")
                for crit in criteria:
                    tp_lines.append(f"- {crit}")
            if cases:
                tp_lines.append("### Required Test Cases")
                for tc in cases:
                    tp_lines.append(
                        f"- [{tc.get('test_type', 'UNIT')}] {tc.get('test_name')} in "
                        f"{tc.get('target_file')}: GIVEN {tc.get('given_preconditions', '')} "
                        f"WHEN {tc.get('when_action', '')} THEN {tc.get('then_expected_outcome', '')}"
                    )
            sections.append("\n".join(tp_lines))

        if hydrated_context:
            active = hydrated_context.get("active") or []
            suspect = hydrated_context.get("suspect") or []
            quirks = (hydrated_context.get("quirks_markdown") or "").strip()

            if active:
                active_lines = "\n".join(
                    f"- [ACTIVE] [{e.get('entry_id')}] ({e.get('category')}): {e.get('content')}"
                    for e in active
                )
                sections.append(f"## Active Codebase Invariants & Lessons\n{active_lines}")

            if suspect:
                suspect_lines = "\n".join(
                    f"- [SUSPECT - RE-VERIFY AGAINST CODE] [{e.get('entry_id')}]: {e.get('content')}"
                    for e in suspect
                )
                sections.append(f"## Suspect Knowledge Entries\n{suspect_lines}")

            semantic_lessons = hydrated_context.get("semantic_lessons") or []
            if semantic_lessons:
                sem_lines = "\n".join(
                    f"- [RELATED] [{e.get('entry_id')}] ({e.get('category')}): {e.get('content')}"
                    for e in semantic_lessons
                )
                sections.append(f"## Related Cross-Module Lessons\n{sem_lines}")

            if quirks:
                sections.append(f"## Repository Quirks & Gotchas\n{quirks}")

        if failure_diagnostics:
            diag_lines = "\n".join(f"- {d}" for d in failure_diagnostics)
            sections.append(
                "## Previous Verification Failures (Fix Root Causes Without Weakening Tests)\n"
                f"{diag_lines}"
            )

        return "\n\n".join(sections)

    def build_aider_command(
        self,
        target_files: list[str],
        prompt: str,
        failure_diagnostics: list[str] | None = None,
        model_name: str | None = None,
    ) -> list[str]:
        full_message = prompt
        if failure_diagnostics:
            joined_diag = "\n".join(failure_diagnostics)
            full_message = f"{prompt}\n\nFix the following verification errors:\n{joined_diag}"

        return AiderWorkerAdapter.build_command(
            target_files=target_files,
            prompt=full_message,
            model_name=model_name,
        )

    @staticmethod
    def _is_test_path(path: str) -> bool:
        norm = path.replace("\\", "/")
        parts = Path(norm).parts
        name = Path(norm).name
        if name in {"conftest.py", "__init__.py"}:
            return False
        return (
            name.startswith("test_")
            or name.endswith(
                (
                    "_test.py",
                    "_test.go",
                    "_test.rs",
                    ".test.ts",
                    ".test.tsx",
                    ".test.js",
                    ".test.jsx",
                    ".spec.ts",
                    ".spec.tsx",
                    ".spec.js",
                    ".spec.jsx",
                )
            )
            or (
                ("tests" in parts or "__tests__" in parts)
                and name.endswith((".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs"))
            )
        )

    @classmethod
    def validate_diff_scope(
        cls, modified_files: list[str], allowed_target_files: list[str]
    ) -> list[str]:
        """Returns any unauthorized modified files outside target_files (excluding test files)."""
        allowed = set(allowed_target_files)
        unauthorized = []
        for path in modified_files:
            if path in allowed or cls._is_test_path(path):
                continue
            unauthorized.append(path)
        return unauthorized

    @staticmethod
    def _collect_git_changes(workspace_path: str) -> tuple[list[str], list[str]]:
        """Returns (tracked_changed_paths, untracked_paths) relative to workspace_path."""
        return parse_porcelain_changes(workspace_path)

    def execute_patch(
        self,
        ticket_id: str,
        title: str,
        description: str,
        target_files: list[str],
        current_rank: int,
        attempt_number: int,
        sandbox_manager: SandboxManager,
        session_id: str,
        model_registry: ModelRegistry,
        proxy: ModelGatewayProxy | None = None,
        hydrated_context: dict[str, Any] | None = None,
        failure_diagnostics: list[str] | None = None,
        escalated_from_rank: int | None = None,
        implementation_spec: dict[str, Any] | None = None,
        test_plan: dict[str, Any] | None = None,
        thread_id: str | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> PatchExecutionResult:
        session = sandbox_manager.get_session(session_id)
        resolved_rank = model_registry.resolve_rank_for_agent(current_rank, "implementer_coder")
        candidates = model_registry.get_candidates(resolved_rank)
        primary_model = candidates[0]

        planned_non_delete = [
            fp["file_path"]
            for fp in (implementation_spec or {}).get("file_plans", [])
            if fp.get("file_path") and fp.get("action") != "DELETE"
        ]
        planned_all = [
            fp["file_path"]
            for fp in (implementation_spec or {}).get("file_plans", [])
            if fp.get("file_path")
        ]
        effective_target_files = list(dict.fromkeys([*target_files, *planned_non_delete]))
        allowed_scope_files = list(dict.fromkeys([*effective_target_files, *planned_all]))

        effective_mode = (
            (self.worker_mode or str(sandbox_manager.config.get("coding_worker", "auto")))
            .strip()
            .lower()
        )
        active_adapter = self.adapter or resolve_coding_worker_adapter(
            mode=effective_mode,
            driver=session.driver,
            dry_run=sandbox_manager.dry_run,
            custom_cli_config=sandbox_manager.config.get("custom_worker_cli"),
            acp_config=sandbox_manager.config.get("acp"),
            primary_provider=primary_model.provider,
        )
        if (
            not sandbox_manager.dry_run
            and primary_model.provider == "agy_cli"
            and active_adapter.name not in ("agy", "acp")
        ):
            raise RuntimeError(
                f"Coding worker '{active_adapter.name}' cannot use local agy_cli endpoints "
                "(Antigravity Terms of Use Section 6(b) prohibits repurposing `agy` as a raw "
                "inference backend for external coding loops like aider or native_patch). "
                "Set coding_worker='agy', 'acp', or 'auto' instead."
            )

        host_direct_adapter = active_adapter.name in ("native_patch", "agy", "acp")
        extra_env: dict[str, str] = {}
        if proxy is not None and not host_direct_adapter and primary_model.provider != "agy_cli":
            sandbox_manager.set_proxy(proxy)
            token = proxy.set_session_routing(
                session_id=session_id,
                rank=current_rank,
                escalated_from_rank=escalated_from_rank,
                agent_name="implementer_coder",
                token=session.proxy_token,
                ticket_id=ticket_id,
                thread_id=thread_id or f"batuta-{ticket_id}",
            )
            session.proxy_token = token
            container_url, host_url = parse_proxy_url(tcp_port=proxy.bound_tcp_port)
            has_unix_socket = proxy.socket_path is not None and proxy.socket_path.exists()
            if (
                not sandbox_manager.dry_run
                and session.driver == "docker"
                and not has_unix_socket
            ):
                raise RuntimeError(
                    "Docker sandbox runs with --network=none and requires the host Unix "
                    "proxy socket (AF_UNIX), which is unavailable on this platform. "
                    "Use coding_worker='native_patch', WSL2/Linux, or --driver arapuca_process."
                )
            use_host_url = session.driver == "arapuca_process" or not has_unix_socket
            proxy_url = host_url if use_host_url else container_url
            extra_env["OPENAI_API_BASE"] = proxy_url
            extra_env["OPENAI_BASE_URL"] = proxy_url
            extra_env["OPENAI_API_KEY"] = token

        prompt = self.build_implementer_prompt(
            title=title,
            description=description,
            target_files=effective_target_files,
            hydrated_context=hydrated_context,
            failure_diagnostics=failure_diagnostics,
            implementation_spec=implementation_spec,
            test_plan=test_plan,
        )
        worker_ctx = WorkerExecutionContext(
            ticket_id=ticket_id,
            session_id=session_id,
            workspace_path=session.workspace_path,
            driver=session.driver,
            target_files=effective_target_files,
            prompt=prompt,
            current_rank=current_rank,
            escalated_from_rank=escalated_from_rank,
            primary_model=primary_model,
            model_registry=model_registry,
            sandbox_manager=sandbox_manager,
            extra_env=extra_env,
            attempt_number=attempt_number,
            failure_diagnostics=list(failure_diagnostics or []),
            on_progress=on_progress,
            should_cancel=should_cancel,
        )

        before_git_meta = snapshot_git_metadata(session.workspace_path)
        emit_trace_log(
            "run_implementer",
            f"Starting {active_adapter.name} on {len(effective_target_files)} target file(s) "
            f"(rank={current_rank}, attempt={attempt_number}, model={primary_model.provider}/{primary_model.model})",
            category="coding",
        )
        run_outcome = active_adapter.run(worker_ctx)
        if (
            self.adapter is None
            and effective_mode == "auto"
            and run_outcome.adapter_name == "aider"
            and run_outcome.exit_code != 0
            and not sandbox_manager.dry_run
        ):
            pre_fb_tracked, pre_fb_untracked = self._collect_git_changes(session.workspace_path)
            if not pre_fb_tracked and not pre_fb_untracked:
                logger.warning(
                    "Coding worker 'aider' exited with code %s and made no changes; "
                    "falling back to native_patch adapter.",
                    run_outcome.exit_code,
                )
                emit_trace_log(
                    "run_implementer",
                    f"aider exited with code {run_outcome.exit_code} without edits; falling back to native_patch",
                    category="coding",
                    level="warn",
                )
                run_outcome = NativePatchWorkerAdapter().run(worker_ctx)
        git_tamper_errors = verify_git_metadata_unchanged(session.workspace_path, before_git_meta)
        if (
            host_direct_adapter
            and session.driver == "docker"
            and not sandbox_manager.dry_run
            and not git_tamper_errors
        ):
            sandbox_manager.align_workspace_permissions(session.workspace_path)

        checklist: list[str] = []
        if git_tamper_errors:
            # Abort immediately without running further host git commands against tampered .git
            all_changed = []
            unauthorized = []
            authorized_changes = []
            added_test_files = []
            modified_files = []
        else:
            tracked, untracked = self._collect_git_changes(session.workspace_path)
            all_changed = list(dict.fromkeys([*tracked, *untracked]))
            unauthorized = self.validate_diff_scope(all_changed, allowed_scope_files)

            tracked_set = set(tracked)
            untracked_set = set(untracked)
            ws_root = Path(session.workspace_path).resolve()
            git_env = safe_git_env()
            for bad_path in unauthorized:
                subprocess.run(
                    safe_host_git_cmd(session.workspace_path, "reset", "HEAD", "--", bad_path),
                    capture_output=True,
                    text=True,
                    env=git_env,
                    timeout=15,
                    check=False,
                )
                if bad_path in tracked_set:
                    subprocess.run(
                        safe_host_git_cmd(session.workspace_path, "checkout", "--", bad_path),
                        capture_output=True,
                        text=True,
                        env=git_env,
                        timeout=15,
                        check=False,
                    )
                if bad_path in untracked_set:
                    target = Path(session.workspace_path) / bad_path
                    if target.is_symlink():
                        if target.parent.resolve().is_relative_to(ws_root):
                            target.unlink(missing_ok=True)
                    elif target.exists():
                        resolved_target = target.resolve()
                        if resolved_target != ws_root and resolved_target.is_relative_to(ws_root):
                            if target.is_dir():
                                shutil.rmtree(target, ignore_errors=True)
                            else:
                                target.unlink(missing_ok=True)
                checklist.append(f"Reverted unauthorized edit outside target_files: {bad_path}")

            authorized_changes = [p for p in all_changed if p not in set(unauthorized)]
            added_test_files = [p for p in authorized_changes if self._is_test_path(p)]
            modified_files = [p for p in authorized_changes if p not in set(added_test_files)]

        routing = run_outcome.model_routing or (
            proxy.get_last_routing_metadata(session_id) if proxy is not None else None
        )
        if routing is None:
            routing = ModelBindingMetadata(
                requested_rank=current_rank,
                resolved_rank=max(1, min(current_rank, model_registry.max_rank)),
                max_configured_rank=model_registry.max_rank,
                resolved_provider=primary_model.provider,
                resolved_model=primary_model.model,
                fallback_index=0,
                escalated_from_rank=escalated_from_rank,
            )

        unresolved_blockers: list[str] = []
        if run_outcome.exit_code != 0:
            unresolved_blockers.append(
                f"Coding worker ({run_outcome.adapter_name}) exited with code "
                f"{run_outcome.exit_code}: {run_outcome.stderr.strip()[:400]}"
            )
        for tamper in git_tamper_errors:
            unresolved_blockers.append(f"SECURITY_BLOCKER: {tamper}")

        worker_log = _format_worker_log(run_outcome.stdout, run_outcome.stderr)
        emit_trace_log(
            "run_implementer",
            f"{run_outcome.adapter_name} finished (exit={run_outcome.exit_code}): "
            f"{len(modified_files)} modified, {len(added_test_files)} test file(s)"
            + (f", {len(unauthorized)} out-of-scope reverted" if unauthorized else ""),
            category="coding",
            level="error" if (run_outcome.exit_code != 0 or git_tamper_errors) else "info",
        )

        return PatchExecutionResult(
            model_routing=routing,
            ticket_id=ticket_id,
            current_rank=current_rank,
            attempt_number=attempt_number,
            worker_adapter=run_outcome.adapter_name,
            modified_files=modified_files,
            added_test_files=added_test_files,
            spec_adherence_checklist=checklist,
            unresolved_blockers=unresolved_blockers,
            ready_for_verification=(run_outcome.exit_code == 0 and not git_tamper_errors),
            worker_log=worker_log,
            discovered_insights=run_outcome.discovered_insights,
        )
