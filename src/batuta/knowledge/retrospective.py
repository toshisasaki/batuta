from batuta.knowledge.schemas import CandidateInsight, RetrospectiveAction, RetrospectiveReport
from batuta.knowledge.store import KnowledgeStore


class RetrospectiveCurator:
    """Consolidates in-run session annotations and verification failures into .batuta/knowledge/."""

    def __init__(self, store: KnowledgeStore) -> None:
        self.store = store

    def run_retrospective(
        self,
        ticket_id: str,
        candidate_insights: list[CandidateInsight],
        invalidated_entry_ids: list[str],
        validated_entry_ids: list[str],
        commit_sha: str = "HEAD",
        persist: bool = False,
        session_annotations: list[dict] | None = None,
        current_blob_shas: dict[str, str] | None = None,
        current_ast_hashes: dict[str, str] | None = None,
    ) -> RetrospectiveReport:
        actions: list[RetrospectiveAction] = []

        next_idx = 1
        for insight in candidate_insights:
            while (
                f"LES-{ticket_id}-{next_idx}" in self.store.entries
                or f"LES-{ticket_id}-{next_idx}" in self.store.quarantined
            ):
                next_idx += 1
            new_id = f"LES-{ticket_id}-{next_idx}"
            next_idx += 1
            blob_sha = None
            ast_hash = None
            if len(insight.target_files) == 1:
                if current_blob_shas:
                    blob_sha = current_blob_shas.get(insight.target_files[0])
                if current_ast_hashes:
                    ast_hash = current_ast_hashes.get(insight.target_files[0])
            self.store.add_insight(
                new_id,
                insight,
                commit_sha=commit_sha,
                git_blob_sha=blob_sha,
                ast_symbol_hash=ast_hash,
            )
            actions.append(
                RetrospectiveAction(
                    action_type="CREATE",
                    entry_id=new_id,
                    reasoning=f"Promoted in-run discovery: {insight.summary}",
                )
            )

        for entry_id in validated_entry_ids:
            if entry_id in self.store.entries:
                actions.append(self.store.transition_entry(entry_id, validated=True))

        for entry_id in invalidated_entry_ids:
            if entry_id in self.store.entries:
                actions.append(self.store.transition_entry(entry_id, validated=False))

        actions.extend(self.store.prune_expired_quarantine())

        if persist:
            self.store.save()

        annotations_count = len(session_annotations or [])
        return RetrospectiveReport(
            ticket_id=ticket_id,
            candidate_insights=candidate_insights,
            actions_taken=actions,
            summary=(
                f"Processed {len(candidate_insights)} insights, "
                f"{len(actions)} lifecycle transitions, and {annotations_count} session annotations."
            ),
        )
