import ast
import re
import subprocess
from pathlib import Path

from batuta.backlog.embeddings import DeterministicHashEmbedder, cosine_similarity
from batuta.vcs.git_safe import safe_host_git_cmd

_SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".batuta",
        "dist",
        "build",
        "target",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }
)
_SOURCE_EXTS = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".rs", ".go", ".java", ".rb"})
_SYMBOL_RE = re.compile(
    r"(?:export\s+)?(?:async\s+)?(?:function|class|interface|type|fn|struct|enum|trait|func|def)\s+([A-Za-z_][A-Za-z0-9_]*)"
)


def _list_candidate_files(repo: Path) -> list[str]:
    try:
        proc = subprocess.run(
            safe_host_git_cmd(repo, "ls-files"),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            files = [
                line.strip().replace("\\", "/")
                for line in proc.stdout.splitlines()
                if line.strip() and not line.strip().startswith(".batuta/")
            ]
            if files:
                return files
    except Exception:
        pass

    results: list[str] = []
    for path in repo.rglob("*"):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(repo).parts
        if any(part in _SKIP_DIRS for part in rel_parts):
            continue
        results.append(path.relative_to(repo).as_posix())
    return sorted(results)


def _extract_symbol_summary(file_path: Path) -> str:
    try:
        text = file_path.read_text(encoding="utf-8", errors="ignore")[:8192]
    except OSError:
        return ""
    if file_path.suffix == ".py":
        try:
            tree = ast.parse(text)
            names = [
                node.name
                for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            ]
            if names:
                return " ".join(names[:40])
        except SyntaxError:
            pass
    matches = _SYMBOL_RE.findall(text)
    return " ".join(matches[:40])


def discover_relevant_files(
    repo_path: str | Path,
    prompt_text: str,
    max_files: int = 5,
) -> list[str]:
    """Discovers candidate target files from explicit mentions or deterministic semantic similarity."""
    repo = Path(repo_path)
    if not repo.exists():
        return []

    all_files = _list_candidate_files(repo)
    if not all_files:
        return []

    source_files = [f for f in all_files if Path(f).suffix.lower() in _SOURCE_EXTS] or all_files

    # 1. Explicit file path or basename mentions in prompt
    explicit_hits: list[str] = []
    prompt_lower = prompt_text.lower()
    for rel in source_files:
        rel_lower = rel.lower()
        base_lower = Path(rel).name.lower()
        if rel_lower in prompt_lower or (
            len(base_lower) >= 5 and re.search(rf"\b{re.escape(base_lower)}\b", prompt_lower)
        ):
            explicit_hits.append(rel)
    if explicit_hits:
        return explicit_hits[:max_files]

    # 2. Semantic scoring using DeterministicHashEmbedder over (rel_path + symbols)
    embedder = DeterministicHashEmbedder()
    query_vec = embedder.embed(prompt_text)

    scored: list[tuple[float, str]] = []
    for rel in source_files:
        symbols = _extract_symbol_summary(repo / rel)
        doc_vec = embedder.embed(f"{rel} {symbols}", file_paths=[rel])
        sim = cosine_similarity(query_vec, doc_vec)
        scored.append((sim, rel))

    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    top = [rel for score, rel in scored if score > 0.0][:max_files]
    if top:
        return top

    # 3. Fallback to top-level source entrypoints
    return source_files[:max_files]
