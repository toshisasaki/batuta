from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

logger = logging.getLogger(__name__)

AgyEffort = Literal["low", "medium", "high", "xhigh", "max"]
AgyPermissionMode = Literal["accept-edits", "auto", "dangerously-skip-permissions"]
AgyToolPermission = Literal["proceed-in-sandbox", "request-review", "always-proceed"]

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_DEFAULT_EFFORT_BY_RANK: dict[int, AgyEffort] = {
    1: "low",
    2: "medium",
    3: "high",
    4: "xhigh",
}

_AUTH_ERROR_MARKERS = (
    "not authenticated",
    "unauthenticated",
    "please sign in",
    "sign in",
    "login required",
    "auth expired",
    "token expired",
    "invalid credentials",
    "unauthorized",
)
_FORBIDDEN_ERROR_MARKERS = (
    "403",
    "forbidden",
    "permission_denied",
    "account suspended",
    "access suspended",
    "terms of service",
    "terms of use",
)
_QUOTA_ERROR_MARKERS = (
    "quota",
    "rate limit",
    "rate_limit",
    "429",
    "too many requests",
    "resource exhausted",
    "resource_exhausted",
)
_INVALID_MODEL_MARKERS = (
    "unknown model",
    "invalid model",
    "model not found",
    "unsupported model",
    "not available for this account",
)

_SYNC_SEMAPHORE_LOCK = threading.Lock()
_SYNC_SEMAPHORES: dict[int, threading.BoundedSemaphore] = {}


def _get_sync_semaphore(limit: int) -> threading.BoundedSemaphore:
    effective = max(1, int(limit))
    with _SYNC_SEMAPHORE_LOCK:
        sem = _SYNC_SEMAPHORES.get(effective)
        if sem is None:
            sem = threading.BoundedSemaphore(effective)
            _SYNC_SEMAPHORES[effective] = sem
        return sem


class AgyComplianceError(ValueError):
    """Raised when an invocation would violate Antigravity Terms of Use Section 6 guardrails."""


