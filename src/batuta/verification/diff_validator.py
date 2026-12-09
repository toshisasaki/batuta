from __future__ import annotations

import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from batuta.security import resolve_repo_path
from batuta.vcs.git_safe import parse_porcelain_changes, safe_git_env, safe_host_git_cmd

if TYPE_CHECKING:
    from batuta.deliberation.schemas import ImplementationSpec, TestPlan

_FORBIDDEN_SHELL_TOKENS = (";", "&&", "||", "|", "`", "$(", ">", "<", "\n", "\r")
_DIRECT_TEST_BINARIES = {"pytest", "ruff", "mypy", "vitest", "jest"}
_CARGO_SUBCOMMANDS = {"test", "check", "clippy", "fmt"}
_GO_SUBCOMMANDS = {"test", "vet", "build"}
_JS_PKG_MANAGERS = {"npm", "pnpm", "yarn", "bun"}
_JS_RUN_SCRIPTS = {"test", "lint", "typecheck", "check", "build"}
_NPX_BINARIES = {"vitest", "jest", "tsc", "eslint", "prettier"}
_PYTHON_MODULES = {"pytest", "unittest", "ruff", "mypy"}


_MAX_UNBOUNDED_DIFF_CHARS = 5 * 1024 * 1024


def _is_binary_file(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            chunk = handle.read(8192)
        return b"\x00" in chunk
    except OSError:
        return True


class DiffSpecValidator:
    """Deterministically validates workspace git diffs against ImplementationSpec and TestPlan."""

    @staticmethod
    def list_workspace_changed_files(workspace_path: str) -> list[str]:
        """Returns all tracked and untracked modified file paths directly from workspace git."""
        tracked, untracked = parse_porcelain_changes(workspace_path)
        return list(dict.fromkeys([*tracked, *untracked]))

    @staticmethod
    def extract_workspace_diff(workspace_path: str, max_chars: int | None = 24000) -> str:
        ws = Path(workspace_path)
        if not (ws / ".git").exists():
            return ""

        effective_limit = _MAX_UNBOUNDED_DIFF_CHARS if max_chars is None else max_chars
        parts: list[str] = []
        used_chars = 0
        truncated = False

        diff_proc = subprocess.run(
            safe_host_git_cmd(ws, "diff", "--no-ext-diff", "--no-textconv", "HEAD"),
            capture_output=True,
            text=True,
            env=safe_git_env(),
            timeout=15,
            check=False,
        )
        if diff_proc.returncode == 0 and diff_proc.stdout.strip():
            diff_text = diff_proc.stdout.strip()
            if len(diff_text) > effective_limit:
                parts.append(diff_text[:effective_limit])
                used_chars = effective_limit
                truncated = True
            else:
                parts.append(diff_text)
                used_chars = len(diff_text)

        if not truncated:
            untracked_proc = subprocess.run(
                safe_host_git_cmd(ws, "ls-files", "-z", "--others", "--exclude-standard"),
                capture_output=True,
                text=True,
                env=safe_git_env(),
                timeout=15,
                check=False,
            )
            if untracked_proc.returncode == 0 and untracked_proc.stdout:
                for rel_path in untracked_proc.stdout.split("\x00"):
                    rel = rel_path.replace("\\", "/")
                    if not rel:
                        continue
                    if used_chars >= effective_limit:
                        truncated = True
                        break
                    raw_target = ws / rel
                    if raw_target.is_symlink():
                        link_target = os.readlink(raw_target)
                        block = (
                            f"diff --git a/{rel} b/{rel}\n"
                            f"new file mode 120000\n"
                            f"--- /dev/null\n"
                            f"+++ b/{rel}\n"
                            f"@@ -0,0 +1 @@\n"
                            f"+{link_target}"
                        )
                        parts.append(block)
                        used_chars += len(block) + 2
                        continue
                    try:
                        full = resolve_repo_path(ws, rel, reject_symlinks=True)
                    except ValueError:
                        continue
                    if not full.is_file():
                        continue
                    if _is_binary_file(full):
                        block = (
                            f"diff --git a/{rel} b/{rel}\n"
                            f"new file mode 100644\n"
                            f"Binary files /dev/null and b/{rel} differ"
                        )
                        parts.append(block)
                        used_chars += len(block) + 2
                        continue
                    remaining = max(0, effective_limit - used_chars)
                    with full.open("r", encoding="utf-8", errors="replace") as handle:
                        content = handle.read(remaining + 1)
                    if len(content) > remaining:
                        content = content[:remaining]
                        truncated = True
                    lines = content.splitlines()
                    added_lines = "\n".join(f"+{line}" for line in lines)
                    block = (
                        f"diff --git a/{rel} b/{rel}\n"
                        f"new file mode 100644\n"
                        f"--- /dev/null\n"
                        f"+++ b/{rel}\n"
                        f"@@ -0,0 +1,{len(lines)} @@\n"
                        f"{added_lines}"
                    )
                    parts.append(block)
                    used_chars += len(block) + 2

        combined = "\n\n".join(parts)
        if truncated or len(combined) > effective_limit:
            marker = "\n... [DIFF TRUNCATED]"
            combined = combined[: max(0, effective_limit - len(marker))] + marker
        return combined

    @staticmethod
    def validate_against_spec_and_test_plan(
        workspace_path: str,
        modified_files: list[str],
        added_test_files: list[str],
        spec: ImplementationSpec,
        test_plan: TestPlan,
        dry_run: bool = False,
    ) -> list[str]:
        if dry_run:
            return []

        ws = Path(workspace_path)
        violations: list[str] = []

        planned_by_path = {fp.file_path: fp.action for fp in spec.file_plans}
        for path in modified_files:
            if path not in planned_by_path:
                violations.append(
                    f"Unauthorized modification outside ImplementationSpec.file_plans: {path}"
                )

        allowed_test_files = set(planned_by_path.keys()) | {
            tc.target_file for tc in test_plan.test_cases if tc.target_file
        }
        if allowed_test_files:
            for test_path in added_test_files:
                norm_tp = test_path.replace("\\", "/")
                if norm_tp not in allowed_test_files:
                    violations.append(
                        f"Unauthorized test file edit outside ImplementationSpec/TestPlan: "
                        f"{test_path}"
                    )

        for fp in spec.file_plans:
            try:
                full = resolve_repo_path(ws, fp.file_path)
            except ValueError as exc:
                violations.append(f"Unsafe file path in ImplementationSpec: {exc}")
                continue
            if fp.action == "CREATE" and not full.exists():
                violations.append(
                    f"Missing planned CREATE file from ImplementationSpec: {fp.file_path}"
                )
            elif fp.action == "DELETE" and full.exists():
                violations.append(f"Planned DELETE file still exists in workspace: {fp.file_path}")

        for tc in test_plan.test_cases:
            try:
                target_test_path = resolve_repo_path(ws, tc.target_file)
            except ValueError as exc:
                violations.append(f"Unsafe test path in TestPlan: {exc}")
                continue
            if not target_test_path.exists():
                violations.append(
                    f"Missing required test file from TestPlan: {tc.target_file} "
                    f"(for {tc.test_name})"
                )
                continue
            if tc.test_name.startswith("test_") and target_test_path.suffix.lower() == ".py":
                text = target_test_path.read_text(encoding="utf-8", errors="replace")
                pattern = re.compile(
                    rf"^\s*(?:async\s+)?def\s+{re.escape(tc.test_name)}\b", re.MULTILINE
                )
                if not pattern.search(text):
                    violations.append(
                        f"Missing required test function '{tc.test_name}' in {tc.target_file}"
                    )

        return violations

    @staticmethod
    def _is_safe_test_command(tokens: list[str]) -> bool:
        if not tokens:
            return False
        head = tokens[0]
        if head in _DIRECT_TEST_BINARIES:
            return True
        if head in {"python", "python3"}:
            return len(tokens) >= 3 and tokens[1] == "-m" and tokens[2] in _PYTHON_MODULES
        if head == "cargo":
            return len(tokens) >= 2 and tokens[1] in _CARGO_SUBCOMMANDS
        if head == "go":
            if len(tokens) < 2 or tokens[1] not in _GO_SUBCOMMANDS:
                return False
            for tok in tokens[2:]:
                if tok in {"-exec", "-toolexec"} or tok.startswith(("-exec=", "-toolexec=")):
                    return False
            return True
        if head in _JS_PKG_MANAGERS:
            if len(tokens) < 2:
                return False
            idx = 1
            while idx < len(tokens) and tokens[idx] in {"--dir", "-C", "--prefix"}:
                idx += 2
            if idx >= len(tokens):
                return False
            if tokens[idx] in {"test", "check"}:
                return True
            if tokens[idx] == "run":
                return idx + 1 < len(tokens) and tokens[idx + 1] in _JS_RUN_SCRIPTS
            if tokens[idx] == "exec":
                return idx + 1 < len(tokens) and tokens[idx + 1] in _NPX_BINARIES
            return False
        if head in {"npx", "bunx"}:
            idx = 1
            while idx < len(tokens) and tokens[idx] in {"--no-install", "--no", "-y", "--yes"}:
                idx += 1
            return idx < len(tokens) and tokens[idx] in _NPX_BINARIES
        return False

    @classmethod
    def sanitize_test_plan_commands(cls, commands: list[str]) -> list[str]:
        safe: list[str] = []
        for raw_cmd in commands:
            cmd_str = raw_cmd.strip()
            if not cmd_str:
                continue
            if any(tok in cmd_str for tok in _FORBIDDEN_SHELL_TOKENS):
                continue
            try:
                tokens = shlex.split(cmd_str)
            except ValueError:
                continue
            if cls._is_safe_test_command(tokens):
                safe.append(cmd_str)
        return safe
