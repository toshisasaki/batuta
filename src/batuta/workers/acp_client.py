from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from batuta import __version__ as BATUTA_VERSION
from batuta.gateway.agy_runner import (
    AgyCliError,
    AgyComplianceError,
    AgyTurnGuard,
    _classify_agy_failure,
    _get_sync_semaphore,
    _kill_process_group_async,
    _make_unique_log_path,
)
from batuta.security import resolve_repo_path

logger = logging.getLogger(__name__)

AcpSessionMode = Literal["accept-edits", "auto", "default"]

_FORBIDDEN_AGY_ACP_FLAGS = (
    "--override_user_agent_name",
    "--override-user-agent-name",
    "--cloud_code_endpoint",
    "--cloud-code-endpoint",
)

_TEST_FILE_SUFFIXES = (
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

_HIGH_RISK_CMD_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|\s)git\s+push\b", re.IGNORECASE),
    re.compile(r"(?:^|\s)rm\s+-[a-z]*r[a-z]*f[a-z]*\s+/(?:\s|$)", re.IGNORECASE),
    re.compile(r"(?:^|\s)(?:curl|wget|ssh|scp|sftp|nc|ncat|netcat)\b", re.IGNORECASE),
    re.compile(r"(?:^|\s)(?:printenv|env)(?:\s|$|\|)", re.IGNORECASE),
    re.compile(r"\.gemini(?:/|\\|$)", re.IGNORECASE),
    re.compile(r"\.git/(?:hooks|config)\b", re.IGNORECASE),
    re.compile(r"~?/.ssh\b", re.IGNORECASE),
)

_CREDENTIAL_PATH_RE = re.compile(
    r"(?:^|[\\/])(?:\.gemini|\.ssh|\.aws|\.config[\\/]gh)(?:[\\/]|$)", re.IGNORECASE
)

_MODE_ALIASES: dict[str, tuple[str, ...]] = {
    "accept-edits": ("accept-edits", "accept_edits", "autoEdit", "auto_edit", "auto-edit"),
    "auto": ("auto", "yolo", "full-auto"),
    "default": ("default", "ask"),
    "plan": ("plan", "read-only", "readonly"),
}


def is_agy_acp_command(command: Sequence[str], *, agy_binary: str = "agy") -> bool:
    """Returns True if an ACP command list invokes the local Antigravity CLI (`agy`)."""
    if not command:
        return False
    first_name = Path(command[0]).name.lower()
    configured_name = Path(agy_binary).name.lower() if agy_binary else "agy"
    if first_name in {"agy", "agy.exe", configured_name}:
        return True
    return len(command) >= 2 and first_name.startswith("agy") and command[1] == "acp"


def _validate_no_forbidden_agy_flags(command: Sequence[str]) -> None:
    if not is_agy_acp_command(command):
        return
    for idx, token in enumerate(command):
        low = token.strip().lower()
        for forbidden in _FORBIDDEN_AGY_ACP_FLAGS:
            if low == forbidden or low.startswith(f"{forbidden}="):
                raise AgyComplianceError(
                    f"Forbidden flag '{token}' in agy acp command "
                    "(Antigravity Terms of Use Section 6 prohibits spoofing client headers or "
                    "overriding official Antigravity runtime endpoints)."
                )
        if low == "--include-default-customizations=false":
            raise AgyComplianceError(
                "Disabling default customizations/tools (`--include-default-customizations=false`) "
                "on `agy acp` is prohibited under Antigravity Terms of Use Section 6(b)."
            )
        if (
            low == "--include-default-customizations"
            and idx + 1 < len(command)
            and command[idx + 1].strip().lower() == "false"
        ):
            raise AgyComplianceError(
                "Disabling default customizations/tools (`--include-default-customizations false`) "
                "on `agy acp` is prohibited under Antigravity Terms of Use Section 6(b)."
            )


class AcpConfig(BaseModel):
    """Runtime settings for Agent Client Protocol (`agy acp` or compatible ACP coding agents)."""

    command: list[str] = Field(default_factory=lambda: ["agy", "acp"])
    use_sandbox: bool = True
    session_mode: AcpSessionMode = "accept-edits"
    dangerously_skip_permissions: bool = False
    process_per_session: bool = False
    max_concurrent_calls: int = Field(default=1, ge=1, le=4)
    cooldown_seconds: float = Field(default=2.0, ge=0.0, le=60.0)
    startup_timeout_seconds: int = Field(default=30, ge=5)
    turn_timeout_seconds: int = Field(default=600, ge=30)
    kill_grace_seconds: int = Field(default=15, ge=1)
    max_line_bytes: int = Field(default=10 * 1024 * 1024, ge=65536)
    reuse_session_across_retries: bool = True
    log_dir: str = ".batuta/logs/acp"

    @model_validator(mode="after")
    def _validate_command(self) -> AcpConfig:
        if not self.command or not str(self.command[0]).strip():
            raise ValueError("acp.command must be a non-empty command list")
        _validate_no_forbidden_agy_flags(self.command)
        return self


