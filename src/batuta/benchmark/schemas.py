from typing import Literal

from pydantic import BaseModel, Field


class BenchmarkCase(BaseModel):
    case_id: str
    title: str
    complexity: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
    min_capable_rank: int = Field(ge=1)
    simulated_tokens_per_attempt: int = 3500
    target_files: list[str]
    description: str = "Resolve benchmark issue and pass verification gates."
    repo_url: str = "."
    base_branch: str = "main"
    test_commands: list[str] = Field(default_factory=list)


class RoutingProfileConfig(BaseModel):
    profile_name: str
    initial_implementer_rank: int = Field(ge=1)
    step_up_on_first_failure: bool = False
    max_attempts: int = 3


class ProfileEvaluationResult(BaseModel):
    profile_name: str
    cases_total: int
    cases_resolved: int
    resolution_rate: float
    average_attempts: float
    step_up_escalations: int
    total_tokens: int
    total_estimated_cost_usd: float
    cost_per_resolved_case_usd: float


class RoutingOptimizationReport(BaseModel):
    evaluated_profiles: list[ProfileEvaluationResult]
    recommended_profile: str
    recommended_agent_overrides: dict[str, dict[str, int]]
    rationale: str
