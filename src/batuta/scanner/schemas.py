from typing import Literal

from pydantic import BaseModel, Field

from batuta.gateway.model_registry import ModelBindingMetadata
from batuta.knowledge.schemas import CandidateInsight

FindingCategory = Literal["BUG", "SECURITY", "PERFORMANCE", "TECH_DEBT"]
FindingSeverity = Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"]


class CodeLocation(BaseModel):
    file_path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)


class RawStaticFinding(BaseModel):
    tool: Literal["ast", "ruff", "semgrep", "polyglot_static"]
    rule_id: str
    category: FindingCategory
    severity: FindingSeverity
    file_path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    message: str
    code_snippet: str = ""


class FindingReport(BaseModel):
    model_routing: ModelBindingMetadata
    finding_id: str
    category: FindingCategory
    severity: FindingSeverity
    confidence_score: float = Field(ge=0.0, le=1.0)
    title: str = Field(max_length=120)
    root_cause_analysis: str
    reproduction_hypothesis: str
    affected_locations: list[CodeLocation]
    suggested_fix_direction: str
    escalated_to_next_rank: bool = False
    discovered_insights: list[CandidateInsight] = Field(default_factory=list)
    invalidated_knowledge_ids: list[str] = Field(default_factory=list)


class ScanSummary(BaseModel):
    repo_path: str
    scanned_files_count: int
    raw_findings_count: int
    vetted_findings: list[FindingReport] = Field(default_factory=list)
