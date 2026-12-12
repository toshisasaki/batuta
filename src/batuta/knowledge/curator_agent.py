import ast
import subprocess
from pathlib import Path
from typing import Any

from batuta.deliberation.repo_context import RepoContextExtractor
from batuta.gateway.model_registry import ModelRegistry
from batuta.gateway.structured_json import invoke_structured_json
from batuta.knowledge.retrospective import RetrospectiveCurator
from batuta.knowledge.schemas import (
    CandidateInsight,
    RetrospectiveAction,
    RetrospectiveReport,
)
from batuta.knowledge.store import KnowledgeStore
from batuta.vcs.git_safe import safe_host_git_cmd

_INDEXABLE_SOURCE_PREFIXES = ("src/", "app/", "pkg/", "cmd/", "lib/", "internal/")
_INDEXABLE_SOURCE_EXTS = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs"})
_TEST_FILE_SUFFIXES = (
    "_test.go",
    "_test.rs",
    "_test.py",
    ".test.ts",
    ".test.tsx",
    ".test.js",
    ".test.jsx",
    ".spec.ts",
    ".spec.tsx",
    ".spec.js",
    ".spec.jsx",
)

_CURATOR_FAILURE_PROMPT = """\
You are Batuta's Retrospective & Knowledge Curator Agent (Rank 1).
Distill the provided verification or peer-review failure diagnostics into ONE concise, reusable
FAILURE_LESSON CandidateInsight JSON object so future runs avoid repeating the same mistake.
Return ONLY valid JSON:
{"category": "FAILURE_LESSON", "target_files": [str], "summary": str, "evidence": str, "confidence_score": 0.9}
"""


