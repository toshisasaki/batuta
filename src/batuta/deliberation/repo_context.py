import ast
import re
import subprocess
from pathlib import Path
from typing import Any

from batuta.vcs.git_safe import safe_host_git_cmd

_IGNORED_PARTS = {".venv", "venv", "__pycache__", ".git", "node_modules", ".pytest_cache"}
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
        no_block = re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL)
        cleaned = re.sub(r"//[^\n]*", "", no_block)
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
    def _list_repo_files(root: Path, limit: int = 80) -> list[str]:
        if (root / ".git").exists():
            proc = subprocess.run(
                safe_host_git_cmd(root, "ls-files"),
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                files = [
                    line.strip()
                    for line in proc.stdout.splitlines()
                    if line.strip() and not _IGNORED_PARTS.intersection(Path(line.strip()).parts)
                ]
                return files[:limit]

        collected: list[str] = []
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(root)
            if _IGNORED_PARTS.intersection(rel.parts):
                continue
            collected.append(rel.as_posix())
            if len(collected) >= limit:
                break
        return collected

    def build_deliberation_context(
        self,
        repo_path: str | Path | None,
        target_files: list[str],
        hydrated_context: dict[str, Any] | None = None,
    ) -> str:
        sections: list[str] = []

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
            sections.append("\n".join(mem_lines))

        if repo_path is not None:
            root = Path(repo_path)
            if root.exists() and root.is_dir():
                tracked = self._list_repo_files(root)
                if tracked:
                    sections.append(
                        "## Repository File Map\n" + "\n".join(f"- {f}" for f in tracked)
                    )

                target_set = set(target_files)
                sibling_dirs = {Path(tf).parent for tf in target_files}
                ast_summaries: list[str] = []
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
                                ast_summaries.append(self.summarize_python_ast(src, rel_str))
                            else:
                                ast_summaries.append(self.summarize_polyglot_symbols(src, rel_str))
                    if len(ast_summaries) >= 12:
                        break
                if ast_summaries:
                    sections.append("## Python AST Symbol Summaries\n" + "\n\n".join(ast_summaries))

                slices: list[str] = []
                for tf in target_files:
                    full = root / tf
                    if full.is_file():
                        content = full.read_text(encoding="utf-8", errors="replace")
                        if len(content) > self.max_file_chars:
                            content = content[: self.max_file_chars] + "\n... [FILE TRUNCATED]"
                        slices.append(f"### {tf}\n```\n{content}\n```")
                if slices:
                    sections.append("## Target File Slices\n" + "\n\n".join(slices))

        combined = "\n\n".join(sections) if sections else "(no local repository context available)"
        if len(combined) > self.max_total_chars:
            marker = "\n... [CONTEXT TRUNCATED]"
            combined = combined[: self.max_total_chars - len(marker)] + marker
        return combined


def _format_func_sig(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args_str = ast.unparse(node.args)
    ret = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    return f"{prefix} {node.name}({args_str}){ret}"
