import ast
import contextlib
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
from collections.abc import Iterator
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
from batuta.polyglot_utils import strip_c_style_comments
from batuta.security import resolve_repo_path
from batuta.vcs.git_safe import safe_git_env, safe_host_git_cmd


@contextlib.contextmanager
def _advisory_file_lock(lock_path: Path) -> Iterator[None]:
    """Cross-platform advisory lock preventing concurrent local KnowledgeStore save races."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+b") as handle:
        locked = False
        if os.name == "posix":
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            locked = True
        elif os.name == "nt":
            import msvcrt

            locking_fn = getattr(msvcrt, "locking", None)
            lk_lock = getattr(msvcrt, "LK_LOCK", None)
            if locking_fn is not None and lk_lock is not None:
                handle.seek(0)
                locking_fn(handle.fileno(), lk_lock, 1)
                locked = True
                if os.fstat(handle.fileno()).st_size == 0:
                    handle.write(b"\0")
                    handle.flush()
        try:
            yield
        finally:
            if locked:
                try:
                    if os.name == "posix":
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    elif os.name == "nt":
                        import msvcrt

                        locking_fn = getattr(msvcrt, "locking", None)
                        lk_unlck = getattr(msvcrt, "LK_UNLCK", None)
                        if locking_fn is not None and lk_unlck is not None:
                            handle.seek(0)
                            locking_fn(handle.fileno(), lk_unlck, 1)
                except OSError:
                    pass


class KnowledgeStore:
    """Manages .batuta/knowledge/ hydration and enforces the ACTIVE -> SUSPECT -> QUARANTINED -> PRUNED lifecycle."""

    def __init__(
        self,
        knowledge_dir: str | Path = ".batuta/knowledge",
        embedder: Any | None = None,
    ) -> None:
        self.knowledge_dir = Path(knowledge_dir)
        self.embedder = embedder
        self._lock = threading.RLock()
        self.entries: dict[str, KnowledgeEntry] = {}
        self.quarantined: dict[str, KnowledgeEntry] = {}
        self._embedding_cache: dict[tuple[str, str], list[float]] = {}
        self._loaded_entry_ids: set[str] = set()
        self._loaded_quarantined_ids: set[str] = set()
        self._dirty_ids: set[str] = set()
        self._pruned_ids: set[str] = set()
        self._load()

    def _read_disk_state(self) -> tuple[dict[str, KnowledgeEntry], dict[str, KnowledgeEntry]]:
        entries: dict[str, KnowledgeEntry] = {}
        quarantined: dict[str, KnowledgeEntry] = {}
        arch_path = self.knowledge_dir / "architecture_map.json"
        if arch_path.exists():
            data = json.loads(arch_path.read_text(encoding="utf-8"))
            for item in data.get("entries", []):
                entry = KnowledgeEntry(**item)
                entries[entry.entry_id] = entry

        lessons_path = self.knowledge_dir / "failure_lessons.json"
        if lessons_path.exists():
            data = json.loads(lessons_path.read_text(encoding="utf-8"))
            for item in data.get("entries", []):
                entry = KnowledgeEntry(**item)
                entries[entry.entry_id] = entry

        quar_path = self.knowledge_dir / "quarantine.json"
        if quar_path.exists():
            data = json.loads(quar_path.read_text(encoding="utf-8"))
            for item in data.get("quarantined_entries", []):
                entry = KnowledgeEntry(**item)
                quarantined[entry.entry_id] = entry
        return entries, quarantined

    def _load(self) -> None:
        entries, quarantined = self._read_disk_state()
        self.entries = entries
        self.quarantined = quarantined
        self._loaded_entry_ids = set(entries.keys())
        self._loaded_quarantined_ids = set(quarantined.keys())

    def load_quirks_markdown(self) -> str:
        quirks_path = self.knowledge_dir / "quirks_and_gotchas.md"
        if quirks_path.exists():
            return quirks_path.read_text(encoding="utf-8", errors="replace").strip()
        return ""

    @staticmethod
    def compute_git_blob_shas(repo_path: str | Path, target_files: list[str]) -> dict[str, str]:
        root = Path(repo_path)
        shas: dict[str, str] = {}
        if not target_files or not (root / ".git").exists():
            return shas

        norm_to_orig: dict[str, list[str]] = {}
        for rel_path in target_files:
            norm = rel_path.replace("\\", "/").lstrip("./")
            norm_to_orig.setdefault(norm, []).append(rel_path)

        norm_paths = list(norm_to_orig.keys())
        git_env = safe_git_env()
        proc = subprocess.run(
            safe_host_git_cmd(root, "ls-tree", "-z", "HEAD", "--", *norm_paths),
            capture_output=True,
            text=True,
            env=git_env,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            for entry in proc.stdout.split("\0"):
                if not entry or "\t" not in entry:
                    continue
                meta, path_str = entry.split("\t", 1)
                parts = meta.split()
                if len(parts) >= 3 and parts[1] == "blob":
                    blob_sha = parts[2]
                    for orig in norm_to_orig.get(path_str, ()):
                        shas[orig] = blob_sha

        missing_files: list[tuple[str, str]] = []
        for rel_path in target_files:
            if rel_path in shas:
                continue
            try:
                full_file = resolve_repo_path(root, rel_path)
            except ValueError:
                continue
            if full_file.is_file():
                missing_files.append((rel_path, str(full_file)))

        if missing_files:
            stdin_payload = "\n".join(full for _, full in missing_files) + "\n"
            hash_proc = subprocess.run(
                safe_host_git_cmd(root, "hash-object", "--stdin-paths"),
                input=stdin_payload,
                capture_output=True,
                text=True,
                env=git_env,
                timeout=15,
                check=False,
            )
            if hash_proc.returncode == 0:
                out_lines = [line.strip() for line in hash_proc.stdout.splitlines() if line.strip()]
                if len(out_lines) == len(missing_files):
                    for (rel_path, _), blob_sha in zip(missing_files, out_lines, strict=True):
                        shas[rel_path] = blob_sha
        return shas

    @staticmethod
    def _extract_polyglot_signatures(source: str, suffix: str) -> list[str]:
        cleaned = strip_c_style_comments(source)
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
            try:
                full_file = resolve_repo_path(root, rel_path)
            except ValueError:
                continue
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
                        prefix = "async_func" if isinstance(node, ast.AsyncFunctionDef) else "func"
                        ret = f"->{ast.unparse(node.returns)}" if node.returns else ""
                        signatures.append(f"{prefix}:{node.name}({ast.unparse(node.args)}){ret}")
                    elif isinstance(node, ast.ClassDef):
                        bases = ",".join(ast.unparse(b) for b in node.bases)
                        methods = sorted(
                            f"{'async ' if isinstance(item, ast.AsyncFunctionDef) else ''}"
                            f"{item.name}({ast.unparse(item.args)})"
                            f"{f'->{ast.unparse(item.returns)}' if item.returns else ''}"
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

            if current_blob_shas and entry.git_blob_sha and len(entry.target_files) == 1:
                tf = entry.target_files[0]
                if tf in current_blob_shas and current_blob_shas[tf] != entry.git_blob_sha:
                    if (
                        current_ast_hashes is not None
                        and entry.ast_symbol_hash is not None
                        and current_ast_hashes.get(tf) == entry.ast_symbol_hash
                    ):
                        entry.git_blob_sha = current_blob_shas[tf]
                        self._dirty_ids.add(entry.entry_id)
                    else:
                        if entry.state != "SUSPECT":
                            entry.state = "SUSPECT"
                            self._dirty_ids.add(entry.entry_id)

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
        embedder: Any | None = None,
    ) -> list[KnowledgeEntry]:
        """Retrieves top-K ACTIVE knowledge entries semantically related to query_text."""
        if not query_text.strip() or top_k <= 0:
            return []
        from batuta.backlog.embeddings import (
            DeterministicHashEmbedder,
            batch_embed,
            cosine_similarity,
            embedder_signature,
        )

        excluded = exclude_ids or set()
        active_embedder = embedder or self.embedder or DeterministicHashEmbedder()
        embedder_key = embedder_signature(active_embedder)
        query_vec = active_embedder.embed(query_text)

        with self._lock:
            candidates = [
                entry
                for entry in self.entries.values()
                if entry.state == "ACTIVE" and entry.entry_id not in excluded
            ]

        uncached_entries: list[tuple[tuple[str, str], KnowledgeEntry]] = []
        entry_vecs: dict[str, list[float]] = {}
        for entry in candidates:
            files_sig = ",".join(sorted(entry.target_files))
            cache_key = (
                f"{embedder_key}:{entry.entry_id}:{entry.category}:{files_sig}",
                entry.content,
            )
            doc_vec = self._embedding_cache.get(cache_key)
            if doc_vec is not None and len(doc_vec) == len(query_vec):
                entry_vecs[entry.entry_id] = doc_vec
            else:
                uncached_entries.append((cache_key, entry))

        if uncached_entries:
            batch_inputs = [
                (f"{e.category} {' '.join(e.target_files)} {e.content}", e.target_files)
                for _, e in uncached_entries
            ]
            computed = batch_embed(active_embedder, batch_inputs)
            with self._lock:
                for (cache_key, entry), doc_vec in zip(uncached_entries, computed, strict=True):
                    self._embedding_cache[cache_key] = doc_vec
                    entry_vecs[entry.entry_id] = doc_vec
                if len(self._embedding_cache) > 2048:
                    self._embedding_cache.clear()

        scored: list[tuple[float, KnowledgeEntry]] = []
        for entry in candidates:
            doc_vec = entry_vecs.get(entry.entry_id)
            if not doc_vec:
                continue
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
            self._pruned_ids.add(entry_id)
            self._dirty_ids.discard(entry_id)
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
            self._dirty_ids.add(entry_id)
            return RetrospectiveAction(
                action_type="VALIDATE",
                entry_id=entry_id,
                reasoning="Re-validated as accurate during run.",
            )

        if mark_suspect and entry.state == "ACTIVE":
            entry.state = "SUSPECT"
            self._dirty_ids.add(entry_id)
            return RetrospectiveAction(
                action_type="MARK_SUSPECT",
                entry_id=entry_id,
                reasoning="Marked SUSPECT due to file hash mismatch or unreferenced threshold.",
            )

        if validated is False:
            entry.failure_count += 1
            self._dirty_ids.add(entry_id)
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
                if entry.unreferenced_runs != 0:
                    entry.unreferenced_runs = 0
                    self._dirty_ids.add(entry.entry_id)
                continue
            entry.unreferenced_runs += 1
            self._dirty_ids.add(entry.entry_id)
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
        self._dirty_ids.add(insight_id)
        self._pruned_ids.discard(insight_id)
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
        with self._lock, _advisory_file_lock(self.knowledge_dir / ".lock"):
            disk_entries, disk_quarantined = self._read_disk_state()

            # Merge concurrent additions on disk with this instance's mutations and prunes
            # (never resurrect unmodified entries that another process quarantined or pruned)
            merged_entries = dict(disk_entries)
            merged_quarantined = dict(disk_quarantined)

            for pid in self._pruned_ids:
                merged_entries.pop(pid, None)
                merged_quarantined.pop(pid, None)

            for eid, entry in self.entries.items():
                if eid in self._dirty_ids or eid not in self._loaded_entry_ids:
                    merged_entries[eid] = entry
                    merged_quarantined.pop(eid, None)

            for qid, qentry in self.quarantined.items():
                if qid in self._dirty_ids or qid not in self._loaded_quarantined_ids:
                    merged_quarantined[qid] = qentry
                    merged_entries.pop(qid, None)

            self.entries = merged_entries
            self.quarantined = merged_quarantined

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
            self._loaded_entry_ids = set(self.entries.keys())
            self._loaded_quarantined_ids = set(self.quarantined.keys())
            self._dirty_ids.clear()
            self._pruned_ids.clear()

    @staticmethod
    def _atomic_write_json(target_path: Path, payload: dict[str, Any]) -> None:
        rendered = json.dumps(payload, indent=2) + "\n"
        if target_path.exists():
            try:
                if target_path.read_text(encoding="utf-8") == rendered:
                    return
            except OSError:
                pass
        fd, tmp_name = tempfile.mkstemp(
            dir=str(target_path.parent), prefix=f".{target_path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(rendered)
            os.replace(tmp_name, target_path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
