import ast
import json
import shutil
import subprocess
from pathlib import Path

from batuta.sandbox.manager import SandboxManager
from batuta.scanner.schemas import FindingCategory, FindingSeverity, RawStaticFinding

_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
    "tests",
}


class StaticAnalysisCollector:
    """Deterministic AST and optional CLI static analysis collector."""

    def __init__(self, enable_cli_scanners: bool = False) -> None:
        self.enable_cli_scanners = enable_cli_scanners

    @staticmethod
    def discover_source_files(repo_path: str | Path, max_files: int = 200) -> list[str]:
        root = Path(repo_path)
        found: list[str] = []
        if not root.exists():
            return found

        for path in sorted(root.rglob("*.py")):
            if not path.is_file():
                continue
            rel = path.relative_to(root)
            if _SKIP_DIRS.intersection(rel.parts):
                continue
            found.append(rel.as_posix())
            if len(found) >= max_files:
                break
        return found

    @staticmethod
    def _snippet(lines: list[str], start_line: int, end_line: int) -> str:
        s = max(0, start_line - 1)
        e = min(len(lines), max(start_line, end_line))
        return "\n".join(lines[s:e]).strip()[:300]

    def scan_python_ast(
        self, repo_path: str | Path, rel_paths: list[str]
    ) -> list[RawStaticFinding]:
        root = Path(repo_path)
        findings: list[RawStaticFinding] = []

        for rel in rel_paths:
            full = root / rel
            if not full.is_file():
                continue
            source = full.read_text(encoding="utf-8", errors="replace")
            lines = source.splitlines()
            try:
                tree = ast.parse(source)
            except SyntaxError:
                continue

            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    self._check_call(node, rel, lines, findings)
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self._check_function(node, rel, lines, findings)
                elif isinstance(node, ast.ExceptHandler):
                    self._check_except(node, rel, lines, findings)

        return findings

    def _check_call(
        self,
        node: ast.Call,
        rel_path: str,
        lines: list[str],
        findings: list[RawStaticFinding],
    ) -> None:
        lineno = getattr(node, "lineno", 1)
        end_lineno = getattr(node, "end_lineno", lineno) or lineno

        # 1. eval(...) / exec(...)
        if isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec"}:
            findings.append(
                RawStaticFinding(
                    tool="ast",
                    rule_id="AST-SEC-EVAL",
                    category="SECURITY",
                    severity="CRITICAL",
                    file_path=rel_path,
                    start_line=lineno,
                    end_line=end_lineno,
                    message=f"Dangerous dynamic {node.func.id}() invocation detected.",
                    code_snippet=self._snippet(lines, lineno, end_lineno),
                )
            )
            return

        if not isinstance(node.func, ast.Attribute):
            return

        attr = node.func.attr
        owner = node.func.value.id if isinstance(node.func.value, ast.Name) else ""

        # 2. subprocess.*(..., shell=True)
        if owner == "subprocess":
            for kw in node.keywords:
                if (
                    kw.arg == "shell"
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is True
                ):
                    findings.append(
                        RawStaticFinding(
                            tool="ast",
                            rule_id="AST-SEC-SHELL-TRUE",
                            category="SECURITY",
                            severity="HIGH",
                            file_path=rel_path,
                            start_line=lineno,
                            end_line=end_lineno,
                            message=f"subprocess.{attr}() called with shell=True (command injection risk).",
                            code_snippet=self._snippet(lines, lineno, end_lineno),
                        )
                    )
                    return

        # 3. yaml.load(...) without Loader=SafeLoader
        if owner == "yaml" and attr == "load":
            has_safe_loader = any(
                kw.arg == "Loader"
                and (
                    (isinstance(kw.value, ast.Attribute) and "Safe" in kw.value.attr)
                    or (isinstance(kw.value, ast.Name) and "Safe" in kw.value.id)
                )
                for kw in node.keywords
            )
            if not has_safe_loader:
                findings.append(
                    RawStaticFinding(
                        tool="ast",
                        rule_id="AST-SEC-UNSAFE-YAML",
                        category="SECURITY",
                        severity="HIGH",
                        file_path=rel_path,
                        start_line=lineno,
                        end_line=end_lineno,
                        message="yaml.load() called without SafeLoader; use yaml.safe_load().",
                        code_snippet=self._snippet(lines, lineno, end_lineno),
                    )
                )
                return

        # 4. requests.get/post/put/delete(...) without timeout=
        if owner == "requests" and attr in {"get", "post", "put", "delete", "patch", "request"}:
            has_timeout = any(kw.arg == "timeout" for kw in node.keywords)
            if not has_timeout:
                findings.append(
                    RawStaticFinding(
                        tool="ast",
                        rule_id="AST-PERF-NO-TIMEOUT",
                        category="PERFORMANCE",
                        severity="MEDIUM",
                        file_path=rel_path,
                        start_line=lineno,
                        end_line=end_lineno,
                        message=f"requests.{attr}() missing explicit timeout parameter.",
                        code_snippet=self._snippet(lines, lineno, end_lineno),
                    )
                )

    def _check_function(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        rel_path: str,
        lines: list[str],
        findings: list[RawStaticFinding],
    ) -> None:
        lineno = node.lineno
        end_lineno = node.end_lineno or lineno

        # Mutable default arguments
        all_defaults = [*node.args.defaults, *(d for d in node.args.kw_defaults if d is not None)]
        for default in all_defaults:
            if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                findings.append(
                    RawStaticFinding(
                        tool="ast",
                        rule_id="AST-BUG-MUTABLE-DEFAULT",
                        category="BUG",
                        severity="MEDIUM",
                        file_path=rel_path,
                        start_line=lineno,
                        end_line=lineno,
                        message=f"Function '{node.name}' uses a mutable default argument.",
                        code_snippet=self._snippet(lines, lineno, lineno),
                    )
                )
                break

        # God function (> 100 lines)
        if end_lineno - lineno > 100:
            findings.append(
                RawStaticFinding(
                    tool="ast",
                    rule_id="AST-DEBT-GOD-FUNCTION",
                    category="TECH_DEBT",
                    severity="LOW",
                    file_path=rel_path,
                    start_line=lineno,
                    end_line=end_lineno,
                    message=f"Function '{node.name}' spans {end_lineno - lineno + 1} lines (>100).",
                    code_snippet=self._snippet(lines, lineno, min(lineno + 3, end_lineno)),
                )
            )

    def _check_except(
        self,
        node: ast.ExceptHandler,
        rel_path: str,
        lines: list[str],
        findings: list[RawStaticFinding],
    ) -> None:
        is_broad = node.type is None or (
            isinstance(node.type, ast.Name) and node.type.id == "Exception"
        )
        if not is_broad:
            return
        if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
            lineno = node.lineno
            line_text = lines[lineno - 1] if 0 <= lineno - 1 < len(lines) else ""
            pass_line = node.body[0].lineno
            pass_text = lines[pass_line - 1] if 0 <= pass_line - 1 < len(lines) else ""
            if "# noqa" in line_text or "# noqa" in pass_text:
                return
            findings.append(
                RawStaticFinding(
                    tool="ast",
                    rule_id="AST-BUG-SILENT-EXCEPT",
                    category="BUG",
                    severity="MEDIUM",
                    file_path=rel_path,
                    start_line=lineno,
                    end_line=pass_line,
                    message="Broad exception handler silently swallows errors with pass.",
                    code_snippet=self._snippet(lines, lineno, pass_line),
                )
            )

    @staticmethod
    def run_ruff_json(repo_path: str | Path) -> list[RawStaticFinding]:
        if shutil.which("ruff") is None:
            return []
        proc = subprocess.run(
            ["ruff", "check", "--output-format", "json", str(repo_path)],
            capture_output=True,
            text=True,
            timeout=30,
            env=SandboxManager.sanitize_env(),
            check=False,
        )
        if not proc.stdout.strip():
            return []
        try:
            items = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return []

        root = Path(repo_path).resolve()
        out: list[RawStaticFinding] = []
        for item in items:
            raw_file = item.get("filename", "")
            try:
                rel = Path(raw_file).resolve().relative_to(root).as_posix()
            except ValueError:
                rel = raw_file
            loc = item.get("location") or {}
            end_loc = item.get("end_location") or loc
            out.append(
                RawStaticFinding(
                    tool="ruff",
                    rule_id=str(item.get("code") or "RUFF"),
                    category="BUG",
                    severity="LOW",
                    file_path=rel,
                    start_line=max(1, int(loc.get("row", 1))),
                    end_line=max(1, int(end_loc.get("row", 1))),
                    message=str(item.get("message") or "Ruff lint finding"),
                )
            )
        return out

    @staticmethod
    def run_semgrep_json(
        repo_path: str | Path, rules_path: str = "docker/semgrep-rules.yaml"
    ) -> list[RawStaticFinding]:
        if shutil.which("semgrep") is None or not Path(rules_path).exists():
            return []
        proc = subprocess.run(
            ["semgrep", "scan", "--config", rules_path, "--json", "--quiet", str(repo_path)],
            capture_output=True,
            text=True,
            timeout=30,
            env=SandboxManager.sanitize_env(),
            check=False,
        )
        if not proc.stdout.strip():
            return []
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return []

        root = Path(repo_path).resolve()
        out: list[RawStaticFinding] = []
        for res in payload.get("results") or []:
            raw_file = res.get("path", "")
            try:
                rel = Path(raw_file).resolve().relative_to(root).as_posix()
            except ValueError:
                rel = raw_file
            start = max(1, int((res.get("start") or {}).get("line", 1)))
            end = max(start, int((res.get("end") or {}).get("line", start)))
            sev_raw = str((res.get("extra") or {}).get("severity", "HIGH")).upper()
            sev: FindingSeverity = "HIGH" if sev_raw == "ERROR" else "MEDIUM"
            cat: FindingCategory = "SECURITY"
            out.append(
                RawStaticFinding(
                    tool="semgrep",
                    rule_id=str(res.get("check_id") or "SEMGREP"),
                    category=cat,
                    severity=sev,
                    file_path=rel,
                    start_line=start,
                    end_line=end,
                    message=str((res.get("extra") or {}).get("message") or "Semgrep finding"),
                )
            )
        return out

    def collect_all(
        self, repo_path: str | Path, target_files: list[str] | None = None
    ) -> tuple[list[str], list[RawStaticFinding]]:
        rel_files = (
            list(target_files)
            if target_files is not None
            else self.discover_source_files(repo_path)
        )
        findings = self.scan_python_ast(repo_path, rel_files)
        if self.enable_cli_scanners:
            findings.extend(self.run_ruff_json(repo_path))
            findings.extend(self.run_semgrep_json(repo_path))
        return rel_files, findings
