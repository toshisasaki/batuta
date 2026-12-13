import ast
import os
import re
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

from batuta.polyglot_utils import strip_c_style_comments
from batuta.security import resolve_repo_path
from batuta.vcs.git_safe import safe_git_env, safe_host_git_cmd

_IGNORED_PARTS = {
    ".venv",
    "venv",
    "__pycache__",
    ".git",
    "node_modules",
    ".pytest_cache",
    "dist",
    "build",
    "target",
    ".batuta",
    ".mypy_cache",
    ".ruff_cache",
}
_POLYGLOT_EXTS = {".ts", ".tsx", ".js", ".jsx", ".rs", ".go"}


class RepoContextExtractor:
    """Extracts compact repository maps, Python AST outlines, and bounded file slices."""

    def __init__(self, max_file_chars: int = 4000, max_total_chars: int = 16000) -> None:
        self.max_file_chars = max_file_chars
        self.max_total_chars = max_total_chars

    @staticmethod
    def summarize_python_ast(source: str, rel_path: str) -> str:
        """Summarizes imports, classes/methods, and top-level function signatures via stdlib ast."""
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return f"### {rel_path}\n(unable to parse Python AST)"

        lines: list[str] = [f"### {rel_path}"]
        imports: list[str] = []
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imports.append(alias.name)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                names = ", ".join(a.name for a in node.names[:5])
                imports.append(f"{mod}: {names}")
        if imports:
            lines.append(f"imports: {', '.join(imports[:10])}")

        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                bases = ", ".join(ast.unparse(b) for b in node.bases)
                header = f"class {node.name}({bases})" if bases else f"class {node.name}"
                lines.append(f"- {header}:")
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        sig = _format_func_sig(item)
                        lines.append(f"    {sig}")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                lines.append(f"- {_format_func_sig(node)}")

        return "\n".join(lines[:35])

    @staticmethod
    def summarize_polyglot_symbols(source: str, rel_path: str) -> str:
        """Summarizes exported functions/classes/structs/traits for TS/JS/Rust/Go files."""
        cleaned = strip_c_style_comments(source)
        lines: list[str] = [f"### {rel_path}"]
        pattern = re.compile(
            r"^\s*(?:export\s+(?:default\s+)?(?:async\s+)?(?:function|class|interface|type)"
            r"|pub(?:\([^)]*\))?\s+(?:async\s+)?(?:fn|struct|enum|trait)"
            r"|func(?:\s+\([^)]*\))?)\s+[A-Za-z0-9_$]+[^\n{]*",
            flags=re.MULTILINE,
        )
        for m in pattern.finditer(cleaned):
            lines.append(f"- {m.group(0).strip()}")
        return "\n".join(lines[:35])

    @staticmethod
    def _stratified_sample_files(
        files: list[str],
        limit: int,
        target_files: list[str] | None = None,
    ) -> list[str]:
        if len(files) <= limit:
            return files

        target_set = {tf.replace("\\", "/") for tf in (target_files or [])}
        sibling_dirs = {Path(tf).parent for tf in target_set}

        prioritized: list[str] = []
        seen: set[str] = set()
        # Pass 1: always include explicit target files first
        for rel in files:
            norm = rel.replace("\\", "/")
            if norm in target_set and norm not in seen:
                prioritized.append(norm)
                seen.add(norm)
                if len(prioritized) >= limit:
                    return prioritized

        # Pass 2: include sibling files (capped at half remaining budget so other dirs stay visible)
        sibling_cap = min(limit, len(prioritized) + max(1, (limit - len(prioritized)) // 2))
        for rel in files:
            norm = rel.replace("\\", "/")
            if norm not in seen and Path(norm).parent in sibling_dirs:
                prioritized.append(norm)
                seen.add(norm)
                if len(prioritized) >= sibling_cap:
                    break

        # Round-robin across parent directories so late alphabetical dirs are never starved
        by_dir: dict[str, list[str]] = defaultdict(list)
        for rel in files:
            norm = rel.replace("\\", "/")
            if norm in seen:
                continue
            by_dir[Path(norm).parent.as_posix()].append(norm)

        dir_keys = sorted(by_dir.keys())
        idx = 0
        while len(prioritized) < limit and dir_keys:
            next_keys: list[str] = []
            for d in dir_keys:
                bucket = by_dir[d]
                if idx < len(bucket):
                    prioritized.append(bucket[idx])
                    if len(prioritized) >= limit:
                        break
                if idx + 1 < len(bucket):
                    next_keys.append(d)
            dir_keys = next_keys
            idx += 1
        return prioritized

    @classmethod
    def _list_repo_files(
        cls,
        root: Path,
        limit: int = 80,
        target_files: list[str] | None = None,
    ) -> list[str]:
        all_files: list[str] = []
        if (root / ".git").exists():
            try:
                proc = subprocess.run(
                    safe_host_git_cmd(root, "ls-files"),
                    capture_output=True,
                    text=True,
                    env=safe_git_env(),
                    timeout=10,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    all_files = [
                        line.strip().replace("\\", "/")
                        for line in proc.stdout.splitlines()
                        if line.strip()
                        and not _IGNORED_PARTS.intersection(Path(line.strip()).parts)
                    ]
            except (OSError, subprocess.TimeoutExpired):
                all_files = []

        if not all_files:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_PARTS)
                rel_dir = Path(dirpath).relative_to(root)
                if _IGNORED_PARTS.intersection(rel_dir.parts):
                    dirnames[:] = []
                    continue
                is_root = rel_dir == Path(".")
                for fname in sorted(filenames):
                    all_files.append(fname if is_root else (rel_dir / fname).as_posix())

        return cls._stratified_sample_files(all_files, limit=limit, target_files=target_files)

    @staticmethod
    def _truncate_section(text: str, budget: int) -> str:
        if budget <= 0:
            return ""
        if len(text) <= budget:
            return text
        marker = "\n... [SECTION TRUNCATED]"
        if budget <= len(marker) + 16:
            return ""
        return text[: budget - len(marker)] + marker

    def build_memory_only_context(
        self,
        hydrated_context: dict[str, Any] | None = None,
    ) -> str:
        """Builds pre-hydrated `.batuta/knowledge/` memory without pre-slicing repository source files.

        Used when delegating to local `agy` subagents so `agy` performs its own file reading,
        search, and repository investigation using its built-in tools (Antigravity ToS Section 6(b)).
        """
        lines: list[str] = [
            "## Workspace Investigation Policy",
            (
                "Inspect the repository files, symbols, git history, and tests directly in the "
                "workspace using your own built-in tools rather than relying on pre-sliced file dumps."
            ),
        ]
        if hydrated_context:
            active = hydrated_context.get("active") or []
            suspect = hydrated_context.get("suspect") or []
            semantic_lessons = hydrated_context.get("semantic_lessons") or []
            quirks = (hydrated_context.get("quirks_markdown") or "").strip()
            if active or suspect or semantic_lessons or quirks:
                lines.append("\n## Pre-Hydrated Codebase Memory (.batuta/knowledge/)")
            if active:
                lines.append("### Active Invariants & Lessons")
                for entry in active:
                    lines.append(
                        f"- [ACTIVE] [{entry.get('entry_id')}] ({entry.get('category')}): "
                        f"{entry.get('content')}"
                    )
            if suspect:
                lines.append("### Suspect Entries (Verify Against Current Code)")
                for entry in suspect:
                    lines.append(
                        f"- [SUSPECT - RE-VERIFY AGAINST CODE] [{entry.get('entry_id')}]: "
                        f"{entry.get('content')}"
                    )
            if semantic_lessons:
                lines.append("### Related Cross-Module Lessons")
                for entry in semantic_lessons:
                    lines.append(
                        f"- [RELATED] [{entry.get('entry_id')}] ({entry.get('category')}): "
                        f"{entry.get('content')}"
                    )
            if quirks:
                lines.append(f"### Repository Quirks & Gotchas\n{quirks}")
        return "\n".join(lines).strip()

    def build_deliberation_context(
        self,
        repo_path: str | Path | None,
        target_files: list[str],
        hydrated_context: dict[str, Any] | None = None,
    ) -> str:
        memory_section = ""
        file_map_section = ""
        symbol_section = ""
        slices_section = ""

        if hydrated_context:
            mem_lines: list[str] = ["## Pre-Hydrated Codebase Memory"]
            active = hydrated_context.get("active") or []
            suspect = hydrated_context.get("suspect") or []
            quirks = (hydrated_context.get("quirks_markdown") or "").strip()

            if active:
                mem_lines.append("### Active Invariants & Lessons")
                for entry in active:
                    mem_lines.append(
                        f"- [ACTIVE] [{entry.get('entry_id')}] ({entry.get('category')}): "
                        f"{entry.get('content')}"
                    )
            if suspect:
                mem_lines.append("### Suspect Entries (Verify Against Current Code)")
                for entry in suspect:
                    mem_lines.append(
                        f"- [SUSPECT - RE-VERIFY AGAINST CODE] [{entry.get('entry_id')}]: "
                        f"{entry.get('content')}"
                    )
            semantic_lessons = hydrated_context.get("semantic_lessons") or []
            if semantic_lessons:
                mem_lines.append("### Related Cross-Module Lessons")
                for entry in semantic_lessons:
                    mem_lines.append(
                        f"- [RELATED] [{entry.get('entry_id')}] ({entry.get('category')}): "
                        f"{entry.get('content')}"
                    )
            if quirks:
                mem_lines.append(f"### Repository Quirks & Gotchas\n{quirks}")
            memory_section = "\n".join(mem_lines)

        if repo_path is not None:
            root = Path(repo_path)
            if root.exists() and root.is_dir():
                tracked = self._list_repo_files(root, target_files=target_files)
                if tracked:
                    file_map_section = "## Repository File Map\n" + "\n".join(
                        f"- {f}" for f in tracked
                    )

                target_set = {tf.replace("\\", "/") for tf in target_files}
                sibling_dirs = {Path(tf).parent for tf in target_set}
                symbol_summaries: list[str] = []
                for rel_str in tracked:
                    rel_p = Path(rel_str)
                    ext = rel_p.suffix.lower()
                    if ext != ".py" and ext not in _POLYGLOT_EXTS:
                        continue
                    if rel_str in target_set or rel_p.parent in sibling_dirs:
                        full = root / rel_p
                        if full.is_file():
                            src = full.read_text(encoding="utf-8", errors="replace")
                            if ext == ".py":
                                symbol_summaries.append(self.summarize_python_ast(src, rel_str))
                            else:
                                symbol_summaries.append(
                                    self.summarize_polyglot_symbols(src, rel_str)
                                )
                    if len(symbol_summaries) >= 12:
                        break
                if symbol_summaries:
                    symbol_section = "## Codebase Symbol Summaries\n" + "\n\n".join(
                        symbol_summaries
                    )

                slices: list[str] = []
                per_file_cap = max(
                    400,
                    min(
                        self.max_file_chars,
                        (self.max_total_chars // 2) // max(1, len(target_files)),
                    ),
                )
                for tf in target_files:
                    try:
                        full = resolve_repo_path(root, tf)
                    except ValueError:
                        continue
                    if full.is_file():
                        content = full.read_text(encoding="utf-8", errors="replace")
                        if len(content) > per_file_cap:
                            content = content[:per_file_cap] + "\n... [FILE TRUNCATED]"
                        slices.append(f"### {tf}\n```\n{content}\n```")
                if slices:
                    slices_section = "## Target File Slices\n" + "\n\n".join(slices)

        named_sections = {
            "memory": memory_section,
            "slices": slices_section,
            "symbols": symbol_section,
            "file_map": file_map_section,
        }
        present = [k for k, v in named_sections.items() if v]
        if not present:
            return "(no local repository context available)"

        # Priority-based budgeting: Target File Slices and Memory are protected first;
        # Repository File Map is truncated/trimmed before higher-value code sections.
        separator_overhead = max(0, (len(present) - 1) * 2)
        remaining = max(0, self.max_total_chars - separator_overhead)

        allocated: dict[str, str] = {}
        priority_caps: list[tuple[str, float]] = [
            ("slices", 0.50),
            ("memory", 0.35),
            ("symbols", 1.0),
            ("file_map", 1.0),
        ]
        # Pass 1: reserve priority sections up to their cap (or full length if smaller)
        for key, frac in priority_caps:
            text = named_sections[key]
            if not text or remaining <= 0:
                continue
            cap = min(remaining, int(self.max_total_chars * frac)) if frac < 1.0 else remaining
            if len(text) <= cap:
                allocated[key] = text
                remaining -= len(text)
            else:
                allocated[key] = self._truncate_section(text, cap)
                remaining -= len(allocated[key])

        # Pass 2: if budget remains and slices/memory were capped, expand them with leftover budget
        for key in ("slices", "memory"):
            text = named_sections[key]
            if key in allocated and len(allocated[key]) < len(text) and remaining > 0:
                new_cap = len(allocated[key]) + remaining
                expanded = self._truncate_section(text, new_cap)
                delta = len(expanded) - len(allocated[key])
                if delta > 0:
                    allocated[key] = expanded
                    remaining -= delta

        ordered_out = [
            allocated[k] for k in ("memory", "slices", "symbols", "file_map") if allocated.get(k)
        ]
        combined = "\n\n".join(ordered_out)
        if len(combined) > self.max_total_chars:
            marker = "\n... [CONTEXT TRUNCATED]"
            combined = combined[: self.max_total_chars - len(marker)] + marker
        return combined


def _format_func_sig(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args_str = ast.unparse(node.args)
    ret = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    return f"{prefix} {node.name}({args_str}){ret}"
