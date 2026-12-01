from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from batuta.graph.state import (
        BatutaWorkflowState,
        HitlStage,
        HumanApprovalDecision,
        InterruptReviewPayload,
        TaskInput,
    )
    from batuta.graph.workflow import (
        WorkflowDependencies,
        WorkflowOptions,
        apply_retry_transition,
        build_workflow_graph,
        create_checkpointer,
        route_after_deliberation,
        route_after_peer_review,
        route_after_verification,
    )

_STATE_EXPORTS = frozenset(
    {
        "BatutaWorkflowState",
        "HitlStage",
        "HumanApprovalDecision",
        "InterruptReviewPayload",
        "TaskInput",
    }
)
_WORKFLOW_EXPORTS = frozenset(
    {
        "WorkflowDependencies",
        "WorkflowOptions",
        "apply_retry_transition",
        "build_workflow_graph",
        "create_checkpointer",
        "route_after_deliberation",
        "route_after_peer_review",
        "route_after_verification",
    }
)


def __getattr__(name: str) -> Any:
    if name in _STATE_EXPORTS:
        from batuta.graph import state

        return getattr(state, name)
    if name in _WORKFLOW_EXPORTS:
        from batuta.graph import workflow

        return getattr(workflow, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "BatutaWorkflowState",
    "HitlStage",
    "HumanApprovalDecision",
    "InterruptReviewPayload",
    "TaskInput",
    "WorkflowDependencies",
    "WorkflowOptions",
    "apply_retry_transition",
    "build_workflow_graph",
    "create_checkpointer",
    "route_after_deliberation",
    "route_after_peer_review",
    "route_after_verification",
]
