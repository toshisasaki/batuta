import ast
import json
import logging
import os
import re
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path

from batuta.defaults import resolve_config_path
from batuta.sandbox.manager import SandboxManager
from batuta.scanner.schemas import FindingCategory, FindingSeverity, RawStaticFinding
from batuta.security import validate_cli_arg
from batuta.vcs.git_safe import safe_git_env, safe_host_git_cmd

logger = logging.getLogger(__name__)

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
    "target",
    "tests",
}

_SUPPORTED_EXTENSIONS = {".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs"}

_POLYGLOT_PATTERNS: dict[
    str, list[tuple[str, FindingCategory, FindingSeverity, re.Pattern[str], str]]
] = {
    "js": [
        (
            "POLY-JS-EVAL",
            "SECURITY",
            "CRITICAL",
            re.compile(r"\b(?:eval\s*\(|new\s+Function\s*\()"),
            "Dangerous dynamic eval() / new Function() invocation in JS/TS.",
        ),
        (
            "POLY-JS-EXEC",
            "SECURITY",
            "HIGH",
            re.compile(r"\b(?:child_process\.exec|execSync)\s*\("),
            "Shell command execution detected in JS/TS; prefer execFile/spawn.",
        ),
        (
            "POLY-JS-TLS-DISABLED",
            "SECURITY",
            "HIGH",
            re.compile(r"rejectUnauthorized\s*:\s*false"),
            "TLS certificate validation disabled via rejectUnauthorized: false.",
        ),
    ],
    "go": [
        (
            "POLY-GO-SHELL",
            "SECURITY",
            "HIGH",
            re.compile(r'exec\.Command\s*\(\s*"(?:sh|bash)"\s*,\s*"-c"'),
            "Shell invocation via exec.Command detected in Go.",
        ),
        (
            "POLY-GO-TLS-SKIP",
            "SECURITY",
            "HIGH",
            re.compile(r"InsecureSkipVerify\s*:\s*true"),
            "TLS InsecureSkipVerify enabled in Go.",
        ),
    ],
    "rust": [
        (
            "POLY-RS-SHELL",
            "SECURITY",
            "HIGH",
            re.compile(r'Command::new\s*\(\s*"(?:sh|bash)"\s*\)[^;\n]{0,200}\.arg\s*\(\s*"-c"'),
            'Shell invocation via Command::new("sh") detected in Rust.',
        ),
        (
            "POLY-RS-TRANSMUTE",
            "SECURITY",
            "MEDIUM",
            re.compile(r"\b(?:std::mem::)?transmute\b"),
            "Unsafe std::mem::transmute usage detected in Rust.",
        ),
    ],
}