class AgyTurnGuard:
    """Thread-safe sequential cooldown, per-ticket/daily turn caps, and failure breaker for `agy`."""

    def __init__(self, config: AgyRuntimeConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._last_turn_ended_mono: float | None = None
        self._ticket_turns: dict[str, int] = {}
        self._daily_turn_timestamps: list[float] = []
        self._consecutive_errors: int = 0
        self._halted_reason: str | None = None

    def _prune_daily_locked(self, now_wall: float) -> None:
        cutoff = now_wall - 86400.0
        self._daily_turn_timestamps = [ts for ts in self._daily_turn_timestamps if ts >= cutoff]

    def reset_halt(self) -> None:
        with self._lock:
            self._consecutive_errors = 0
            self._halted_reason = None

    def check_and_reserve_turn(self, ticket_id: str | None = None) -> float:
        """Validates turn/daily/consecutive-error caps and returns cooldown sleep seconds needed."""
        from batuta.governance.circuit_breaker import CircuitBreakerTrippedError

        tid = ticket_id or "global"
        now_wall = time.time()
        now_mono = time.monotonic()
        with self._lock:
            if self._halted_reason is not None:
                raise AgyCliError(
                    f"Local agy runner halted to protect account standing: {self._halted_reason}",
                    error_kind="halted",
                    returncode=1,
                )
            self._prune_daily_locked(now_wall)
            if len(self._daily_turn_timestamps) >= self.config.max_daily_turns:
                raise CircuitBreakerTrippedError(
                    ticket_id=tid,
                    reason="MAX_DAILY_AGY_TURNS",
                    observed_value=float(len(self._daily_turn_timestamps)),
                    limit_value=float(self.config.max_daily_turns),
                )
            ticket_count = self._ticket_turns.get(tid, 0)
            if ticket_id and ticket_count >= self.config.max_turns_per_ticket:
                raise CircuitBreakerTrippedError(
                    ticket_id=tid,
                    reason="MAX_AGY_TURNS",
                    observed_value=float(ticket_count),
                    limit_value=float(self.config.max_turns_per_ticket),
                )
            wait_s = 0.0
            if self._last_turn_ended_mono is not None and self.config.cooldown_seconds > 0:
                elapsed = now_mono - self._last_turn_ended_mono
                if elapsed < self.config.cooldown_seconds:
                    wait_s = self.config.cooldown_seconds - elapsed
            self._daily_turn_timestamps.append(now_wall)
            if ticket_id:
                self._ticket_turns[tid] = ticket_count + 1
            return wait_s

    def record_turn_outcome(self, *, ok: bool, error_kind: str = "", detail: str = "") -> None:
        with self._lock:
            self._last_turn_ended_mono = time.monotonic()
            if ok:
                self._consecutive_errors = 0
                return
            if error_kind in ("forbidden", "auth_expired", "quota_exhausted"):
                self._halted_reason = f"{error_kind}: {detail[:200]}"
                return
            self._consecutive_errors += 1
            if self._consecutive_errors >= self.config.max_consecutive_errors:
                self._halted_reason = (
                    f"{self._consecutive_errors} consecutive agy errors (last: {error_kind})"
                )


class AgyRuntimeConfig(BaseModel):
    """Runtime settings governing local Antigravity CLI (`agy`) headless subagent invocations."""

    binary: str = "agy"
    planning_timeout_seconds: int = Field(default=180, ge=10)
    coding_timeout_seconds: int = Field(default=600, ge=30)
    kill_grace_seconds: int = Field(default=15, ge=1)
    max_retries: int = Field(default=2, ge=0, le=5)
    retry_backoff_seconds: float = Field(default=5.0, ge=0.0)
    max_concurrent_calls: int = Field(default=1, ge=1, le=4)
    cooldown_seconds: float = Field(default=2.0, ge=0.0, le=60.0)
    max_turns_per_ticket: int = Field(default=12, ge=1, le=50)
    max_daily_turns: int = Field(default=100, ge=1, le=1000)
    max_consecutive_errors: int = Field(default=3, ge=1, le=10)
    max_internal_subagents: int = Field(default=3, ge=1, le=10)
    permission_mode: AgyPermissionMode = "accept-edits"
    tool_permission: AgyToolPermission = "proceed-in-sandbox"
    use_sandbox: bool = True
    use_json_schema: bool = True
    agent_map: dict[str, str] = Field(default_factory=dict)
    log_dir: str = ".batuta/logs/agy"

    @model_validator(mode="before")
    @classmethod
    def _compat_legacy_timeout(cls, data: Any) -> Any:
        if isinstance(data, dict) and "planning_timeout_seconds" not in data:
            legacy = data.get("reasoning_timeout_seconds")
            if legacy is not None:
                updated = dict(data)
                updated["planning_timeout_seconds"] = legacy
                return updated
        return data


class AgyCliError(RuntimeError):
    """Structured error raised when a local `agy` CLI subagent turn fails."""

    def __init__(
        self,
        message: str,
        *,
        error_kind: str = "cli_error",
        returncode: int = 1,
        log_file: str | None = None,
        status_code: int | None = None,
        signature_detail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.error_kind = error_kind
        self.returncode = returncode
        self.log_file = log_file
        self.status_code = status_code
        self.signature_detail = signature_detail if signature_detail is not None else message


class AgyTurnResult(BaseModel):
    """Normalized outcome of a single local `agy` CLI headless subagent turn."""

    returncode: int
    timed_out: bool = False
    stdout: str = ""
    stderr: str = ""
    log_file: str = ""
    parsed_json: dict[str, Any] | None = None
    structured_output: dict[str, Any] | None = None
    response_text: str = ""
    usage: dict[str, int] = Field(default_factory=dict)
    conversation_id: str | None = None
    duration_seconds: float | None = None
    status: str = ""


def validate_agy_single_user_deployment(
    *,
    command: str,
    host: str | None = None,
    postgres_dsn: str | None = None,
    require_signed_reviewer_tokens: bool = False,
    webhooks_configured: bool = False,
    concurrency: int | None = None,
) -> None:
    """Enforces Antigravity ToS Section 6(c) and sequential consumer-account usage."""
    if concurrency is not None and int(concurrency) > 1:
        raise AgyComplianceError(
            f"Refusing to run `batuta {command}` with --concurrency={concurrency} while local "
            "`agy` / `agy acp` is enabled. Consumer Antigravity subscriptions must run "
            "sequentially (concurrency=1) to avoid hammering the backend. Omit --concurrency "
            "(defaults to 1), or authenticate with a pay-as-you-go GEMINI_API_KEY / API provider "
            "for parallel worker pools."
        )
    if host is not None and host.strip().lower() not in _LOOPBACK_HOSTS:
        raise AgyComplianceError(
            f"Refusing to run `batuta {command}` on non-loopback host '{host}' with local "
            "`agy` enabled (Antigravity Terms of Use Section 6(c) prohibits sharing or pooling "
            "an individual entitlement across multiple users). Bind to 127.0.0.1 for single-user "
            "local use, or configure API-key/Ollama models for shared deployments."
        )
    if require_signed_reviewer_tokens:
        raise AgyComplianceError(
            f"Refusing to run `batuta {command}` with `require_signed_reviewer_tokens=true` and "
            "local `agy` enabled (Antigravity Terms of Use Section 6(c) prohibits sharing an "
            "individual entitlement across multiple users). Use API-key or Ollama models for "
            "multi-reviewer deployments."
        )
    if postgres_dsn and postgres_dsn.strip():
        raise AgyComplianceError(
            f"Refusing to run `batuta {command}` against a shared PostgreSQL cluster "
            "(`--postgres-dsn` / `BATUTA_POSTGRES_DSN`) with local `agy` enabled "
            "(Antigravity Terms of Use Section 6(c) prohibits pooling an individual entitlement "
            "across shared multi-user infrastructure). Use local SQLite for single-user `agy` "
            "runs, or configure API-key/Ollama models for clustered deployments."
        )
    if webhooks_configured:
        raise AgyComplianceError(
            f"Refusing to run `batuta {command}` with inbound repository webhooks configured "
            "while local `agy` is enabled (Antigravity Terms of Use Section 6(c) prohibits "
            "sharing an individual entitlement across multiple repository contributors). Unset "
            "webhook secrets for single-user local `agy` runs, or use API-key/Ollama models."
        )


def build_local_agy_tiers(
    *,
    model_override: str | None = None,
    binary: str | None = None,
) -> list[dict[str, Any]]:
    """Builds a 4-tier N-rank routing table backed by local `agy` subagent models and effort."""

    def _ep(model: str, effort: AgyEffort) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "provider": "agy_cli",
            "model": model,
            "effort": effort,
        }
        if binary and binary != "agy":
            entry["agy_binary"] = binary
        return entry

    if model_override and model_override.strip():
        chosen = model_override.strip()
        tiers: list[dict[str, Any]] = []
        for rank in (1, 2, 3, 4):
            effort = _DEFAULT_EFFORT_BY_RANK[rank]
            fallbacks = [_ep("default", effort)] if chosen.lower() != "default" else []
            tiers.append(
                {
                    "rank": rank,
                    "primary": _ep(chosen, effort),
                    "fallbacks": fallbacks,
                }
            )
        return tiers

    return [
        {
            "rank": 1,
            "primary": _ep("gemini-4-carbon-low", "low"),
            "fallbacks": [
                _ep("default", "low"),
            ],
        },
        {
            "rank": 2,
            "primary": _ep("gemini-4-carbon-high", "medium"),
            "fallbacks": [
                _ep("gemini-4-neon-medium", "medium"),
                _ep("default", "medium"),
            ],
        },
        {
            "rank": 3,
            "primary": _ep("gemini-4-neon-high", "high"),
            "fallbacks": [
                _ep("claude-sonnet-5-5-high", "high"),
                _ep("default", "high"),
            ],
        },
        {
            "rank": 4,
            "primary": _ep("gemini-4-neon-xhigh", "xhigh"),
            "fallbacks": [
                _ep("claude-opus-5-5-high", "high"),
                _ep("default", "high"),
            ],
        },
    ]


def _collect_schema_refs(obj: Any, refs: set[str]) -> None:
    if isinstance(obj, dict):
        ref_val = obj.get("$ref")
        if isinstance(ref_val, str) and ref_val.startswith("#/$defs/"):
            refs.add(ref_val.removeprefix("#/$defs/"))
        for val in obj.values():
            _collect_schema_refs(val, refs)
    elif isinstance(obj, list):
        for item in obj:
            _collect_schema_refs(item, refs)


def build_deliverable_json_schema(
    schema_cls: type[BaseModel],
    *,
    exclude_fields: tuple[str, ...] = ("model_routing",),
) -> dict[str, Any]:
    """Builds a JSON Schema for `--json-schema`, omitting host-injected metadata fields."""
    raw_schema = dict(schema_cls.model_json_schema())
    props = dict(raw_schema.get("properties") or {})
    req = list(raw_schema.get("required") or [])
    for field_name in exclude_fields:
        props.pop(field_name, None)
        if field_name in req:
            req.remove(field_name)
    raw_schema["properties"] = props
    if req:
        raw_schema["required"] = req
    else:
        raw_schema.pop("required", None)

    raw_defs = raw_schema.get("$defs")
    if isinstance(raw_defs, dict):
        reachable: set[str] = set()
        _collect_schema_refs(props, reachable)
        frontier = list(reachable)
        while frontier:
            name = frontier.pop()
            defn = raw_defs.get(name)
            if defn is None:
                continue
            nested: set[str] = set()
            _collect_schema_refs(defn, nested)
            for dep in nested:
                if dep not in reachable:
                    reachable.add(dep)
                    frontier.append(dep)
        pruned_defs = {k: v for k, v in raw_defs.items() if k in reachable}
        if pruned_defs:
            raw_schema["$defs"] = pruned_defs
        else:
            raw_schema.pop("$defs", None)

    return raw_schema


def build_agy_command(
    *,
    binary: str = "agy",
    log_file: Path,
    timeout_seconds: int = 180,
    model: str | None = None,
    effort: AgyEffort | None = None,
    allow_edits: bool = False,
    permission_mode: AgyPermissionMode = "accept-edits",
    tool_permission: AgyToolPermission | None = "proceed-in-sandbox",
    use_sandbox: bool = True,
    agent: str | None = None,
    json_schema_path: Path | None = None,
) -> list[str]:
    """Builds hardened `agy` headless argv; prompts are passed over stdin to avoid ARG_MAX hazards.

    Read-only planning/review subagents run with `--mode plan` (and `--sandbox`), while coding
    subagents run with `--mode accept-edits`/`auto` (and `--sandbox`) or opt-in VM bypass.
    When `--sandbox` is active, an ephemeral `--settings '{"toolPermission": ...}'` override is
    passed so `agy` can run its own built-in tools inside its sandbox without print-mode
    soft-denying and cancelling the cascade (Antigravity ToS Section 6(b) compliant).
    """
    cmd: list[str] = [
        binary,
        "--input-format",
        "text",
        "--output-format",
        "json",
    ]
    # Note: `agy` warns that `--mode plan` has no effect when `--disable-slash-commands` is set,
    # so only pass `--disable-slash-commands` for non-plan coding turns.
    if allow_edits:
        cmd.append("--disable-slash-commands")
    cmd.extend(
        [
            "--print-timeout",
            f"{max(1, int(timeout_seconds))}s",
            "--log-file",
            str(log_file),
        ]
    )
    if model and model.strip() and model.strip().lower() != "default":
        cmd.extend(["--model", model.strip()])
    if effort:
        cmd.extend(["--effort", effort])
    if agent and agent.strip():
        cmd.extend(["--agent", agent.strip()])
    if json_schema_path is not None:
        cmd.extend(["--json-schema", str(json_schema_path)])

    if allow_edits:
        if permission_mode == "dangerously-skip-permissions":
            cmd.append("--dangerously-skip-permissions")
        else:
            cmd.extend(["--mode", permission_mode])
            if use_sandbox:
                cmd.append("--sandbox")
                if tool_permission:
                    cmd.extend(
                        [
                            "--settings",
                            json.dumps({"toolPermission": tool_permission}, separators=(",", ":")),
                        ]
                    )
    else:
        cmd.extend(["--mode", "plan"])
        if use_sandbox:
            cmd.append("--sandbox")
            if tool_permission:
                cmd.extend(
                    [
                        "--settings",
                        json.dumps({"toolPermission": tool_permission}, separators=(",", ":")),
                    ]
                )

    return cmd


def build_subagent_prompt(
    *,
    role_instructions: str,
    task_brief: str,
    max_internal_subagents: int = 3,
) -> str:
    """Constructs a workspace-aware read-only planning/review subagent brief for `agy --mode plan`."""
    preamble = (
        "## Delegated Antigravity Subagent Assignment (Read-Only Plan / Review)\n"
        "- You are running inside the repository workspace in `--mode plan`.\n"
        "- Use your own built-in tools to inspect files, symbols, tests, and diffs directly in "
        "the workspace as needed to ground your analysis in actual repository state.\n"
        "- Do not modify repository files or `.git/` metadata.\n"
        f"- Keep any internal parallel subagents bounded to at most {max_internal_subagents}.\n"
        "- Return the final deliverable as a single valid JSON object matching the requested schema."
    )
    sections = [preamble]
    if role_instructions.strip():
        sections.append("## Subagent Role & Deliverable Schema\n" + role_instructions.strip())
    if task_brief.strip():
        sections.append("## Task Context\n" + task_brief.strip())
    return "\n\n".join(sections).strip()


def parse_agy_json_output(
    stdout: str,
) -> tuple[dict[str, Any], str, dict[str, Any] | None, dict[str, int]]:
    """Strictly validates and parses `agy --output-format json` stdout into (raw, text, structured, usage)."""
    text = stdout.strip()
    if not text:
        raise AgyCliError(
            "agy returned empty stdout (treated as incomplete turn)",
            error_kind="empty_stdout",
            returncode=0,
        )
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AgyCliError(
            f"agy returned invalid JSON on stdout: {exc}",
            error_kind="invalid_json",
            returncode=0,
        ) from exc

    if not isinstance(payload, dict):
        raise AgyCliError(
            "agy JSON output was not an object",
            error_kind="invalid_json",
            returncode=0,
        )

    status = str(payload.get("status") or "").strip().upper()
    if payload.get("is_error") is True or (status and status not in ("SUCCESS", "OK")):
        err_detail = str(
            payload.get("error") or payload.get("message") or payload.get("response") or status
        )
        raise AgyCliError(
            f"agy reported non-success status ({status or 'ERROR'}): {err_detail[:400]}",
            error_kind="cli_error",
            returncode=1,
        )

    structured_output: dict[str, Any] | None = None
    raw_structured = payload.get("structured_output")
    if isinstance(raw_structured, dict):
        structured_output = raw_structured
    elif isinstance(raw_structured, str) and raw_structured.strip():
        try:
            decoded_struct = json.loads(raw_structured)
            if isinstance(decoded_struct, dict):
                structured_output = decoded_struct
        except json.JSONDecodeError:
            pass

    response_text = ""
    for key in ("response", "result", "output", "text", "content"):
        val = payload.get(key)
        if isinstance(val, str):
            response_text = val
            break
    if not response_text and isinstance(payload.get("message"), dict):
        msg_content = payload["message"].get("content")
        if isinstance(msg_content, str):
            response_text = msg_content
    if not response_text and structured_output is not None:
        response_text = json.dumps(structured_output)

    raw_usage = payload.get("usage")
    usage: dict[str, int] = {}
    if isinstance(raw_usage, dict):
        prompt_tokens = int(raw_usage.get("input_tokens") or raw_usage.get("prompt_tokens") or 0)
        completion_tokens = int(
            raw_usage.get("output_tokens") or raw_usage.get("completion_tokens") or 0
        )
        total_tokens = int(raw_usage.get("total_tokens") or (prompt_tokens + completion_tokens))
        usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        }

    return payload, response_text, structured_output, usage


