import logging
from collections import defaultdict
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from batuta.deliberation.repo_context import RepoContextExtractor
from batuta.gateway.model_registry import (
    ModelBindingMetadata,
    ModelRegistry,
    active_telemetry_context,
    get_active_telemetry_context,
)
from batuta.gateway.structured_json import invoke_structured_json
from batuta.governance.circuit_breaker import CircuitBreakerTrippedError
from batuta.knowledge.store import KnowledgeStore
from batuta.scanner.prompts import SCANNER_SYSTEM_PROMPT, build_scanner_slice_prompt
from batuta.scanner.schemas import CodeLocation, FindingReport, RawStaticFinding, ScanSummary
from batuta.scanner.static_collectors import StaticAnalysisCollector
from batuta.security import resolve_repo_path

logger = logging.getLogger(__name__)


class ScannerAnalyzerAgent:
    """Executes static scanning + Rank-1 LLM filtering with confidence < 0.75 vertical step-up."""

    agent_name: str = "scanner_analyzer"

    def __init__(
        self,
        model_registry: ModelRegistry,
        knowledge_store: KnowledgeStore | None = None,
        collector: StaticAnalysisCollector | None = None,
        confidence_threshold: float = 0.75,
        min_publish_confidence: float = 0.60,
        dry_run: bool = False,
    ) -> None:
        self.model_registry = model_registry
        self.knowledge_store = knowledge_store
        self.collector = collector or StaticAnalysisCollector()
        self.confidence_threshold = confidence_threshold
        self.min_publish_confidence = min_publish_confidence
        self.dry_run = dry_run

    @staticmethod
    def _numbered_slice(
        file_path: Path,
        start_line: int,
        end_line: int,
        padding: int = 25,
        full_file: bool = False,
        lines_cache: dict[Path, list[str]] | None = None,
    ) -> str:
        if lines_cache is not None and file_path in lines_cache:
            lines = lines_cache[file_path]
        else:
            if not file_path.is_file():
                return ""
            lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if lines_cache is not None:
                lines_cache[file_path] = lines
        if full_file:
            s, e = 1, len(lines)
        else:
            s = max(1, start_line - padding)
            e = min(len(lines), end_line + padding)
        return "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(s, e + 1))

    def _invoke_finding_at_rank(
        self,
        *,
        rank: int,
        escalated_from_rank: int | None,
        finding_id: str,
        raw: RawStaticFinding,
        numbered_slice: str,
        hydrated_context: dict[str, Any] | None,
        expanded_call_graph: str | None,
        workspace_path: str | Path | None = None,
    ) -> FindingReport:
        user_prompt = build_scanner_slice_prompt(
            file_path=raw.file_path,
            numbered_code_slice=numbered_slice,
            raw_finding=raw,
            hydrated_context=hydrated_context,
            expanded_call_graph=expanded_call_graph,
        )
        convo: list[dict[str, Any]] = [
            {"role": "system", "content": SCANNER_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]
        tel_ctx = (
            nullcontext()
            if get_active_telemetry_context() is not None
            else active_telemetry_context(
                ticket_id=finding_id,
                thread_id=f"scan-{finding_id}",
                phase="SCAN",
            )
        )
        with tel_ctx:
            return invoke_structured_json(
                self.model_registry,
                requested_rank=rank,
                agent_name=self.agent_name,
                escalated_from_rank=escalated_from_rank,
                messages=convo,
                schema_cls=FindingReport,
                default_fields={
                    "finding_id": finding_id,
                    "category": raw.category,
                    "severity": raw.severity,
                    "affected_locations": [
                        {
                            "file_path": raw.file_path,
                            "start_line": raw.start_line,
                            "end_line": raw.end_line,
                        }
                    ],
                },
                temperature=0.0,
                repair_hint="Schema error: {exc}. Return ONLY valid FindingReport JSON.",
                workspace_path=workspace_path,
            )

    def scan_repository(
        self,
        repo_path: str | Path,
        target_files: list[str] | None = None,
        *,
        since_ref: str | None = None,
        max_files: int = 200,
    ) -> ScanSummary:
        root = Path(repo_path)
        scanned_files, raw_findings = self.collector.collect_all(
            root, target_files=target_files, since_ref=since_ref, max_files=max_files
        )
        grouped: dict[str, list[RawStaticFinding]] = defaultdict(list)
        for rf in raw_findings:
            grouped[rf.file_path].append(rf)

        vetted: list[FindingReport] = []
        r1_ep = self.model_registry.get_candidates(1)[0]
        r1_routing = ModelBindingMetadata(
            requested_rank=1,
            resolved_rank=1,
            max_configured_rank=self.model_registry.max_rank,
            resolved_provider=r1_ep.provider,
            resolved_model=r1_ep.model,
            fallback_index=0,
        )

        finding_counter = 0
        extractor = RepoContextExtractor()
        lines_cache: dict[Path, list[str]] = {}

        for file_path, file_findings in grouped.items():
            hydrated_ctx: dict[str, Any] | None = None
            if self.knowledge_store is not None:
                hyd = self.knowledge_store.hydrate_for_files([file_path])
                hydrated_ctx = {
                    "active": [e.model_dump() for e in hyd["active"]],
                    "suspect": [e.model_dump() for e in hyd["suspect"]],
                }
            expanded_ctx_for_file: str | None = None

            for raw in file_findings:
                finding_counter += 1
                fid = f"FIND-{finding_counter:04d}"

                if self.dry_run:
                    title = f"[{raw.rule_id}] {raw.message}"[:120]
                    vetted.append(
                        FindingReport(
                            model_routing=r1_routing,
                            finding_id=fid,
                            category=raw.category,
                            severity=raw.severity,
                            confidence_score=0.90,
                            title=title,
                            root_cause_analysis=raw.message,
                            reproduction_hypothesis=(
                                f"Invoke code path at {raw.file_path}:{raw.start_line}."
                            ),
                            affected_locations=[
                                CodeLocation(
                                    file_path=raw.file_path,
                                    start_line=raw.start_line,
                                    end_line=raw.end_line,
                                )
                            ],
                            suggested_fix_direction=(
                                f"Remediate {raw.rule_id} in {raw.file_path} safely."
                            ),
                            escalated_to_next_rank=False,
                        )
                    )
                    continue

                try:
                    rank = 1
                    escalated_from: int | None = None
                    try:
                        safe_target = resolve_repo_path(root, file_path)
                    except ValueError:
                        continue
                    uses_agy_cli = self.model_registry.resolves_to_agy_cli(rank, self.agent_name)
                    code_slice = (
                        f"(Inspect `{raw.file_path}` lines {raw.start_line}-{raw.end_line} and "
                        "surrounding callers directly in the workspace using your built-in tools.)"
                        if uses_agy_cli
                        else self._numbered_slice(
                            safe_target,
                            raw.start_line,
                            raw.end_line,
                            lines_cache=lines_cache,
                        )
                    )
                    report = self._invoke_finding_at_rank(
                        rank=rank,
                        escalated_from_rank=escalated_from,
                        finding_id=fid,
                        raw=raw,
                        numbered_slice=code_slice,
                        hydrated_context=hydrated_ctx,
                        expanded_call_graph=None,
                        workspace_path=root,
                    )

                    # Only escalate uncertain findings or explicit step-up requests;
                    # clearly rejected false positives (< min_publish_confidence) stop at Rank 1.
                    while (
                        report.escalated_to_next_rank
                        or (
                            self.min_publish_confidence
                            <= report.confidence_score
                            < self.confidence_threshold
                        )
                    ) and rank < self.model_registry.max_rank:
                        escalated_from = rank
                        rank += 1
                        uses_agy_next = self.model_registry.resolves_to_agy_cli(
                            rank, self.agent_name
                        )
                        if uses_agy_next:
                            full_slice = (
                                f"(Inspect the full file `{raw.file_path}` and related modules "
                                "directly in the workspace using your built-in tools.)"
                            )
                            expanded_ctx_for_file = None
                        else:
                            full_slice = self._numbered_slice(
                                root / file_path,
                                raw.start_line,
                                raw.end_line,
                                full_file=True,
                                lines_cache=lines_cache,
                            )
                            if expanded_ctx_for_file is None:
                                expanded_ctx_for_file = extractor.build_deliberation_context(
                                    repo_path=root,
                                    target_files=[file_path],
                                    hydrated_context=hydrated_ctx,
                                )
                        report = self._invoke_finding_at_rank(
                            rank=rank,
                            escalated_from_rank=escalated_from,
                            finding_id=fid,
                            raw=raw,
                            numbered_slice=full_slice,
                            hydrated_context=hydrated_ctx,
                            expanded_call_graph=expanded_ctx_for_file,
                            workspace_path=root,
                        )

                    if report.confidence_score >= self.min_publish_confidence:
                        vetted.append(report)
                except CircuitBreakerTrippedError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "Skipping scanner finding %s (%s:%d) after analysis error: %s",
                        fid,
                        raw.file_path,
                        raw.start_line,
                        exc,
                    )

        return ScanSummary(
            repo_path=str(root),
            scanned_files_count=len(scanned_files),
            raw_findings_count=len(raw_findings),
            vetted_findings=vetted,
        )