def build_acp_command(
    config: AcpConfig,
    *,
    log_file: Path,
    agent: str | None = None,
) -> list[str]:
    """Builds hardened argv for launching an ACP stdio server (never stripping built-in tools)."""
    _validate_no_forbidden_agy_flags(config.command)
    cmd = list(config.command)
    if is_agy_acp_command(cmd):
        if "--stdio" not in cmd:
            cmd.append("--stdio")
        if "--log-file" not in cmd and "--cli_log_file" not in cmd:
            cmd.extend(["--log-file", str(log_file)])
        if agent and agent.strip() and "--agent" not in cmd:
            cmd.extend(["--agent", agent.strip()])
        if config.process_per_session and "--process-per-session" not in cmd:
            cmd.append("--process-per-session")
        if config.dangerously_skip_permissions:
            if "--dangerously-skip-permissions" not in cmd:
                cmd.append("--dangerously-skip-permissions")
        elif config.use_sandbox and "--sandbox" not in cmd:
            cmd.append("--sandbox")
    return cmd


class AcpTurnResult(BaseModel):
    """Normalized outcome of a single ACP `session/prompt` coding turn."""

    session_id: str
    stop_reason: str = "end_turn"
    response_text: str = ""
    usage: dict[str, int] = Field(default_factory=dict)
    permission_decisions: list[dict[str, str]] = Field(default_factory=list)
    updates_received: int = 0
    cancelled: bool = False
    log_file: str = ""


def _is_test_path(path: str) -> bool:
    norm = path.replace("\\", "/")
    parts = Path(norm).parts
    name = Path(norm).name
    if name in {"conftest.py", "__init__.py"}:
        return False
    return (
        name.startswith("test_")
        or name.endswith(_TEST_FILE_SUFFIXES)
        or (
            ("tests" in parts or "__tests__" in parts)
            and name.endswith((".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs"))
        )
    )


