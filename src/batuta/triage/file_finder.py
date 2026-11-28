import ast
import os
import re
import subprocess
from pathlib import Path
from typing import Any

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
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        rel_dir = Path(dirpath).relative_to(repo)
        if any(part in _SKIP_DIRS for part in rel_dir.parts):
            dirnames[:] = []
            continue
        is_root = rel_dir == Path(".")
        for fname in filenames:
            results.append(fname if is_root else (rel_dir / fname).as_posix())
    return sorted(results)


def _extract_symbol_summary(file_path: Path) -> str:
    try:
        with file_path.open("r", encoding="utf-8", errors="ignore") as handle:
            raw = handle.read(8193)
    except OSError:
        return ""
    is_truncated = len(raw) > 8192
    text = raw[:8192]
    if file_path.suffix == ".py" and not is_truncated:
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


def _prerank_candidates_by_path(
    source_files: list[str],
    prompt_text: str,
    max_candidates: int,
) -> list[str]:
    """Pre-ranks candidate paths without opening files so large repos stay O(max_candidates) I/O."""
    if len(source_files) <= max_candidates:
        return source_files
    query_tokens = set(re.findall(r"[a-z0-9]{2,}", prompt_text.lower()))
    fast_embedder = DeterministicHashEmbedder()
    q_vec = fast_embedder.embed(prompt_text)

    ranked: list[tuple[int, float, str]] = []
    for rel in source_files:
        path_tokens = set(re.findall(r"[a-z0-9]{2,}", rel.lower()))
        overlap = len(query_tokens & path_tokens)
        p_vec = fast_embedder.embed(rel, file_paths=[rel])
        sim = cosine_similarity(q_vec, p_vec)
        ranked.append((overlap, sim, rel))
    ranked.sort(key=lambda item: (-item[0], -item[1], item[2]))
    return [rel for _, _, rel in ranked[:max_candidates]]


def discover_relevant_files(
    repo_path: str | Path,
    prompt_text: str,
    max_files: int = 5,
    *,
    embedder: Any | None = None,
    max_symbol_reads: int = 120,
) -> list[str]:
    """Discovers candidate target files from explicit mentions or bounded semantic similarity."""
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

    # 2. Pre-filter large repos by path tokens before reading symbol summaries from disk
    candidates = _prerank_candidates_by_path(
        source_files, prompt_text, max_candidates=max(1, int(max_symbol_reads))
    )

    # 3. Semantic scoring using configured embedder (or DeterministicHashEmbedder fallback)
    active_embedder = embedder or DeterministicHashEmbedder()
    query_vec = active_embedder.embed(prompt_text)

    scored: list[tuple[float, str]] = []
    for rel in candidates:
        symbols = _extract_symbol_summary(repo / rel)
        doc_vec = active_embedder.embed(f"{rel} {symbols}", file_paths=[rel])
        sim = cosine_similarity(query_vec, doc_vec)
        scored.append((sim, rel))

    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    top = [rel for score, rel in scored if score > 0.0][:max_files]
    if top:
        return top

    # 4. Fallback to top-level source entrypoints
    return candidates[:max_files]