def _read_log_tail(log_file: Path, max_bytes: int = 4096) -> str:
    try:
        if not log_file.is_file():
            return ""
        size = log_file.stat().st_size
        with log_file.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
            return handle.read(max_bytes).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _classify_agy_failure(
    *,
    returncode: int,
    timed_out: bool,
    stderr: str,
    log_tail: str,
    fallback_kind: str = "cli_error",
) -> tuple[str, int | None]:
    if timed_out or returncode in (124, 137):
        return "timeout", None
    combined = f"{stderr}\n{log_tail}".lower()
    if any(marker in combined for marker in _FORBIDDEN_ERROR_MARKERS):
        return "forbidden", 403
    if any(marker in combined for marker in _AUTH_ERROR_MARKERS):
        return "auth_expired", 401
    if any(marker in combined for marker in _QUOTA_ERROR_MARKERS):
        return "quota_exhausted", 429
    if any(marker in combined for marker in _INVALID_MODEL_MARKERS):
        return "invalid_model", 400
    return fallback_kind, None


def _make_unique_log_path(log_dir: str | Path, label: str) -> Path:
    root = Path(log_dir)
    root.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
    safe_label = "".join(ch if ch.isalnum() or ch in ("-", "_") else "-" for ch in label)[:40]
    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return root / f"{ts}-{safe_label or 'turn'}-{uuid.uuid4().hex[:8]}.agy.log"