class AcpSafetyPolicy:
    """Pre-execution ACP `session/request_permission` evaluator keeping built-in tools enabled.

    Approves normal workspace reads, searches, in-scope file edits, test files, and safe sandboxed
    dev/test commands; denies only unsafe actions (`.git/` mutations, workspace/symlink escapes,
    out-of-scope file writes, `~/.gemini/` credential access, or exfiltration/destructive commands).
    """

    def __init__(
        self,
        workspace_root: Path,
        allowed_target_files: Sequence[str],
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.allowed_targets = {
            p.replace("\\", "/").lstrip("./") for p in allowed_target_files if p
        }
        self.decisions: list[dict[str, str]] = []

    @staticmethod
    def _extract_paths(tool_call: dict[str, Any]) -> list[str]:
        paths: list[str] = []
        for loc in tool_call.get("locations") or []:
            if isinstance(loc, dict) and loc.get("path"):
                paths.append(str(loc["path"]))
        raw_input = tool_call.get("rawInput")
        if isinstance(raw_input, dict):
            for key in ("path", "file_path", "filePath", "target_file", "targetFile", "dest"):
                val = raw_input.get(key)
                if isinstance(val, str) and val.strip():
                    paths.append(val.strip())
            multi = raw_input.get("paths") or raw_input.get("files")
            if isinstance(multi, list):
                for item in multi:
                    if isinstance(item, str) and item.strip():
                        paths.append(item.strip())
        return list(dict.fromkeys(paths))

    @staticmethod
    def _extract_command(tool_call: dict[str, Any]) -> str:
        raw_input = tool_call.get("rawInput")
        if isinstance(raw_input, dict):
            for key in ("command", "cmd", "commandLine", "command_line"):
                val = raw_input.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
                if isinstance(val, list) and val:
                    return " ".join(str(x) for x in val)
        return ""

    def _to_relative_workspace_path(self, raw_path: str) -> str:
        candidate = Path(raw_path)
        if candidate.is_absolute():
            resolved = candidate.resolve()
            if not resolved.is_relative_to(self.workspace_root):
                raise ValueError(f"Absolute path outside workspace: {raw_path}")
            rel = resolved.relative_to(self.workspace_root).as_posix()
        else:
            rel = raw_path.replace("\\", "/").lstrip("./")
        resolved_checked = resolve_repo_path(
            self.workspace_root,
            rel,
            allow_git=False,
            reject_symlinks=True,
        )
        return resolved_checked.relative_to(self.workspace_root).as_posix()

    def evaluate(self, params: dict[str, Any]) -> tuple[bool, str]:
        raw_tc = params.get("toolCall")
        tool_call: dict[str, Any] = raw_tc if isinstance(raw_tc, dict) else params
        kind = str(tool_call.get("kind") or "").strip().lower()
        title = str(tool_call.get("title") or tool_call.get("toolName") or "").strip()
        title_low = title.lower()
        paths = self._extract_paths(tool_call)
        command = self._extract_command(tool_call)

        # 1. Never allow touching host credential / Antigravity auth directories
        for raw_p in paths:
            if _CREDENTIAL_PATH_RE.search(raw_p):
                return self._record(False, title or kind, f"Blocked credential path: {raw_p}")

        # 2. Evaluate shell/terminal execution requests
        is_exec = kind in ("execute", "command", "terminal", "shell") or bool(command)
        if is_exec:
            cmd_to_check = command or title
            for pat in _HIGH_RISK_CMD_PATTERNS:
                if pat.search(cmd_to_check):
                    return self._record(
                        False,
                        title or "execute",
                        f"Blocked high-risk command matching {pat.pattern}",
                    )
            return self._record(True, title or "execute", "Allowed sandboxed workspace command")

        # 3. Evaluate mutating file operations against target_files + test files + .git protection
        is_mutating = kind in ("edit", "write", "delete", "move", "create") or any(
            word in title_low for word in ("write", "edit", "delete", "patch", "replace", "remove")
        )
        if is_mutating:
            if not paths:
                return self._record(True, title or kind, "Allowed workspace edit (no explicit path)")
            for raw_p in paths:
                try:
                    rel = self._to_relative_workspace_path(raw_p)
                except ValueError as exc:
                    return self._record(False, title or kind, f"Blocked unsafe path {raw_p}: {exc}")
                if self.allowed_targets and rel not in self.allowed_targets and not _is_test_path(rel):
                    return self._record(
                        False,
                        title or kind,
                        f"Blocked out-of-scope edit to '{rel}' (outside target_files)",
                    )
            return self._record(True, title or kind, "Allowed in-scope workspace edit")

        # 4. Read / search / think tools stay enabled (only blocking escapes to sensitive paths)
        for raw_p in paths:
            candidate = Path(raw_p)
            if candidate.is_absolute():
                resolved = candidate.resolve()
                if not resolved.is_relative_to(self.workspace_root):
                    return self._record(
                        False, title or kind, f"Blocked read outside workspace: {raw_p}"
                    )
        return self._record(True, title or kind or "tool", "Allowed workspace tool call")

    def _record(self, allow: bool, tool: str, reason: str) -> tuple[bool, str]:
        self.decisions.append(
            {
                "decision": "ALLOW" if allow else "DENY",
                "tool": tool[:120],
                "reason": reason[:240],
            }
        )
        return allow, reason

    @staticmethod
    def select_option_id(options: Sequence[dict[str, Any]], *, allow: bool) -> str | None:
        preferred = (
            ("allow_once", "allow_always") if allow else ("reject_once", "reject_always")
        )
        for want_kind in preferred:
            for opt in options:
                if str(opt.get("kind") or "").strip().lower() == want_kind and opt.get("optionId"):
                    return str(opt["optionId"])
        needle = "allow" if allow else "reject"
        for opt in options:
            opt_id = str(opt.get("optionId") or "")
            kind = str(opt.get("kind") or "").lower()
            name = str(opt.get("name") or "").lower()
            if opt_id and (needle in kind or needle in opt_id.lower() or needle in name):
                return opt_id
        if options and options[0].get("optionId"):
            return str(options[0]["optionId"])
        return None


@dataclass
class _ActiveTurnState:
    text_parts: list[str] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    updates_received: int = 0
    safety_policy: AcpSafetyPolicy | None = None
    on_progress: Callable[[dict[str, Any]], None] | None = None
    last_progress_mono: float = 0.0


class AcpStdioClient:
    """Async newline-delimited JSON-RPC 2.0 client driving an unmodified ACP stdio subprocess."""

    def __init__(
        self,
        config: AcpConfig,
        *,
        workspace_path: Path,
        agent: str | None = None,
        label: str = "acp",
    ) -> None:
        self.config = config
        self.workspace_path = Path(workspace_path).resolve()
        self.agent = agent
        self.label = label
        self.log_file = _make_unique_log_path(config.log_dir, label)

        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stderr_tail: list[str] = []
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._write_lock = asyncio.Lock()
        self._active_turn: _ActiveTurnState | None = None
        self._closed = False

    @property
    def is_alive(self) -> bool:
        return (
            not self._closed
            and self._proc is not None
            and self._proc.returncode is None
        )

    async def start(self) -> dict[str, Any]:
        if not self.workspace_path.is_dir():
            raise AgyCliError(
                f"ACP worker requires an existing repository workspace: {self.workspace_path}",
                error_kind="invalid_workspace",
                returncode=2,
            )
        binary = self.config.command[0]
        if shutil.which(binary) is None and not Path(binary).is_file():
            raise AgyCliError(
                f"ACP binary '{binary}' not found in PATH",
                error_kind="missing_binary",
                returncode=127,
            )

        cmd = build_acp_command(self.config, log_file=self.log_file, agent=self.agent)
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(self.workspace_path),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=self.config.max_line_bytes,
                start_new_session=(os.name == "posix"),
            )
        except OSError as exc:
            raise AgyCliError(
                f"Failed to launch ACP server `{binary}`: {exc}",
                error_kind="missing_binary",
                returncode=127,
                log_file=str(self.log_file),
            ) from exc

        self._reader_task = asyncio.create_task(self._reader_loop())
        self._stderr_task = asyncio.create_task(self._drain_stderr())

        return await self._send_request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "batuta", "version": BATUTA_VERSION},
            },
            timeout=self.config.startup_timeout_seconds,
        )

    async def new_session(self) -> tuple[str, dict[str, Any]]:
        res = await self._send_request(
            "session/new",
            {"cwd": str(self.workspace_path), "mcpServers": []},
            timeout=self.config.startup_timeout_seconds,
        )
        session_id = str(res.get("sessionId") or res.get("session_id") or "").strip()
        if not session_id:
            raise AgyCliError(
                f"ACP session/new did not return a sessionId: {res}",
                error_kind="acp_protocol_error",
                returncode=1,
                log_file=str(self.log_file),
            )
        return session_id, res

    async def configure_session(
        self,
        session_id: str,
        session_meta: dict[str, Any],
        *,
        mode: str | None = None,
        model: str | None = None,
        effort: str | None = None,
    ) -> None:
        """Applies native ACP `session/set_mode` and advertised `session/set_config_option`."""
        # 1. Mode via session/set_mode when advertised in session_meta["modes"]
        mode_applied = False
        if mode:
            modes_block = session_meta.get("modes")
            available_modes: list[str] = []
            if isinstance(modes_block, dict):
                for item in modes_block.get("availableModes") or []:
                    if isinstance(item, dict) and item.get("id"):
                        available_modes.append(str(item["id"]))
                    elif isinstance(item, str):
                        available_modes.append(item)
            aliases = _MODE_ALIASES.get(mode, (mode,))
            matched_mode = next(
                (avail for alias in aliases for avail in available_modes if avail.lower() == alias.lower()),
                None,
            )
            if matched_mode:
                try:
                    await self._send_request(
                        "session/set_mode",
                        {"sessionId": session_id, "modeId": matched_mode},
                        timeout=15,
                    )
                    mode_applied = True
                except AgyCliError as exc:
                    logger.debug("ACP session/set_mode(%s) ignored: %s", matched_mode, exc)

        # 2. Config options advertised by session/new (`configOptions`)
        config_options = session_meta.get("configOptions")
        if not isinstance(config_options, list):
            return

        desired: dict[str, str | None] = {
            "mode": None if mode_applied else mode,
            "model": None if (not model or model.strip().lower() == "default") else model.strip(),
            "effort": effort,
            "reasoning_effort": effort,
        }
        for opt in config_options:
            if not isinstance(opt, dict):
                continue
            config_id = str(opt.get("id") or "").strip()
            category = str(opt.get("category") or config_id).strip().lower()
            target_val = desired.get(category) or desired.get(config_id.lower())
            if not config_id or not target_val:
                continue
            allowed_vals = self._extract_option_values(opt.get("options"))
            candidate_vals = _MODE_ALIASES.get(target_val, (target_val,)) if category == "mode" else (target_val,)
            matched_val = (
                next(
                    (av for cv in candidate_vals for av in allowed_vals if av.lower() == cv.lower()),
                    None,
                )
                if allowed_vals
                else target_val
            )
            if not matched_val:
                continue
            try:
                await self._send_request(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": config_id, "value": matched_val},
                    timeout=15,
                )
            except AgyCliError as exc:
                logger.debug(
                    "ACP session/set_config_option(%s=%s) ignored: %s", config_id, matched_val, exc
                )

    @staticmethod
    def _extract_option_values(raw_opts: Any) -> list[str]:
        out: list[str] = []
        if not isinstance(raw_opts, list):
            return out
        for item in raw_opts:
            if isinstance(item, dict):
                if item.get("value") is not None:
                    out.append(str(item["value"]))
                elif item.get("id") is not None:
                    out.append(str(item["id"]))
                if isinstance(item.get("options"), list):
                    out.extend(AcpStdioClient._extract_option_values(item["options"]))
            elif isinstance(item, str):
                out.append(item)
        return out

    async def prompt_turn(
        self,
        *,
        session_id: str,
        prompt: str,
        safety_policy: AcpSafetyPolicy,
        timeout_seconds: int | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> AcpTurnResult:
        eff_timeout = timeout_seconds or self.config.turn_timeout_seconds
        turn_state = _ActiveTurnState(safety_policy=safety_policy, on_progress=on_progress)
        self._active_turn = turn_state
        cancelled = False

        prompt_task = asyncio.create_task(
            self._send_request(
                "session/prompt",
                {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": prompt}],
                },
                timeout=eff_timeout + self.config.kill_grace_seconds,
            )
        )
        deadline = time.monotonic() + eff_timeout
        try:
            while not prompt_task.done():
                now = time.monotonic()
                if now >= deadline:
                    cancelled = True
                    await self._send_cancel(session_id)
                    try:
                        await asyncio.wait_for(prompt_task, timeout=self.config.kill_grace_seconds)
                    except (TimeoutError, Exception):
                        prompt_task.cancel()
                        await self.close()
                    raise AgyCliError(
                        f"ACP session timed out after {eff_timeout}s. Log: {self.log_file}",
                        error_kind="timeout",
                        returncode=124,
                        log_file=str(self.log_file),
                    )
                if should_cancel is not None and should_cancel():
                    cancelled = True
                    await self._send_cancel(session_id)
                    try:
                        res = await asyncio.wait_for(
                            prompt_task, timeout=self.config.kill_grace_seconds
                        )
                        return self._build_turn_result(
                            session_id, res, turn_state, cancelled=True
                        )
                    except (TimeoutError, Exception):
                        prompt_task.cancel()
                        await self.close()
                        return AcpTurnResult(
                            session_id=session_id,
                            stop_reason="cancelled",
                            response_text="".join(turn_state.text_parts).strip(),
                            usage=dict(turn_state.usage),
                            permission_decisions=list(safety_policy.decisions),
                            updates_received=turn_state.updates_received,
                            cancelled=True,
                            log_file=str(self.log_file),
                        )
                done, _ = await asyncio.wait({prompt_task}, timeout=0.2)
                if done:
                    break

            res = await prompt_task
            return self._build_turn_result(session_id, res, turn_state, cancelled=cancelled)
        finally:
            self._active_turn = None

    def _build_turn_result(
        self,
        session_id: str,
        res: dict[str, Any],
        turn_state: _ActiveTurnState,
        *,
        cancelled: bool,
    ) -> AcpTurnResult:
        usage = dict(turn_state.usage)
        raw_usage = res.get("usage")
        if isinstance(raw_usage, dict):
            prompt_t = int(raw_usage.get("inputTokens") or raw_usage.get("input_tokens") or raw_usage.get("prompt_tokens") or 0)
            comp_t = int(raw_usage.get("outputTokens") or raw_usage.get("output_tokens") or raw_usage.get("completion_tokens") or 0)
            total_t = int(raw_usage.get("totalTokens") or raw_usage.get("total_tokens") or (prompt_t + comp_t))
            usage = {
                "prompt_tokens": prompt_t,
                "completion_tokens": comp_t,
                "total_tokens": total_t,
            }
        stop_reason = str(res.get("stopReason") or res.get("stop_reason") or "end_turn")
        return AcpTurnResult(
            session_id=session_id,
            stop_reason=stop_reason,
            response_text="".join(turn_state.text_parts).strip(),
            usage=usage,
            permission_decisions=list(turn_state.safety_policy.decisions)
            if turn_state.safety_policy is not None
            else [],
            updates_received=turn_state.updates_received,
            cancelled=cancelled or stop_reason == "cancelled",
            log_file=str(self.log_file),
        )

    async def _send_json(self, message: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None or self._closed:
            raise AgyCliError(
                "ACP process stdin is closed",
                error_kind="acp_closed",
                returncode=1,
                log_file=str(self.log_file),
            )
        encoded = (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(encoded)
            await self._proc.stdin.drain()

    async def _send_cancel(self, session_id: str) -> None:
        try:
            await self._send_json(
                {
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": session_id},
                }
            )
        except Exception:
            pass

    async def _send_request(
        self, method: str, params: dict[str, Any], *, timeout: float
    ) -> dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self._send_json(
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            )
            return await asyncio.wait_for(fut, timeout=timeout)
        except TimeoutError as exc:
            raise AgyCliError(
                f"ACP request '{method}' timed out after {timeout}s. Log: {self.log_file}",
                error_kind="timeout",
                returncode=124,
                log_file=str(self.log_file),
            ) from exc
        finally:
            self._pending.pop(req_id, None)

    async def _drain_stderr(self) -> None:
        if self._proc is None or self._proc.stderr is None:
            return
        try:
            while True:
                line = await self._proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    self._stderr_tail.append(text)
                    if len(self._stderr_tail) > 50:
                        self._stderr_tail.pop(0)
        except Exception:
            pass

    async def _reader_loop(self) -> None:
        if self._proc is None or self._proc.stdout is None:
            return
        try:
            while True:
                raw_line = await self._proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug("Ignoring non-JSON line on ACP stdout: %s", line[:200])
                    continue
                if not isinstance(msg, dict):
                    continue

                if "id" in msg and "method" not in msg:
                    self._resolve_pending_response(msg)
                elif "method" in msg and "id" in msg:
                    await self._handle_server_request(msg)
                elif "method" in msg:
                    self._handle_notification(msg)
        except Exception as exc:
            logger.debug("ACP reader loop exited: %s", exc)
        finally:
            stderr_summary = "\n".join(self._stderr_tail[-10:])
            err_kind, status_code = _classify_agy_failure(
                returncode=int(self._proc.returncode or 1) if self._proc else 1,
                timed_out=False,
                stderr=stderr_summary,
                log_tail="",
                fallback_kind="acp_closed",
            )
            eof_err = AgyCliError(
                f"ACP server exited unexpectedly ({err_kind}). {stderr_summary[:300]}".strip(),
                error_kind=err_kind,
                returncode=int(self._proc.returncode or 1) if self._proc else 1,
                log_file=str(self.log_file),
                status_code=status_code,
            )
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(eof_err)

    def _resolve_pending_response(self, msg: dict[str, Any]) -> None:
        req_id = msg.get("id")
        if not isinstance(req_id, int):
            return
        fut = self._pending.get(req_id)
        if fut is None or fut.done():
            return
        if "error" in msg and msg["error"] is not None:
            err_obj = msg["error"]
            err_text = (
                str(err_obj.get("message") or err_obj)
                if isinstance(err_obj, dict)
                else str(err_obj)
            )
            err_code = err_obj.get("code") if isinstance(err_obj, dict) else None
            stderr_summary = "\n".join(self._stderr_tail[-5:])
            err_kind, status_code = _classify_agy_failure(
                returncode=1,
                timed_out=False,
                stderr=f"{err_text}\n{stderr_summary}",
                log_tail="",
                fallback_kind="acp_error",
            )
            fut.set_exception(
                AgyCliError(
                    f"ACP JSON-RPC error ({err_code}): {err_text[:400]}",
                    error_kind=err_kind,
                    returncode=1,
                    log_file=str(self.log_file),
                    status_code=status_code,
                    signature_detail=err_text,
                )
            )
            return
        result = msg.get("result")
        fut.set_result(result if isinstance(result, dict) else {})

    async def _handle_server_request(self, msg: dict[str, Any]) -> None:
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        raw_params = msg.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}

        if method == "session/request_permission":
            turn = self._active_turn
            policy = turn.safety_policy if turn is not None else None
            raw_options = params.get("options")
            options: list[dict[str, Any]] = (
                [o for o in raw_options if isinstance(o, dict)]
                if isinstance(raw_options, list)
                else []
            )
            if policy is not None:
                allow, reason = policy.evaluate(params)
            else:
                allow, reason = False, "No active ACP safety policy"
            option_id = AcpSafetyPolicy.select_option_id(options, allow=allow)
            logger.debug("ACP permission request -> allow=%s option=%s (%s)", allow, option_id, reason)
            if option_id:
                outcome: dict[str, Any] = {"outcome": "selected", "optionId": option_id}
            else:
                outcome = {"outcome": "cancelled"}
            await self._send_json({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": outcome}})
            return

        await self._send_json(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unsupported ACP client method: {method}"},
            }
        )

    def _handle_notification(self, msg: dict[str, Any]) -> None:
        if msg.get("method") != "session/update":
            return
        turn = self._active_turn
        if turn is None:
            return
        raw_params = msg.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        raw_update = params.get("update")
        update: dict[str, Any] = raw_update if isinstance(raw_update, dict) else params
        turn.updates_received += 1

        update_type = str(update.get("sessionUpdate") or update.get("type") or "").strip()
        if update_type in ("agent_message_chunk", "message_chunk", "text"):
            content = update.get("content")
            if isinstance(content, dict) and isinstance(content.get("text"), str):
                turn.text_parts.append(content["text"])
            elif isinstance(content, str):
                turn.text_parts.append(content)
            elif isinstance(update.get("text"), str):
                turn.text_parts.append(update["text"])

        raw_usage = update.get("usage")
        if isinstance(raw_usage, dict):
            prompt_t = int(raw_usage.get("inputTokens") or raw_usage.get("input_tokens") or 0)
            comp_t = int(raw_usage.get("outputTokens") or raw_usage.get("output_tokens") or 0)
            total_t = int(raw_usage.get("totalTokens") or raw_usage.get("total_tokens") or (prompt_t + comp_t))
            turn.usage = {
                "prompt_tokens": prompt_t,
                "completion_tokens": comp_t,
                "total_tokens": total_t,
            }

        if turn.on_progress is not None:
            now = time.monotonic()
            is_tool_event = "tool" in update_type.lower() or "plan" in update_type.lower()
            if is_tool_event or (now - turn.last_progress_mono) >= 0.5 or turn.updates_received == 1:
                turn.last_progress_mono = now
                try:
                    turn.on_progress(
                        {
                            "source": "acp",
                            "update_type": update_type or "update",
                            "title": str(update.get("title") or "")[:160],
                            "status": str(update.get("status") or ""),
                            "updates_received": turn.updates_received,
                        }
                    )
                except Exception:
                    pass

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._proc is not None:
            if self._proc.stdin is not None:
                try:
                    self._proc.stdin.close()
                except Exception:
                    pass
            if self._proc.returncode is None:
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=2.0)
                except TimeoutError:
                    await _kill_process_group_async(self._proc)
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass


@dataclass
class _PooledAcpSession:
    client: AcpStdioClient
    session_id: str
    workspace_path: Path
    model_key: tuple[str | None, str | None, str | None]


class AcpSessionPool:
    """Thread-safe pool managing persistent ACP sessions on a dedicated asyncio worker loop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._sessions: dict[str, _PooledAcpSession] = {}
        self._last_turn_ended_mono: float | None = None

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and self._loop.is_running():
                return self._loop
            loop = asyncio.new_event_loop()
            ready = threading.Event()

            def _run() -> None:
                asyncio.set_event_loop(loop)
                ready.set()
                loop.run_forever()

            thread = threading.Thread(target=_run, name="batuta-acp-loop", daemon=True)
            thread.start()
            ready.wait(timeout=5.0)
            self._loop = loop
            self._thread = thread
            return loop

    def has_warm_session(self, sandbox_session_id: str, workspace_path: Path) -> bool:
        resolved = Path(workspace_path).resolve()
        with self._lock:
            entry = self._sessions.get(sandbox_session_id)
            return (
                entry is not None
                and entry.client.is_alive
                and entry.workspace_path == resolved
            )

    def run_turn(
        self,
        *,
        sandbox_session_id: str,
        workspace_path: Path,
        prompt: str,
        config: AcpConfig,
        safety_policy: AcpSafetyPolicy,
        model: str | None = None,
        effort: str | None = None,
        agent: str | None = None,
        ticket_id: str | None = None,
        turn_guard: AgyTurnGuard | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> AcpTurnResult:
        loop = self._ensure_loop()
        sem = _get_sync_semaphore(config.max_concurrent_calls)
        with sem:
            if turn_guard is not None:
                wait_s = turn_guard.check_and_reserve_turn(ticket_id=ticket_id)
            else:
                wait_s = 0.0
                if self._last_turn_ended_mono is not None and config.cooldown_seconds > 0:
                    elapsed = time.monotonic() - self._last_turn_ended_mono
                    if elapsed < config.cooldown_seconds:
                        wait_s = config.cooldown_seconds - elapsed
            if wait_s > 0:
                time.sleep(wait_s)

            coro = self._arun_turn(
                sandbox_session_id=sandbox_session_id,
                workspace_path=Path(workspace_path).resolve(),
                prompt=prompt,
                config=config,
                safety_policy=safety_policy,
                model=model,
                effort=effort,
                agent=agent,
                on_progress=on_progress,
                should_cancel=should_cancel,
            )
            future = asyncio.run_coroutine_threadsafe(coro, loop)
            try:
                res = future.result()
            except AgyCliError as exc:
                self._last_turn_ended_mono = time.monotonic()
                if turn_guard is not None:
                    turn_guard.record_turn_outcome(
                        ok=False, error_kind=exc.error_kind, detail=exc.signature_detail
                    )
                raise
            except Exception as exc:
                self._last_turn_ended_mono = time.monotonic()
                if turn_guard is not None:
                    turn_guard.record_turn_outcome(
                        ok=False, error_kind="acp_error", detail=str(exc)
                    )
                raise
            self._last_turn_ended_mono = time.monotonic()
            if turn_guard is not None:
                turn_guard.record_turn_outcome(ok=True)
            return res

    async def _arun_turn(
        self,
        *,
        sandbox_session_id: str,
        workspace_path: Path,
        prompt: str,
        config: AcpConfig,
        safety_policy: AcpSafetyPolicy,
        model: str | None,
        effort: str | None,
        agent: str | None,
        on_progress: Callable[[dict[str, Any]], None] | None,
        should_cancel: Callable[[], bool] | None,
    ) -> AcpTurnResult:
        desired_key = (model, effort, agent)
        with self._lock:
            existing = self._sessions.get(sandbox_session_id)

        if (
            existing is not None
            and config.reuse_session_across_retries
            and existing.client.is_alive
            and existing.workspace_path == workspace_path
            and existing.model_key == desired_key
        ):
            client = existing.client
            session_id = existing.session_id
        else:
            if existing is not None:
                await existing.client.close()
                with self._lock:
                    self._sessions.pop(sandbox_session_id, None)
            client = AcpStdioClient(
                config,
                workspace_path=workspace_path,
                agent=agent,
                label=f"acp-{sandbox_session_id}",
            )
            await client.start()
            session_id, session_meta = await client.new_session()
            await client.configure_session(
                session_id,
                session_meta,
                mode=config.session_mode,
                model=model,
                effort=effort,
            )
            if config.reuse_session_across_retries:
                with self._lock:
                    self._sessions[sandbox_session_id] = _PooledAcpSession(
                        client=client,
                        session_id=session_id,
                        workspace_path=workspace_path,
                        model_key=desired_key,
                    )

        try:
            result = await client.prompt_turn(
                session_id=session_id,
                prompt=prompt,
                safety_policy=safety_policy,
                timeout_seconds=config.turn_timeout_seconds,
                on_progress=on_progress,
                should_cancel=should_cancel,
            )
        except Exception:
            await client.close()
            with self._lock:
                self._sessions.pop(sandbox_session_id, None)
            raise

        if not config.reuse_session_across_retries or result.cancelled:
            await client.close()
            with self._lock:
                self._sessions.pop(sandbox_session_id, None)
        return result

    def close_session(self, sandbox_session_id: str) -> None:
        with self._lock:
            entry = self._sessions.pop(sandbox_session_id, None)
            loop = self._loop
        if entry is not None and loop is not None and loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(entry.client.close(), loop)
            try:
                fut.result(timeout=5.0)
            except Exception:
                pass

    def close_all(self) -> None:
        with self._lock:
            entries = list(self._sessions.values())
            self._sessions.clear()
            loop = self._loop
            thread = self._thread
            self._loop = None
            self._thread = None
        if loop is not None and loop.is_running():
            async def _close_entries() -> None:
                for entry in entries:
                    try:
                        await entry.client.close()
                    except Exception:
                        pass

            fut = asyncio.run_coroutine_threadsafe(_close_entries(), loop)
            try:
                fut.result(timeout=8.0)
            except Exception:
                pass
            loop.call_soon_threadsafe(loop.stop)
            if thread is not None and thread.is_alive():
                thread.join(timeout=3.0)


_DEFAULT_ACP_POOL = AcpSessionPool()


def get_default_acp_pool() -> AcpSessionPool:
    return _DEFAULT_ACP_POOL
