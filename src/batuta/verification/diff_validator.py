import re
import shlex
import subprocess
from pathlib import Path

from batuta.deliberation.schemas import ImplementationSpec, TestPlan
from batuta.vcs.git_safe import safe_host_git_cmd

_FORBIDDEN_SHELL_TOKENS = (";", "&&", "||", "|", "`", "$(", ">", "<", "\n")
_ALLOWED_SINGLE_BINARIES = {
    "pytest",
    "ruff",
    "mypy",
    "cargo",
    "go",
    "npm",
    "npx",
    "pnpm",
    "yarn",
    "bun",
    "bunx",
    "vitest",
    "jest",
}


_MAX_UNBOUNDED_DIFF_CHARS = 5 * 1024 * 1024


class DiffSpecValidator:
    """Deterministically validates workspace git diffs against ImplementationSpec and TestPlan."""

    @staticmethod
    def list_workspace_changed_files(workspace_path: str) -> list[str]:
        """Returns all tracked and untracked modified file paths directly from workspace git."""
        ws = Path(workspace_path)
        if not (ws / ".git").exists():
            return []
        proc = subprocess.run(
            safe_host_git_cmd(ws, "status", "--porcelain", "-uall"),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            return []
        changed: list[str] = []
        for line in proc.stdout.splitlines():
            if len(line) < 4:
                continue
            rel = line[3:].strip().strip('"').replace("\\", "/")
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1].strip().strip('"').replace("\\", "/")
            if rel:
                changed.append(rel)
        return list(dict.fromkeys(changed))

    @staticmethod
    def extract_workspace_diff(workspace_path: str, max_chars: int | None = 24000) -> str:
        ws = Path(workspace_path)
        if not (ws / ".git").exists():
            return ""

        parts: list[str] = []
        diff_proc = subprocess.run(
            safe_host_git_cmd(ws, "diff", "HEAD"),
            capture_output=True,
            text=True,
            check=False,
        )
        if diff_proc.returncode == 0 and diff_proc.stdout.strip():
            parts.append(diff_proc.stdout.strip())

        untracked_proc = subprocess.run(
            safe_host_git_cmd(ws, "ls-files", "--others", "--exclude-standard"),
            capture_output=True,
            text=True,
            check=False,
        )
        if untracked_proc.returncode == 0 and untracked_proc.stdout.strip():
            for rel_path in untracked_proc.stdout.splitlines():
                rel = rel_path.strip()
                if not rel:
                    continue
                full = ws / rel
                if full.is_file():
                    content = full.read_text(encoding="utf-8", errors="replace")
                    added_lines = "\n".join(f"+{line}" for line in content.splitlines())
                    parts.append(
                        f"diff --git a/{rel} b/{rel}\n"
                        f"new file mode 100644\n"
                        f"--- /dev/null\n"
                        f"+++ b/{rel}\n"
                        f"@@ -0,0 +1,{len(content.splitlines())} @@\n"
                        f"{added_lines}"
                    )

        combined = "\n\n".join(parts)
        effective_limit = _MAX_UNBOUNDED_DIFF_CHARS if max_chars is None else max_chars
        if len(combined) > effective_limit:
            marker = "\n... [DIFF TRUNCATED]"
            combined = combined[: effective_limit - len(marker)] + marker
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

        for fp in spec.file_plans:
            full = ws / fp.file_path
            if fp.action == "CREATE" and not full.exists():
                violations.append(
                    f"Missing planned CREATE file from ImplementationSpec: {fp.file_path}"
                )
            elif fp.action == "DELETE" and full.exists():
                violations.append(f"Planned DELETE file still exists in workspace: {fp.file_path}")

        for tc in test_plan.test_cases:
            target_test_path = ws / tc.target_file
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
    def sanitize_test_plan_commands(commands: list[str]) -> list[str]:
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
            if not tokens:
                continue
            if tokens[0] in _ALLOWED_SINGLE_BINARIES or (
                len(tokens) >= 3
                and tokens[0] in {"python", "python3"}
                and tokens[1] == "-m"
                and tokens[2] in {"pytest", "unittest"}
            ):
                safe.append(cmd_str)
        return safe