class StaticAnalysisCollector:
    """Deterministic AST and optional CLI static analysis collector."""

    def __init__(self, enable_cli_scanners: bool = False) -> None:
        self.enable_cli_scanners = enable_cli_scanners

    @staticmethod
    def discover_source_files(repo_path: str | Path, max_files: int = 200) -> list[str]:
        """Discovers polyglot source files using directory-stratified round-robin sampling."""
        root = Path(repo_path)
        if not root.exists():
            return []

        by_dir: dict[str, list[str]] = defaultdict(list)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
            rel_dir = Path(dirpath).relative_to(root)
            if _SKIP_DIRS.intersection(rel_dir.parts):
                dirnames[:] = []
                continue
            dkey = rel_dir.as_posix()
            for fname in sorted(filenames):
                if Path(fname).suffix.lower() not in _SUPPORTED_EXTENSIONS:
                    continue
                rel_file = (rel_dir / fname).as_posix() if dkey != "." else fname
                by_dir[dkey].append(rel_file)

        found: list[str] = []
        dir_keys = sorted(by_dir.keys())
        idx = 0
        while len(found) < max_files:
            progressed = False
            for dkey in dir_keys:
                bucket = by_dir[dkey]
                if idx < len(bucket):
                    found.append(bucket[idx])
                    progressed = True
                    if len(found) >= max_files:
                        break
            if not progressed:
                break
            idx += 1
        return found

    @staticmethod
    def discover_changed_files(
        repo_path: str | Path, since_ref: str, max_files: int = 200
    ) -> list[str]:
        """Discovers supported source files modified since a given git ref."""
        root = Path(repo_path)
        if not (root / ".git").exists():
            return []
        safe_ref = validate_cli_arg(since_ref, name="since_ref")
        git_env = safe_git_env()
        proc = subprocess.run(
            safe_host_git_cmd(
                root, "diff", "--name-only", "--diff-filter=ACMR", f"{safe_ref}...HEAD", "--"
            ),
            capture_output=True,
            text=True,
            env=git_env,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            proc = subprocess.run(
                safe_host_git_cmd(
                    root, "diff", "--name-only", "--diff-filter=ACMR", safe_ref, "--"
                ),
                capture_output=True,
                text=True,
                env=git_env,
                timeout=15,
                check=False,
            )
        if proc.returncode != 0:
            return []
        found: list[str] = []
        for raw_line in proc.stdout.splitlines():
            rel_str = raw_line.strip().replace("\\", "/")
            if not rel_str:
                continue
            rel = Path(rel_str)
            if rel.suffix.lower() not in _SUPPORTED_EXTENSIONS:
                continue
            if _SKIP_DIRS.intersection(rel.parts):
                continue
            if (root / rel).is_file():
                found.append(rel.as_posix())
                if len(found) >= max_files:
                    break
        return found

    def scan_polyglot_patterns(
        self, repo_path: str | Path, rel_paths: list[str]
    ) -> list[RawStaticFinding]:
        """Runs deterministic offline security pattern checks for TS/JS, Go, and Rust files."""
        root = Path(repo_path)
        findings: list[RawStaticFinding] = []
        for rel in rel_paths:
            suffix = Path(rel).suffix.lower()
            if suffix in {".ts", ".tsx", ".js", ".jsx"}:
                lang_key = "js"
            elif suffix == ".go":
                lang_key = "go"
            elif suffix == ".rs":
                lang_key = "rust"
            else:
                continue
            full = root / rel
            if not full.is_file():
                continue
            lines = full.read_text(encoding="utf-8", errors="replace").splitlines()
            for lineno, line in enumerate(lines, start=1):
                stripped = line.strip()
                if stripped.startswith(("//", "/*")):
                    continue
                for rule_id, category, severity, pattern, msg in _POLYGLOT_PATTERNS[lang_key]:
                    if pattern.search(line):
                        findings.append(
                            RawStaticFinding(
                                tool="polyglot_static",
                                rule_id=rule_id,
                                category=category,
                                severity=severity,
                                file_path=rel,
                                start_line=lineno,
                                end_line=lineno,
                                message=msg,
                                code_snippet=self._snippet(lines, lineno, lineno),
                            )
                        )
        return findings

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
    def run_ruff_json(
        repo_path: str | Path, target_files: list[str] | None = None
    ) -> list[RawStaticFinding]:
        if shutil.which("ruff") is None:
            return []
        root = Path(repo_path).resolve()
        if target_files is not None:
            py_targets = [
                str(root / tf)
                for tf in target_files
                if Path(tf).suffix.lower() == ".py" and (root / tf).is_file()
            ]
            if not py_targets:
                return []
            cmd = ["ruff", "check", "--output-format", "json", *py_targets]
        else:
            cmd = ["ruff", "check", "--output-format", "json", str(repo_path)]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30,
                env=SandboxManager.sanitize_env(),
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.warning("ruff static scan failed or timed out: %s", exc)
            return []
        if not proc.stdout.strip():
            return []
        try:
            items = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return []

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
        repo_path: str | Path,
        rules_path: str = "docker/semgrep-rules.yaml",
        target_files: list[str] | None = None,
    ) -> list[RawStaticFinding]:
        resolved_rules = resolve_config_path(rules_path, "semgrep-rules.yaml")
        if shutil.which("semgrep") is None or not resolved_rules.exists():
            return []
        root = Path(repo_path).resolve()
        if target_files is not None:
            targets = [str(root / tf) for tf in target_files if (root / tf).is_file()]
            if not targets:
                return []
        else:
            targets = [str(repo_path)]
        try:
            proc = subprocess.run(
                [
                    "semgrep",
                    "scan",
                    "--config",
                    str(resolved_rules),
                    "--json",
                    "--quiet",
                    *targets,
                ],
                capture_output=True,
                text=True,
                timeout=30,
                env=SandboxManager.sanitize_env(),
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.warning("semgrep static scan failed or timed out: %s", exc)
            return []
        if not proc.stdout.strip():
            return []
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return []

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
        self,
        repo_path: str | Path,
        target_files: list[str] | None = None,
        *,
        since_ref: str | None = None,
        max_files: int = 200,
    ) -> tuple[list[str], list[RawStaticFinding]]:
        scoped = target_files is not None or bool(since_ref)
        if target_files is not None:
            rel_files = list(target_files)
        elif since_ref:
            rel_files = self.discover_changed_files(repo_path, since_ref, max_files=max_files)
        else:
            rel_files = self.discover_source_files(repo_path, max_files=max_files)

        py_files = [p for p in rel_files if Path(p).suffix.lower() == ".py"]
        findings = self.scan_python_ast(repo_path, py_files)
        findings.extend(self.scan_polyglot_patterns(repo_path, rel_files))
        if self.enable_cli_scanners:
            cli_targets = rel_files if scoped else None
            findings.extend(self.run_ruff_json(repo_path, target_files=cli_targets))
            findings.extend(self.run_semgrep_json(repo_path, target_files=cli_targets))
        return rel_files, findings