class RetrospectiveCuratorAgent:
    """Post-run and post-merge Knowledge Curator backed by Rank 1 ModelRegistry + deterministic rules."""

    agent_name: str = "knowledge_curator"

    def __init__(
        self,
        store: KnowledgeStore,
        model_registry: ModelRegistry | None = None,
        dry_run: bool = False,
    ) -> None:
        self.store = store
        self.model_registry = model_registry
        self.dry_run = dry_run

    def _distill_failure_lesson(
        self,
        ticket_id: str,
        target_files: list[str],
        failure_diagnostics: list[str],
    ) -> CandidateInsight:
        joined = "; ".join(failure_diagnostics)[:600]
        if (
            self.model_registry is not None
            and not self.dry_run
            and not self.model_registry.resolves_to_agy_cli(1, self.agent_name)
        ):
            try:
                return invoke_structured_json(
                    self.model_registry,
                    requested_rank=1,
                    agent_name=self.agent_name,
                    messages=[
                        {"role": "system", "content": _CURATOR_FAILURE_PROMPT},
                        {
                            "role": "user",
                            "content": (
                                f"Ticket: {ticket_id}\n"
                                f"Target files: {', '.join(target_files)}\n"
                                f"Diagnostics:\n{joined}"
                            ),
                        },
                    ],
                    schema_cls=CandidateInsight,
                    extra_fields={"category": "FAILURE_LESSON"},
                    default_fields={"target_files": target_files},
                    temperature=0.0,
                    inject_model_routing=False,
                    max_attempts=1,
                )
            except Exception:
                pass

        return CandidateInsight(
            category="FAILURE_LESSON",
            target_files=target_files,
            summary=f"Verification failure lesson from {ticket_id}",
            evidence=joined[:400],
            confidence_score=0.85,
        )

    def curate_post_run(
        self,
        *,
        ticket_id: str,
        repo_path: str | Path | None,
        target_files: list[str],
        candidate_insights: list[CandidateInsight],
        invalidated_entry_ids: list[str],
        validated_entry_ids: list[str],
        failure_diagnostics: list[str] | None = None,
        session_annotations: list[dict[str, Any]] | None = None,
        commit_sha: str = "HEAD",
        persist: bool = True,
    ) -> RetrospectiveReport:
        insights = list(candidate_insights)
        has_failure_lesson = any(i.category == "FAILURE_LESSON" for i in insights)
        if failure_diagnostics and not has_failure_lesson:
            insights.append(
                self._distill_failure_lesson(ticket_id, target_files, failure_diagnostics)
            )

        blob_shas: dict[str, str] = {}
        ast_hashes: dict[str, str] = {}
        if repo_path is not None and Path(repo_path).exists():
            blob_shas = self.store.compute_git_blob_shas(repo_path, target_files)
            ast_hashes = self.store.compute_ast_symbol_hashes(repo_path, target_files)

        curator = RetrospectiveCurator(self.store)
        return curator.run_retrospective(
            ticket_id=ticket_id,
            candidate_insights=insights,
            invalidated_entry_ids=invalidated_entry_ids,
            validated_entry_ids=validated_entry_ids,
            commit_sha=commit_sha,
            persist=persist,
            session_annotations=session_annotations,
            current_blob_shas=blob_shas or None,
            current_ast_hashes=ast_hashes or None,
        )

    @staticmethod
    def _inspect_merge_diff(
        repo_path: Path, merge_commit_sha: str
    ) -> tuple[list[str], list[str], list[str]]:
        """Returns (added_files, modified_files, deleted_files) for merge_commit_sha."""
        if not (repo_path / ".git").exists():
            return [], [], []
        proc = subprocess.run(
            safe_host_git_cmd(
                repo_path,
                "diff-tree",
                "--no-commit-id",
                "--name-status",
                "-r",
                "-m",
                "--first-parent",
                merge_commit_sha,
            ),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            return [], [], []

        added: list[str] = []
        modified: list[str] = []
        deleted: list[str] = []
        for line in proc.stdout.splitlines():
            parts = line.strip().split("\t")
            if len(parts) < 2:
                continue
            status = parts[0]
            if status.startswith("R") and len(parts) >= 3:
                old_path = parts[1].replace("\\", "/")
                new_path = parts[2].replace("\\", "/")
                deleted.append(old_path)
                added.append(new_path)
                modified.append(new_path)
                continue
            rel_path = parts[-1].replace("\\", "/")
            if status.startswith("A"):
                added.append(rel_path)
            elif status.startswith("D"):
                deleted.append(rel_path)
            elif status.startswith("M"):
                modified.append(rel_path)
        return added, modified, deleted

    @staticmethod
    def _is_indexable_module(rel_path: str) -> bool:
        norm = rel_path.replace("\\", "/").lstrip("/")
        path_obj = Path(norm)
        if path_obj.suffix.lower() not in _INDEXABLE_SOURCE_EXTS:
            return False
        if not norm.startswith(_INDEXABLE_SOURCE_PREFIXES):
            return False
        parts_lower = {part.lower() for part in path_obj.parts}
        if parts_lower & {"tests", "test", "__tests__"}:
            return False
        name_lower = path_obj.name.lower()
        return not (name_lower.startswith("test_") or name_lower.endswith(_TEST_FILE_SUFFIXES))

    @staticmethod
    def _summarize_new_module(repo_path: Path, rel_path: str) -> str:
        from batuta.security import resolve_repo_path

        try:
            full = resolve_repo_path(repo_path, rel_path)
        except ValueError:
            return f"New module {rel_path}"
        if not full.is_file():
            return f"New module {rel_path}"
        source = full.read_text(encoding="utf-8", errors="replace")
        ext = full.suffix.lower()

        if ext == ".py":
            try:
                tree = ast.parse(source)
            except SyntaxError:
                return f"New module {rel_path}"

            classes = [n.name for n in tree.body if isinstance(n, ast.ClassDef)]
            funcs = [
                n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            parts: list[str] = []
            if classes:
                parts.append(f"classes: {', '.join(classes[:8])}")
            if funcs:
                parts.append(f"functions: {', '.join(funcs[:8])}")
            detail = "; ".join(parts) if parts else "module boundary"
            return f"Component boundary for {rel_path} ({detail})"

        summary_block = RepoContextExtractor.summarize_polyglot_symbols(source, rel_path)
        exports = [
            line[2:].strip()
            for line in summary_block.splitlines()[1:]
            if line.startswith("- ") and line[2:].strip()
        ]
        detail = f"exports: {', '.join(exports[:8])}" if exports else "module boundary"
        return f"Component boundary for {rel_path} ({detail})"

    def sync_merged_pr(
        self,
        ticket_id: str,
        repo_path: str | Path,
        merge_commit_sha: str = "HEAD",
        changed_files: list[str] | None = None,
        deleted_files: list[str] | None = None,
        persist: bool = True,
    ) -> RetrospectiveReport:
        root = Path(repo_path)
        added_files: list[str] = []
        if changed_files is None and deleted_files is None:
            added_files, mod_files, del_files = self._inspect_merge_diff(root, merge_commit_sha)
            effective_changed = list(dict.fromkeys([*added_files, *mod_files]))
            effective_deleted = del_files
        else:
            effective_changed = list(changed_files or [])
            effective_deleted = list(deleted_files or [])
            added_files = [f for f in effective_changed if self._is_indexable_module(f)]

        blob_shas = self.store.compute_git_blob_shas(root, effective_changed)
        ast_hashes = self.store.compute_ast_symbol_hashes(root, effective_changed)
        changed_set = set(effective_changed)
        deleted_set = set(effective_deleted)

        actions: list[RetrospectiveAction] = []
        promoted_insights: list[CandidateInsight] = []

        for entry_id, entry in list(self.store.entries.items()):
            if entry.state in ("QUARANTINED", "PRUNED"):
                continue

            if entry.target_files and all(tf in deleted_set for tf in entry.target_files):
                if entry.state == "ACTIVE":
                    actions.append(self.store.transition_entry(entry_id, mark_suspect=True))
                else:
                    actions.append(self.store.transition_entry(entry_id, validated=False))
                continue

            overlap = [tf for tf in entry.target_files if tf in changed_set]
            if not overlap:
                continue

            ast_overlap = [tf for tf in overlap if tf in ast_hashes]
            ast_unchanged = bool(
                entry.ast_symbol_hash
                and ast_overlap
                and all(ast_hashes[tf] == entry.ast_symbol_hash for tf in ast_overlap)
            )
            if ast_unchanged:
                actions.append(self.store.transition_entry(entry_id, validated=True))
                if len(overlap) == 1 and overlap[0] in blob_shas:
                    entry.git_blob_sha = blob_shas[overlap[0]]
                entry.last_validated_commit = merge_commit_sha
            elif entry.state == "ACTIVE":
                actions.append(self.store.transition_entry(entry_id, mark_suspect=True))

        # Generate COMPONENT_BOUNDARY entries for newly added polyglot source modules
        existing_targets = {
            tf
            for e in self.store.entries.values()
            if e.category == "COMPONENT_BOUNDARY"
            for tf in e.target_files
        }
        next_idx = 1
        for rel_path in added_files:
            if not self._is_indexable_module(rel_path):
                continue
            if rel_path in existing_targets:
                continue
            summary = self._summarize_new_module(root, rel_path)
            insight = CandidateInsight(
                category="COMPONENT_BOUNDARY",
                target_files=[rel_path],
                summary=summary,
                evidence=f"Added in merged PR for {ticket_id} ({merge_commit_sha})",
                confidence_score=0.95,
            )
            while (
                f"ARCH-{ticket_id}-{next_idx}" in self.store.entries
                or f"ARCH-{ticket_id}-{next_idx}" in self.store.quarantined
            ):
                next_idx += 1
            new_id = f"ARCH-{ticket_id}-{next_idx}"
            next_idx += 1
            self.store.add_insight(
                new_id,
                insight,
                commit_sha=merge_commit_sha,
                git_blob_sha=blob_shas.get(rel_path),
                ast_symbol_hash=ast_hashes.get(rel_path),
            )
            promoted_insights.append(insight)
            actions.append(
                RetrospectiveAction(
                    action_type="CREATE",
                    entry_id=new_id,
                    reasoning=f"Indexed new module boundary {rel_path} from merged PR.",
                )
            )

        actions.extend(self.store.prune_expired_quarantine())
        if persist:
            self.store.save()

        return RetrospectiveReport(
            ticket_id=ticket_id,
            candidate_insights=promoted_insights,
            actions_taken=actions,
            summary=(
                f"Post-merge sync for {ticket_id}: {len(effective_changed)} changed, "
                f"{len(effective_deleted)} deleted, {len(actions)} lifecycle action(s)."
            ),
        )
