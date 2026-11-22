import ast
import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from batuta.knowledge.schemas import (
    AnnotationPhase,
    CandidateInsight,
    KnowledgeEntry,
    RetrospectiveAction,
    SessionAnnotation,
)


class KnowledgeStore:
    """Manages .batuta/knowledge/ hydration and enforces the ACTIVE -> SUSPECT -> QUARANTINED -> PRUNED lifecycle."""

    def __init__(self, knowledge_dir: str | Path = ".batuta/knowledge") -> None:
        self.knowledge_dir = Path(knowledge_dir)
        self.entries: dict[str, KnowledgeEntry] = {}
        self.quarantined: dict[str, KnowledgeEntry] = {}
        self._embedding_cache: dict[tuple[str, str], list[float]] = {}
        self._load()

    def _load(self) -> None:
        arch_path = self.knowledge_dir / "architecture_map.json"
        if arch_path.exists():
            data = json.loads(arch_path.read_text())
            for item in data.get("entries", []):
                entry = KnowledgeEntry(**item)
                self.entries[entry.entry_id] = entry

        lessons_path = self.knowledge_dir / "failure_lessons.json"
        if lessons_path.exists():
            data = json.loads(lessons_path.read_text())
            for item in data.get("entries", []):
                entry = KnowledgeEntry(**item)
                self.entries[entry.entry_id] = entry

        quar_path = self.knowledge_dir / "quarantine.json"
        if quar_path.exists():
            data = json.loads(quar_path.read_text())
            for item in data.get("quarantined_entries", []):
                entry = KnowledgeEntry(**item)
                self.quarantined[entry.entry_id] = entry

    def load_quirks_markdown(self) -> str:
        quirks_path = self.knowledge_dir / "quirks_and_gotchas.md"
        if quirks_path.exists():
            return quirks_path.read_text().strip()
        return ""

    @staticmethod
    def compute_git_blob_shas(repo_path: str | Path, target_files: list[str]) -> dict[str, str]:
        root = Path(repo_path)
        shas: dict[str, str] = {}
        if not (root / ".git").exists():
            return shas

        for rel_path in target_files:
            proc = subprocess.run(
                ["git", "-C", str(root), "rev-parse", f"HEAD:{rel_path}"],
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                shas[rel_path] = proc.stdout.strip()
                continue

            full_file = root / rel_path
            if full_file.is_file():
                hash_proc = subprocess.run(
                    ["git", "-C", str(root), "hash-object", str(full_file)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if hash_proc.returncode == 0 and hash_proc.stdout.strip():
                    shas[rel_path] = hash_proc.stdout.strip()
        return shas

    @staticmethod
    def _extract_polyglot_signatures(source: str, suffix: str) -> list[str]:
        # Strip C-style /* ... */ and // ... comments before extracting structural signatures
        no_block = re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL)
        cleaned = re.sub(r"//[^\n]*", "", no_block)
        sigs: list[str] = []
        if suffix in (".ts", ".tsx", ".js", ".jsx"):
            for m in re.finditer(
                r"^\s*export\s+(?:default\s+)?(?:async\s+)?(function|class|interface|type)\s+([A-Za-z0-9_$]+)\s*(\([^)]*\))?",
                cleaned,
                flags=re.MULTILINE,
            ):
                kind, name, params = m.group(1), m.group(2), (m.group(3) or "").strip()
                compact = re.sub(r"\s+", "", params)
                sigs.append(f"ts:{kind}:{name}{compact}")
        elif suffix == ".rs":
            for m in re.finditer(
                r"^\s*pub(?:\([^)]*\))?\s+(?:async\s+)?(fn|struct|enum|trait)\s+([A-Za-z0-9_]+)\s*(\([^)]*\))?",
                cleaned,
                flags=re.MULTILINE,
            ):
                kind, name, params = m.group(1), m.group(2), (m.group(3) or "").strip()
                compact = re.sub(r"\s+", "", params)
                sigs.append(f"rs:{kind}:{name}{compact}")
        elif suffix == ".go":
            for m in re.finditer(
                r"^\s*func\s+(?:\([^)]*\)\s+)?([A-Za-z0-9_]+)\s*(\([^)]*\))",
                cleaned,
                flags=re.MULTILINE,
            ):
                name, params = m.group(1), m.group(2)
                compact = re.sub(r"\s+", "", params)
                sigs.append(f"go:func:{name}{compact}")
        return sigs

    @staticmethod
    def compute_ast_symbol_hashes(repo_path: str | Path, target_files: list[str]) -> dict[str, str]:
        """Computes canonical AST/structural symbol digests ignoring comments and formatting."""
        root = Path(repo_path)
        hashes: dict[str, str] = {}
        polyglot_exts = {".ts", ".tsx", ".js", ".jsx", ".rs", ".go"}
        for rel_path in target_files:
            suffix = Path(rel_path).suffix.lower()
            if suffix != ".py" and suffix not in polyglot_exts:
                continue
            full_file = root / rel_path
            if not full_file.is_file():
                continue
            source = full_file.read_text(encoding="utf-8", errors="replace")

            if suffix == ".py":
                try:
                    tree = ast.parse(source)
                except SyntaxError:
                    continue
                signatures: list[str] = []
                for node in tree.body:
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        args = ",".join(a.arg for a in node.args.args)
                        signatures.append(f"func:{node.name}({args})")
                    elif isinstance(node, ast.ClassDef):
                        bases = ",".join(ast.unparse(b) for b in node.bases)
                        methods = sorted(
                            f"{item.name}({','.join(a.arg for a in item.args.args)})"
                            for item in node.body
                            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                        )
                        signatures.append(f"class:{node.name}[{bases}]:{','.join(methods)}")
            else:
                signatures = KnowledgeStore._extract_polyglot_signatures(source, suffix)

            signatures.sort()
            digest = hashlib.sha256("\n".join(signatures).encode("utf-8")).hexdigest()[:16]
            hashes[rel_path] = digest
        return hashes

    def hydrate_for_files(
        self,
        target_files: list[str],
        current_blob_shas: dict[str, str] | None = None,
        current_ast_hashes: dict[str, str] | None = None,
    ) -> dict[str, list[KnowledgeEntry]]:
        """Hydrates ACTIVE and SUSPECT knowledge entries matching target_files."""
        target_set = set(target_files)
        active_matches: list[KnowledgeEntry] = []
        suspect_matches: list[KnowledgeEntry] = []

        for entry in self.entries.values():
            if entry.state in ("QUARANTINED", "PRUNED"):
                continue
            if not target_set.intersection(entry.target_files):
                continue

            if current_blob_shas and entry.git_blob_sha:
                for tf in entry.target_files:
                    if tf in current_blob_shas and current_blob_shas[tf] != entry.git_blob_sha:
                        if (
                            current_ast_hashes is not None
                            and entry.ast_symbol_hash is not None
                            and current_ast_hashes.get(tf) == entry.ast_symbol_hash
                        ):
                            entry.git_blob_sha = current_blob_shas[tf]
                        else:
                            entry.state = "SUSPECT"

            if entry.state == "ACTIVE":
                active_matches.append(entry)
            elif entry.state == "SUSPECT":
                suspect_matches.append(entry)

        return {"active": active_matches, "suspect": suspect_matches}

    def retrieve_semantic_entries(
        self,
        query_text: str,
        *,
        exclude_ids: set[str] | None = None,
        top_k: int = 3,
        min_similarity: float = 0.25,
    ) -> list[KnowledgeEntry]:
        """Retrieves top-K ACTIVE knowledge entries semantically related to query_text."""
        if not query_text.strip() or top_k <= 0:
            return []
        from batuta.backlog.embeddings import DeterministicHashEmbedder, cosine_similarity

        excluded = exclude_ids or set()
        embedder = DeterministicHashEmbedder()
        query_vec = embedder.embed(query_text)

        scored: list[tuple[float, KnowledgeEntry]] = []
        for entry in self.entries.values():
            if entry.state != "ACTIVE" or entry.entry_id in excluded:
                continue
            cache_key = (entry.entry_id, entry.content)
            doc_vec = self._embedding_cache.get(cache_key)
            if doc_vec is None:
                doc_text = f"{entry.category} {' '.join(entry.target_files)} {entry.content}"
                doc_vec = embedder.embed(doc_text, file_paths=entry.target_files)
                self._embedding_cache[cache_key] = doc_vec
            sim = cosine_similarity(query_vec, doc_vec)
            if sim >= min_similarity:
                scored.append((sim, entry))

        scored.sort(key=lambda pair: (-pair[0], pair[1].entry_id))
        return [entry for _, entry in scored[:top_k]]

    def transition_entry(
        self,
        entry_id: str,
        validated: bool | None = None,
        mark_suspect: bool = False,
        prune_confirmed: bool = False,
    ) -> RetrospectiveAction:
        """Enforces strict phased lifecycle: ACTIVE -> SUSPECT -> QUARANTINED -> PRUNED."""
        if entry_id in self.quarantined and prune_confirmed:
            entry = self.quarantined.pop(entry_id)
            entry.state = "PRUNED"
            return RetrospectiveAction(
                action_type="PRUNE",
                entry_id=entry_id,
                reasoning="Entry confirmed obsolete after quarantine retention window.",
            )

        entry = self.entries[entry_id]

        if validated is True:
            entry.state = "ACTIVE"
            entry.verification_count += 1
            entry.failure_count = 0
            entry.unreferenced_runs = 0
            return RetrospectiveAction(
                action_type="VALIDATE",
                entry_id=entry_id,
                reasoning="Re-validated as accurate during run.",
            )

        if mark_suspect and entry.state == "ACTIVE":
            entry.state = "SUSPECT"
            return RetrospectiveAction(
                action_type="MARK_SUSPECT",
                entry_id=entry_id,
                reasoning="Marked SUSPECT due to file hash mismatch or unreferenced threshold.",
            )

        if validated is False:
            entry.failure_count += 1
            if entry.state == "ACTIVE" and entry.failure_count == 1:
                entry.state = "SUSPECT"
                return RetrospectiveAction(
                    action_type="MARK_SUSPECT",
                    entry_id=entry_id,
                    reasoning="First verification contradiction; moved to SUSPECT before quarantine.",
                )
            else:
                entry.state = "QUARANTINED"
                entry.quarantined_at = datetime.now(UTC).isoformat()
                self.quarantined[entry_id] = self.entries.pop(entry_id)
                return RetrospectiveAction(
                    action_type="QUARANTINE",
                    entry_id=entry_id,
                    reasoning="Confirmed invalid or repeated failures; moved to quarantine.json.",
                )

        return RetrospectiveAction(
            action_type="VALIDATE",
            entry_id=entry_id,
            reasoning="No state change required.",
        )

    def record_file_touch(
        self, touched_files: list[str], referenced_entry_ids: list[str]
    ) -> list[RetrospectiveAction]:
        touched_set = set(touched_files)
        referenced_set = set(referenced_entry_ids)
        actions: list[RetrospectiveAction] = []

        for entry in list(self.entries.values()):
            if entry.state != "ACTIVE":
                continue
            if not touched_set.intersection(entry.target_files):
                continue
            if entry.entry_id in referenced_set:
                entry.unreferenced_runs = 0
                continue
            entry.unreferenced_runs += 1
            if entry.unreferenced_runs >= 5:
                actions.append(self.transition_entry(entry.entry_id, mark_suspect=True))

        return actions

    def prune_expired_quarantine(
        self, now: datetime | None = None, retention_days: int = 30
    ) -> list[RetrospectiveAction]:
        current_time = now or datetime.now(UTC)
        cutoff = timedelta(days=retention_days)
        actions: list[RetrospectiveAction] = []

        for entry_id, entry in list(self.quarantined.items()):
            if not entry.quarantined_at:
                continue
            quarantined_dt = datetime.fromisoformat(entry.quarantined_at)
            if quarantined_dt.tzinfo is None:
                quarantined_dt = quarantined_dt.replace(tzinfo=UTC)
            if current_time - quarantined_dt >= cutoff:
                actions.append(self.transition_entry(entry_id, prune_confirmed=True))

        return actions

    def add_insight(
        self,
        insight_id: str,
        insight: CandidateInsight,
        commit_sha: str = "HEAD",
        git_blob_sha: str | None = None,
        ast_symbol_hash: str | None = None,
    ) -> KnowledgeEntry:
        entry = KnowledgeEntry(
            entry_id=insight_id,
            category=insight.category,
            target_files=insight.target_files,
            git_blob_sha=git_blob_sha,
            ast_symbol_hash=ast_symbol_hash,
            content=f"{insight.summary} (Evidence: {insight.evidence})",
            state="ACTIVE",
            verification_count=1,
            created_at_commit=commit_sha,
            last_validated_commit=commit_sha,
        )
        self.entries[insight_id] = entry
        return entry

    @staticmethod
    def record_annotation(
        phase: AnnotationPhase,
        attempt: int,
        message: str,
        target_files: list[str] | None = None,
        suspect_entry_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        annotation = SessionAnnotation(
            phase=phase,
            attempt=attempt,
            target_files=target_files or [],
            message=message,
            suspect_entry_ids=suspect_entry_ids or [],
        )
        return annotation.model_dump()

    def save(self) -> None:
        self.knowledge_dir.mkdir(parents=True, exist_ok=True)
        arch_entries = [
            e.model_dump()
            for e in self.entries.values()
            if e.category in ("INVARIANT", "GOTCHA", "COMPONENT_BOUNDARY")
        ]
        lesson_entries = [
            e.model_dump() for e in self.entries.values() if e.category == "FAILURE_LESSON"
        ]
        quarantined_entries = [e.model_dump() for e in self.quarantined.values()]

        self._atomic_write_json(
            self.knowledge_dir / "architecture_map.json", {"entries": arch_entries}
        )
        self._atomic_write_json(
            self.knowledge_dir / "failure_lessons.json", {"entries": lesson_entries}
        )
        self._atomic_write_json(
            self.knowledge_dir / "quarantine.json",
            {"quarantined_entries": quarantined_entries},
        )

    @staticmethod
    def _atomic_write_json(target_path: Path, payload: dict[str, Any]) -> None:
        fd, tmp_name = tempfile.mkstemp(
            dir=str(target_path.parent), prefix=f".{target_path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
                handle.write("\n")
            os.replace(tmp_name, target_path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