def _kill_process_group_sync(proc: subprocess.Popen[str]) -> None:
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    else:
        try:
            proc.kill()
        except OSError:
            pass


async def _kill_process_group_async(proc: asyncio.subprocess.Process) -> None:
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
            return
        except TimeoutError:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    else:
        try:
            proc.kill()
        except OSError:
            pass


def check_agy_health(binary: str = "agy", timeout_seconds: int = 15) -> dict[str, Any]:
    """Non-destructive pre-flight check verifying local `agy` binary and cached authentication."""
    resolved_bin = shutil.which(binary)
    if not resolved_bin:
        return {
            "ready": False,
            "binary": binary,
            "resolved_path": None,
            "available_models": [],
            "detail": f"Local Antigravity CLI binary '{binary}' not found in PATH",
            "fix": "Install Antigravity CLI (`agy`) and sign in interactively via `agy`",
        }

    try:
        proc = subprocess.run(
            [resolved_bin, "models"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "ready": False,
            "binary": binary,
            "resolved_path": resolved_bin,
            "available_models": [],
            "detail": f"`{binary} models` timed out after {timeout_seconds}s",
            "fix": "Verify network connectivity and run `agy models` interactively",
        }
    except OSError as exc:
        return {
            "ready": False,
            "binary": binary,
            "resolved_path": resolved_bin,
            "available_models": [],
            "detail": f"Failed to execute `{binary} models`: {exc}",
            "fix": "Ensure `agy` is executable and properly installed",
        }

    models: list[str] = []
    for raw_line in proc.stdout.splitlines():
        cleaned = raw_line.split("\r")[-1].strip()
        if not cleaned or cleaned.startswith("Fetching "):
            continue
        token = cleaned.split()[0]
        if token and all(c.isalnum() or c in ("-", "_", ".") for c in token):
            models.append(token)

    if proc.returncode == 0 and models:
        return {
            "ready": True,
            "binary": binary,
            "resolved_path": resolved_bin,
            "available_models": models,
            "detail": f"Local `agy` ready ({resolved_bin}); {len(models)} model(s) available",
            "fix": "",
        }

    err_tail = (proc.stderr or proc.stdout).strip()[:240]
    return {
        "ready": False,
        "binary": binary,
        "resolved_path": resolved_bin,
        "available_models": models,
        "detail": (
            f"`{binary} models` exited with code {proc.returncode}"
            + (f": {err_tail}" if err_tail else "")
        ),
        "fix": "Start an interactive `agy` session once under this OS user to sign in, then verify with `agy models`",
    }


class AgyCliRunner:
    """Hardened subprocess runner for workspace-aware local `agy` headless subagent turns."""

    def __init__(self, config: AgyRuntimeConfig | None = None) -> None:
        self.config = config or AgyRuntimeConfig()
        self.turn_guard = AgyTurnGuard(self.config)

    @staticmethod
    def _validate_workspace_dir(cwd: Path) -> Path:
        resolved = Path(cwd).resolve()
        if not resolved.is_dir():
            raise AgyCliError(
                f"Local `agy` subagent requires an existing repository workspace directory: {cwd}",
                error_kind="invalid_workspace",
                returncode=2,
            )
        return resolved

    def _run_once_sync(
        self,
        *,
        prompt: str,
        cwd: Path,
        timeout_seconds: int,
        model: str | None,
        effort: AgyEffort | None,
        allow_edits: bool,
        permission_mode: AgyPermissionMode | None,
        binary_override: str | None,
        agent: str | None,
        json_schema_path: Path | None,
        label: str,
        ticket_id: str | None = None,
    ) -> AgyTurnResult:
        workspace = self._validate_workspace_dir(cwd)
        binary = binary_override or self.config.binary
        if shutil.which(binary) is None:
            raise AgyCliError(
                f"Local Antigravity CLI binary '{binary}' not found in PATH",
                error_kind="missing_binary",
                returncode=127,
            )

        log_file = _make_unique_log_path(self.config.log_dir, label)
        cmd = build_agy_command(
            binary=binary,
            log_file=log_file,
            timeout_seconds=timeout_seconds,
            model=model,
            effort=effort,
            allow_edits=allow_edits,
            permission_mode=permission_mode or self.config.permission_mode,
            tool_permission=self.config.tool_permission,
            use_sandbox=self.config.use_sandbox,
            agent=agent,
            json_schema_path=json_schema_path,
        )

        os_timeout = timeout_seconds + self.config.kill_grace_seconds
        sem = _get_sync_semaphore(self.config.max_concurrent_calls)
        with sem:
            wait_s = self.turn_guard.check_and_reserve_turn(ticket_id=ticket_id)
            if wait_s > 0:
                time.sleep(wait_s)
            proc: subprocess.Popen[str] | None = None
            timed_out = False
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(workspace),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=(os.name == "posix"),
                )
                stdout, stderr = proc.communicate(input=prompt, timeout=os_timeout)
                returncode = int(proc.returncode or 0)
            except subprocess.TimeoutExpired:
                timed_out = True
                if proc is not None:
                    _kill_process_group_sync(proc)
                    try:
                        stdout, stderr = proc.communicate(timeout=5)
                    except Exception:
                        stdout, stderr = "", ""
                else:
                    stdout, stderr = "", ""
                returncode = 124
            except OSError as exc:
                self.turn_guard.record_turn_outcome(
                    ok=False, error_kind="missing_binary", detail=str(exc)
                )
                raise AgyCliError(
                    f"Failed to launch `{binary}`: {exc}",
                    error_kind="missing_binary",
                    returncode=127,
                    log_file=str(log_file),
                ) from exc

            try:
                res = self._validate_turn_output(
                    returncode=returncode,
                    timed_out=timed_out,
                    stdout=stdout,
                    stderr=stderr,
                    log_file=log_file,
                    expect_structured=(json_schema_path is not None),
                )
            except AgyCliError as exc:
                self.turn_guard.record_turn_outcome(
                    ok=False, error_kind=exc.error_kind, detail=exc.signature_detail
                )
                raise
            self.turn_guard.record_turn_outcome(ok=True)
            return res

    async def _run_once_async(
        self,
        *,
        prompt: str,
        cwd: Path,
        timeout_seconds: int,
        model: str | None,
        effort: AgyEffort | None,
        allow_edits: bool,
        permission_mode: AgyPermissionMode | None,
        binary_override: str | None,
        agent: str | None,
        json_schema_path: Path | None,
        label: str,
        ticket_id: str | None = None,
    ) -> AgyTurnResult:
        workspace = self._validate_workspace_dir(cwd)
        binary = binary_override or self.config.binary
        if shutil.which(binary) is None:
            raise AgyCliError(
                f"Local Antigravity CLI binary '{binary}' not found in PATH",
                error_kind="missing_binary",
                returncode=127,
            )

        log_file = _make_unique_log_path(self.config.log_dir, label)
        cmd = build_agy_command(
            binary=binary,
            log_file=log_file,
            timeout_seconds=timeout_seconds,
            model=model,
            effort=effort,
            allow_edits=allow_edits,
            permission_mode=permission_mode or self.config.permission_mode,
            tool_permission=self.config.tool_permission,
            use_sandbox=self.config.use_sandbox,
            agent=agent,
            json_schema_path=json_schema_path,
        )

        os_timeout = timeout_seconds + self.config.kill_grace_seconds
        sem = _get_sync_semaphore(self.config.max_concurrent_calls)
        await asyncio.to_thread(sem.acquire)
        try:
            wait_s = self.turn_guard.check_and_reserve_turn(ticket_id=ticket_id)
            if wait_s > 0:
                await asyncio.sleep(wait_s)
            proc: asyncio.subprocess.Process | None = None
            timed_out = False
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    cwd=str(workspace),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=(os.name == "posix"),
                )
                raw_out, raw_err = await asyncio.wait_for(
                    proc.communicate(input=prompt.encode("utf-8")),
                    timeout=os_timeout,
                )
                stdout = raw_out.decode("utf-8", errors="replace")
                stderr = raw_err.decode("utf-8", errors="replace")
                returncode = int(proc.returncode or 0)
            except TimeoutError:
                timed_out = True
                if proc is not None:
                    await _kill_process_group_async(proc)
                    try:
                        raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=5.0)
                        stdout = raw_out.decode("utf-8", errors="replace")
                        stderr = raw_err.decode("utf-8", errors="replace")
                    except Exception:
                        stdout, stderr = "", ""
                else:
                    stdout, stderr = "", ""
                returncode = 124
            except OSError as exc:
                self.turn_guard.record_turn_outcome(
                    ok=False, error_kind="missing_binary", detail=str(exc)
                )
                raise AgyCliError(
                    f"Failed to launch `{binary}`: {exc}",
                    error_kind="missing_binary",
                    returncode=127,
                    log_file=str(log_file),
                ) from exc

            try:
                res = self._validate_turn_output(
                    returncode=returncode,
                    timed_out=timed_out,
                    stdout=stdout,
                    stderr=stderr,
                    log_file=log_file,
                    expect_structured=(json_schema_path is not None),
                )
            except AgyCliError as exc:
                self.turn_guard.record_turn_outcome(
                    ok=False, error_kind=exc.error_kind, detail=exc.signature_detail
                )
                raise
            self.turn_guard.record_turn_outcome(ok=True)
            return res
        finally:
            sem.release()

    @staticmethod
    def _validate_turn_output(
        *,
        returncode: int,
        timed_out: bool,
        stdout: str,
        stderr: str,
        log_file: Path,
        expect_structured: bool = False,
    ) -> AgyTurnResult:
        if timed_out or returncode != 0:
            log_tail = _read_log_tail(log_file)
            err_kind, status_code = _classify_agy_failure(
                returncode=returncode,
                timed_out=timed_out,
                stderr=stderr,
                log_tail=log_tail,
            )
            detail = (stderr.strip() or log_tail.strip() or "no stderr output")[:400]
            if err_kind == "auth_expired":
                msg = (
                    f"Local agy authentication error (rc={returncode}). "
                    f"Run `agy` interactively to sign in and verify with `agy models`. "
                    f"Log: {log_file}. Detail: {detail}"
                )
            elif err_kind == "timeout":
                msg = f"Local agy timed out (rc={returncode}). Log: {log_file}"
            else:
                msg = f"Local agy failed ({err_kind}, rc={returncode}). Log: {log_file}. {detail}"
            raise AgyCliError(
                msg,
                error_kind=err_kind,
                returncode=returncode,
                log_file=str(log_file),
                status_code=status_code,
                signature_detail=detail,
            )

        try:
            parsed, response_text, structured_output, usage = parse_agy_json_output(stdout)
        except AgyCliError as exc:
            log_tail = _read_log_tail(log_file)
            err_kind, status_code = _classify_agy_failure(
                returncode=exc.returncode,
                timed_out=False,
                stderr=f"{stderr}\n{exc}",
                log_tail=log_tail,
                fallback_kind=exc.error_kind,
            )
            raise AgyCliError(
                f"{exc} (log={log_file})",
                error_kind=err_kind,
                returncode=exc.returncode,
                log_file=str(log_file),
                status_code=status_code,
                signature_detail=str(exc),
            ) from exc

        if structured_output is None and (not response_text.strip() or expect_structured):
            log_tail = _read_log_tail(log_file)
            tail_low = log_tail.lower()
            if "soft-denying tool confirmation" in tail_low or (
                not response_text.strip() and "cancelcascadeinvocation" in tail_low
            ):
                deny_lines = [
                    ln.strip()
                    for ln in log_tail.splitlines()
                    if "soft-denying" in ln.lower() or "cancelcascadeinvocation" in ln.lower()
                ]
                deny_detail = (
                    "; ".join(deny_lines[-2:])
                    if deny_lines
                    else "agy cancelled turn after print-mode tool confirmation soft-deny"
                )
                raise AgyCliError(
                    f"Local agy cancelled turn after soft-denying a tool call (log={log_file}). "
                    f"{deny_detail[:300]}",
                    error_kind="tool_denied_cancelled",
                    returncode=1,
                    log_file=str(log_file),
                    signature_detail=deny_detail,
                )
            if not response_text.strip():
                raise AgyCliError(
                    f"Local agy returned an empty response with no structured output (log={log_file})",
                    error_kind="empty_response",
                    returncode=0,
                    log_file=str(log_file),
                    signature_detail="empty_response",
                )

        return AgyTurnResult(
            returncode=returncode,
            timed_out=False,
            stdout=stdout,
            stderr=stderr,
            log_file=str(log_file),
            parsed_json=parsed,
            structured_output=structured_output,
            response_text=response_text,
            usage=usage,
            conversation_id=str(parsed["conversation_id"])
            if parsed.get("conversation_id")
            else None,
            duration_seconds=float(parsed["duration_seconds"])
            if parsed.get("duration_seconds") is not None
            else None,
            status=str(parsed.get("status") or "SUCCESS"),
        )

    @staticmethod
    def _error_signature(exc: AgyCliError) -> str:
        digest = hashlib.sha256(exc.signature_detail.encode("utf-8", errors="replace")).hexdigest()[
            :12
        ]
        return f"{exc.error_kind}:{exc.returncode}:{digest}"

    @staticmethod
    def _is_non_retryable(exc: AgyCliError) -> bool:
        return exc.error_kind in (
            "missing_binary",
            "auth_expired",
            "forbidden",
            "quota_exhausted",
            "halted",
            "invalid_model",
            "invalid_workspace",
        )

    def run_turn(
        self,
        *,
        prompt: str,
        cwd: Path,
        timeout_seconds: int | None = None,
        model: str | None = None,
        effort: AgyEffort | None = None,
        allow_edits: bool = False,
        permission_mode: AgyPermissionMode | None = None,
        binary_override: str | None = None,
        agent: str | None = None,
        json_schema_path: Path | None = None,
        label: str = "turn",
        ticket_id: str | None = None,
    ) -> AgyTurnResult:
        """Runs a bounded `agy` headless subagent turn in an existing workspace directory."""
        effective_timeout = timeout_seconds or (
            self.config.coding_timeout_seconds
            if allow_edits
            else self.config.planning_timeout_seconds
        )
        max_attempts = 1 + self.config.max_retries
        prev_sig: str | None = None
        last_err: AgyCliError | None = None

        for attempt in range(1, max_attempts + 1):
            try:
                return self._run_once_sync(
                    prompt=prompt,
                    cwd=cwd,
                    timeout_seconds=effective_timeout,
                    model=model,
                    effort=effort,
                    allow_edits=allow_edits,
                    permission_mode=permission_mode,
                    binary_override=binary_override,
                    agent=agent,
                    json_schema_path=json_schema_path,
                    label=f"{label}-a{attempt}",
                    ticket_id=ticket_id,
                )
            except AgyCliError as exc:
                last_err = exc
                if self._is_non_retryable(exc):
                    raise
                sig = self._error_signature(exc)
                if prev_sig is not None and sig == prev_sig:
                    logger.warning("Stopping agy retries after repeated failure signature: %s", sig)
                    raise
                prev_sig = sig
                if attempt < max_attempts:
                    delay = min(30.0, self.config.retry_backoff_seconds * attempt)
                    if delay > 0:
                        time.sleep(delay)

        assert last_err is not None
        raise last_err

    async def arun_turn(
        self,
        *,
        prompt: str,
        cwd: Path,
        timeout_seconds: int | None = None,
        model: str | None = None,
        effort: AgyEffort | None = None,
        allow_edits: bool = False,
        permission_mode: AgyPermissionMode | None = None,
        binary_override: str | None = None,
        agent: str | None = None,
        json_schema_path: Path | None = None,
        label: str = "turn",
        ticket_id: str | None = None,
    ) -> AgyTurnResult:
        """Async version of `run_turn` with non-blocking subprocess execution and group kill."""
        effective_timeout = timeout_seconds or (
            self.config.coding_timeout_seconds
            if allow_edits
            else self.config.planning_timeout_seconds
        )
        max_attempts = 1 + self.config.max_retries
        prev_sig: str | None = None
        last_err: AgyCliError | None = None

        for attempt in range(1, max_attempts + 1):
            try:
                return await self._run_once_async(
                    prompt=prompt,
                    cwd=cwd,
                    timeout_seconds=effective_timeout,
                    model=model,
                    effort=effort,
                    allow_edits=allow_edits,
                    permission_mode=permission_mode,
                    binary_override=binary_override,
                    agent=agent,
                    json_schema_path=json_schema_path,
                    label=f"{label}-a{attempt}",
                    ticket_id=ticket_id,
                )
            except AgyCliError as exc:
                last_err = exc
                if self._is_non_retryable(exc):
                    raise
                sig = self._error_signature(exc)
                if prev_sig is not None and sig == prev_sig:
                    logger.warning("Stopping agy retries after repeated failure signature: %s", sig)
                    raise
                prev_sig = sig
                if attempt < max_attempts:
                    delay = min(30.0, self.config.retry_backoff_seconds * attempt)
                    if delay > 0:
                        await asyncio.sleep(delay)

        assert last_err is not None
        raise last_err

    def run_subagent_task(
        self,
        *,
        workspace_path: str | Path,
        role_instructions: str,
        task_brief: str,
        agent_name: str,
        model: str | None = None,
        effort: AgyEffort | None = None,
        timeout_seconds: int | None = None,
        binary_override: str | None = None,
        json_schema: dict[str, Any] | None = None,
        ticket_id: str | None = None,
    ) -> AgyTurnResult:
        """Delegates a read-only planning/review subagent turn in an existing repository workspace."""
        workspace = self._validate_workspace_dir(Path(workspace_path))
        prompt = build_subagent_prompt(
            role_instructions=role_instructions,
            task_brief=task_brief,
            max_internal_subagents=self.config.max_internal_subagents,
        )
        configured_agent = self.config.agent_map.get(agent_name) or None

        schema_file: Path | None = None
        try:
            if json_schema is not None and self.config.use_json_schema:
                fd, tmp_schema = tempfile.mkstemp(prefix="batuta-agy-schema-", suffix=".json")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        json.dump(json_schema, handle, indent=2)
                    schema_file = Path(tmp_schema)
                except Exception:
                    try:
                        os.unlink(tmp_schema)
                    except OSError:
                        pass
                    raise

            return self.run_turn(
                prompt=prompt,
                cwd=workspace,
                timeout_seconds=timeout_seconds,
                model=model,
                effort=effort,
                allow_edits=False,
                binary_override=binary_override,
                agent=configured_agent,
                json_schema_path=schema_file,
                label=agent_name or "subagent",
                ticket_id=ticket_id,
            )
        finally:
            if schema_file is not None:
                try:
                    schema_file.unlink(missing_ok=True)
                except OSError:
                    pass
