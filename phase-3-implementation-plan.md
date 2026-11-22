# Batuta — Phase 3 Detailed Implementation Plan

> **Target Audience:** Autonomous Coding Agents / Lower-Tier Implementation Models  
> **Scope:** Phase 3 — Autonomous Repository Scanner & Analyzer Agent, Embedding-Based Backlog Deduplication & Triage Router, Persistent Dual-Track Backlog (`TRACK_A_FEATURE` vs. `TRACK_B_BUG`) with GitHub Issues Webhook/CLI Sync, Lossless LangGraph Priority Preemption, AST Symbol Hashing, and Post-Run / Post-Merge Retrospective & Knowledge Curator Agent.  
> **Reference Documents:** `docs/01` through `docs/05` and `docs/System Prompts & Agent Blueprints.md` (Sections 1, 2, 3).

---

## 0. Strict Implementation Rules & Phase 2 Baseline

Before writing any code, read and enforce every rule below. **Violating any rule is a blocking failure.**

### 0.1 Non-Negotiable Invariants
1. **100% Backward Compatibility with All Phase 1 & Phase 2 Tests:**
   - All 9 existing test files (`tests/test_phase1_pipeline.py`, `tests/test_gateway_and_proxy.py`, `tests/test_knowledge_lifecycle.py`, `tests/test_workflow_checkpoint.py`, `tests/test_docker_integration.py`, `tests/test_deliberation_group_chat.py`, `tests/test_diff_and_sast_gates.py`, `tests/test_peer_review_gate.py`, and `tests/test_phase2_workflow_e2e.py`) MUST pass without deleting or weakening any assertion.
   - Keep `build_phase1_graph(...)` and `build_phase2_graph(...)` in `src/batuta/graph/workflow.py` intact. Implement the Phase 3 pipeline as `build_phase3_graph(...)`.
   - Do NOT alter existing `agent_overrides` (`security_auditor`, `implementer_coder`, `lead_architect`, `qa_strategist`) in `config/models.yaml`.
2. **Code Style & Strict Typing:**
   - Use Python 3.11+ native annotations (`list[str]`, `dict[str, Any]`, `str | None`, `collections.abc.Callable`, `datetime.UTC`).
   - Every new and modified file MUST pass `.venv/bin/ruff check src/ tests/` and `.venv/bin/mypy src/batuta/` with zero errors.
3. **Provider-Agnostic N-Tier Model Routing Only:**
   - Never import or invoke vendor SDKs directly. All LLM calls in `ScannerAnalyzerAgent`, `TriageRouterAgent`, and `RetrospectiveCuratorAgent` MUST route through `ModelRegistry` (`src/batuta/gateway/model_registry.py`) using relative integer ranks (`1..N`).
4. **Offline-Safe Semantic Embeddings (Zero Heavyweight ML Downloads):**
   - Do NOT add `torch` or `sentence-transformers` to `pyproject.toml`. Provide a fast, deterministic local token/identifier/path n-gram cosine embedder (`DeterministicHashEmbedder`) as the default offline embedder alongside an optional `LiteLLMEmbedder` adapter so deduplication works deterministically in offline environments and CI.
5. **Dual-Track Separation & Lossless Priority Preemption:**
   - `TRACK_A_FEATURE` (human-submitted features / `type:feature`) MUST always receive `priority_score` in `[80, 100]` with `preempt_active_track_b = True`.
   - `TRACK_B_BUG` (autonomous scanner findings / `type:bug`, `agent:queued`) MUST receive `priority_score` in `[1, 79]` ordered strictly by severity (`CRITICAL` Security `70..79` > Runtime Bug / `HIGH` `50..69` > Performance / `MEDIUM` `30..49` > Tech Debt / `LOW` `10..29`).
   - When a `TRACK_A_FEATURE` enters the queue while a `TRACK_B_BUG` workflow is executing, the `TRACK_B_BUG` run MUST pause cleanly at the next node boundary via LangGraph `interrupt()`, destroy any active ephemeral container without losing its checkpointed deliberation/context state, mark the ticket `PAUSED_PREEMPTED`, let Track A execute first, and later resume from the exact paused node!
6. **Phased Knowledge Lifecycle & Post-Merge Synchronization:**
   - Never delete `ACTIVE` knowledge entries directly. Enforce `ACTIVE -> SUSPECT -> QUARANTINED -> PRUNED` across both post-run retrospectives and post-merge diff synchronization.

---

## 1. Target Repository Layout (Phase 3 Additions & Updates)

```text
batuta/
├── .batuta/
│   └── knowledge/
│       ├── architecture_map.json
│       ├── quirks_and_gotchas.md
│       ├── failure_lessons.json
│       └── quarantine.json
├── config/
│   ├── models.yaml                       # UPDATED: Add scanner_analyzer, triage_router, knowledge_curator
│   └── sandbox.yaml
├── docker/
│   ├── Dockerfile.sandbox
│   ├── entrypoint.sh
│   └── semgrep-rules.yaml
├── src/batuta/
│   ├── __init__.py                       # UPDATED: Bump __version__ = "0.4.0"
│   ├── cli.py                            # UPDATED: Add scan, inject-feature, worker-once, post-merge & --phase 3
│   ├── scanner/                          # NEW PACKAGE: Autonomous Repository Scanner & Analyzer (Agent 2)
│   │   ├── __init__.py                   # NEW: Public exports
│   │   ├── schemas.py                    # NEW: CodeLocation, FindingReport, RawStaticFinding, ScanSummary
│   │   ├── prompts.py                    # NEW: SCANNER_SYSTEM_PROMPT & slice analysis prompt builders
│   │   ├── static_collectors.py          # NEW: AST defect detector + ruff/semgrep static output collector
│   │   └── analyzer.py                   # NEW: ScannerAnalyzerAgent with confidence < 0.75 rank step-up
│   ├── triage/                           # NEW PACKAGE: Orchestrator / Triage Router & Deduplicator (Agent 1)
│   │   ├── __init__.py                   # NEW: Public exports
│   │   ├── schemas.py                    # NEW: TriageDecision, IncomingWorkItem
│   │   ├── prompts.py                    # NEW: TRIAGE_ROUTER_SYSTEM_PROMPT & ambiguous-dup prompt builder
│   │   ├── deduplicator.py               # NEW: Fingerprint + embedding similarity + 0.72..0.88 step-up
│   │   └── router.py                     # NEW: TriageRouterAgent (track, priority, rank & HITL governance)
│   ├── backlog/                          # NEW PACKAGE: Persistent Dual-Track Queue, Preemption & GitHub Sync
│   │   ├── __init__.py                   # NEW: Public exports
│   │   ├── embeddings.py                 # NEW: DeterministicHashEmbedder + LiteLLMEmbedder + cosine_similarity
│   │   ├── store.py                      # NEW: Durable SQLite Dual-Track BacklogStore (Track A vs Track B)
│   │   ├── github_sync.py                # NEW: GitHub Issues webhook parser (HMAC-SHA256) & issue publisher
│   │   └── scheduler.py                  # NEW: PreemptionCoordinator & DualTrackScheduler worker loop
│   ├── deliberation/                     # EXISTING (Phase 2)
│   ├── gateway/                          # EXISTING (Phase 1)
│   ├── knowledge/
│   │   ├── __init__.py                   # UPDATED: Export RetrospectiveCuratorAgent
│   │   ├── schemas.py                    # UPDATED: Add ast_symbol_hash & SCAN/TRIAGE/POST_MERGE phases
│   │   ├── store.py                      # UPDATED: Add compute_ast_symbol_hashes & AST-aware hydration
│   │   ├── retrospective.py              # EXISTING (kept compatible)
│   │   └── curator_agent.py              # NEW: LLM + deterministic Retrospective & Post-Merge Curator Agent
│   ├── sandbox/                          # EXISTING (Phase 1)
│   ├── workers/                          # EXISTING (Phase 1/2)
│   ├── verification/                     # EXISTING (Phase 1/2)
│   ├── graph/
│   │   ├── __init__.py
│   │   ├── state.py                      # UPDATED: Add PAUSED_PREEMPTED status, track & governance fields
│   │   └── workflow.py                   # UPDATED: Keep phase 1 & 2 graphs + add build_phase3_graph
│   └── vcs/                              # EXISTING (Phase 1/2)
├── tests/
│   ├── test_phase1_pipeline.py           # EXISTING (must stay green)
│   ├── test_gateway_and_proxy.py         # EXISTING (must stay green)
│   ├── test_knowledge_lifecycle.py       # EXISTING (must stay green)
│   ├── test_workflow_checkpoint.py       # EXISTING (must stay green)
│   ├── test_docker_integration.py        # EXISTING (must stay green)
│   ├── test_deliberation_group_chat.py   # EXISTING (must stay green)
│   ├── test_diff_and_sast_gates.py       # EXISTING (must stay green)
│   ├── test_peer_review_gate.py          # EXISTING (must stay green)
│   ├── test_phase2_workflow_e2e.py       # EXISTING (must stay green)
│   ├── test_scanner_and_analyzer.py      # NEW: Static AST collector, false-positive filtering & rank step-up
│   ├── test_triage_and_deduplication.py  # NEW: Exact/semantic dedup, 0.72..0.88 step-up & priority rules
│   ├── test_dual_track_and_github.py     # NEW: Track A/B queue ordering, GitHub webhooks & HMAC checks
│   ├── test_preemption_and_phase3_e2e.py # NEW: Lossless LangGraph Track-B pause/resume on Track-A arrival
│   └── test_post_merge_curator.py        # NEW: Post-merge architecture_map sync, AST hash & deprecation tests
└── pyproject.toml                        # UPDATED: Bump version 0.4.0
```

---

## 2. Step-by-Step Implementation Specification

Implement **Steps 1 through 9** in exact sequential order, running `.venv/bin/pytest -q` after each step.

---

### Step 1: Configuration & Packaging Updates

1. **`pyproject.toml` & `src/batuta/__init__.py`**:
   - Bump version from `"0.3.0"` to `"0.4.0"` in both files.
   - Add `".batuta/backlog.db*"` to `.gitignore` so runtime SQLite queue files are never accidentally committed.
2. **`config/models.yaml`**:
   - Keep all 4 existing `agent_overrides` untouched, and append baseline Rank 1 overrides (allowing vertical escalation up to Rank 4) for the Phase 3 agents:
     ```yaml
     agent_overrides:
       security_auditor:
         min_rank: 3
         max_rank: 4
       implementer_coder:
         min_rank: 2
         max_rank: 4
       lead_architect:
         min_rank: 3
         max_rank: 4
       qa_strategist:
         min_rank: 3
         max_rank: 4
       triage_router:
         min_rank: 1
         max_rank: 4
       scanner_analyzer:
         min_rank: 1
         max_rank: 4
       knowledge_curator:
         min_rank: 1
         max_rank: 4
     ```

---

### Step 2: AST Symbol Hashing & Retrospective Curator Agent (`src/batuta/knowledge/`)

#### 2.1 Upgrade `src/batuta/knowledge/schemas.py`
1. Expand `AnnotationPhase`:
   ```python
   AnnotationPhase = Literal[
       "SCAN", "TRIAGE", "HYDRATE", "DEBATE", "IMPLEMENT", "VERIFY", "CODE_REVIEW", "POST_MERGE", "HITL"
   ]
   ```
2. Add optional `ast_symbol_hash: str | None = None` to `KnowledgeEntry` (default `None` so all existing JSON fixtures load identically).

#### 2.2 Upgrade `src/batuta/knowledge/store.py`
1. **Canonical AST Symbol Digest (`compute_ast_symbol_hashes(repo_path: str | Path, target_files: list[str]) -> dict[str, str]`)**:
   - For each existing `.py` file in `target_files`:
     - Parse with `ast.parse(source)` (skip gracefully on `SyntaxError` or non-Python files).
     - Extract a sorted canonical signature list ignoring comments, docstrings, whitespace, and line numbers:
       - Top-level `FunctionDef` / `AsyncFunctionDef`: `f"func:{node.name}({','.join(a.arg for a in node.args.args)})"`
       - Top-level `ClassDef`: bases + sorted method signatures `f"class:{node.name}[{bases}]:{methods}"`
     - Compute `hashlib.sha256("\n".join(signatures).encode("utf-8")).hexdigest()[:16]`.
2. **AST-Aware Staleness Check in `hydrate_for_files`**:
   - Update signature (keeping default `None` backward-compatible):
     ```python
     def hydrate_for_files(
         self,
         target_files: list[str],
         current_blob_shas: dict[str, str] | None = None,
         current_ast_hashes: dict[str, str] | None = None,
     ) -> dict[str, list[KnowledgeEntry]]:
     ```
   - When `current_blob_shas` shows a `git_blob_sha` change on `tf`:
     - If `current_ast_hashes` is provided AND `entry.ast_symbol_hash` is set AND `current_ast_hashes.get(tf) == entry.ast_symbol_hash` (meaning only comments/formatting changed while structural symbols remained identical), keep `entry.state == "ACTIVE"` and refresh `entry.git_blob_sha = current_blob_shas[tf]`.
     - Otherwise, transition `entry.state = "SUSPECT"` exactly as before.
3. Update `add_insight(...)` to accept optional `ast_symbol_hash: str | None = None`.

#### 2.3 Create `src/batuta/knowledge/curator_agent.py` (`RetrospectiveCuratorAgent`)
Per `docs/02` Phase 3 (*"Implement the post-run and post-merge `Retrospective & Knowledge Curator Agent` node to automatically update `architecture_map.json` upon PR merge, distill failed attempt root causes into `failure_lessons.json`, and enforce the 4-state phased deprecation lifecycle"*):

```python
class RetrospectiveCuratorAgent:
    """Post-run and post-merge Knowledge Curator backed by Rank 1 ModelRegistry + deterministic rules."""

    agent_name: str = "knowledge_curator"

    def __init__(
        self,
        store: KnowledgeStore,
        model_registry: ModelRegistry | None = None,
        dry_run: bool = False,
    ) -> None: ...
```
Implement two core methods:
1. **`curate_post_run(...) -> RetrospectiveReport`**:
   - Accepts `ticket_id`, `repo_path`, `target_files`, `candidate_insights`, `invalidated_entry_ids`, `validated_entry_ids`, `failure_diagnostics`, `session_annotations`, `persist: bool = True`.
   - If `failure_diagnostics` is non-empty and `candidate_insights` has no `FAILURE_LESSON`:
     - When `self.model_registry` is provided and `not self.dry_run`, attempts a Rank 1 call (`agent_name="knowledge_curator"`) to distill raw failure diagnostics into a concise, reusable `CandidateInsight(category="FAILURE_LESSON", ...)`; falls back deterministically to summarizing `failure_diagnostics` if offline/unreachable.
   - Computes both `current_blob_shas` and `current_ast_hashes` for `target_files` (attaching both to single-file insights!) and delegates lifecycle updates + 30-day quarantine pruning + `save()` to `RetrospectiveCurator`.
2. **`sync_merged_pr(ticket_id: str, repo_path: str | Path, merge_commit_sha: str = "HEAD", changed_files: list[str] | None = None, deleted_files: list[str] | None = None, persist: bool = True) -> RetrospectiveReport`**:
   - If `changed_files` / `deleted_files` are `None` and `(Path(repo_path) / ".git").exists()`, inspects `git -C <repo_path> diff-tree --no-commit-id --name-status -r <merge_commit_sha>` to detect added (`A`), modified (`M`), and deleted (`D`) files!
   - Recomputes `blob_shas` and `ast_hashes` on `repo_path` for `changed_files`:
     - For existing `ACTIVE` / `SUSPECT` entries matching `changed_files`:
       - If `ast_symbol_hash` matches, validates the entry (`transition_entry(eid, validated=True)`) and updates `git_blob_sha` and `last_validated_commit = merge_commit_sha`.
       - If `ast_symbol_hash` changed on a merged PR without re-validation, marks the entry `SUSPECT` (`transition_entry(eid, mark_suspect=True)`) so the next run re-verifies it!
     - For entries whose `target_files` were **all deleted** in `deleted_files`:
       - Transitions `ACTIVE -> SUSPECT` (or `SUSPECT -> QUARANTINED` if already `SUSPECT` via `validated=False`), never skipping the phased deprecation lifecycle!
     - For newly added `.py` modules (`A` status under `src/`):
       - Generates a `COMPONENT_BOUNDARY` `KnowledgeEntry` summarizing the module's public classes/functions (using AST summary or Rank 1 curator) anchored to its `git_blob_sha` and `ast_symbol_hash`!
   - Calls `self.store.prune_expired_quarantine()` and `if persist: self.store.save()`.

---

### Step 3: Autonomous Repository Scanner & Analyzer Agent (`src/batuta/scanner/`)

Create package `src/batuta/scanner/` implementing **Agent 2: Scanner & Analyzer** (`docs/System Prompts & Agent Blueprints.md` Section 3).

#### 3.1 Create `src/batuta/scanner/schemas.py`
```python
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
    tool: Literal["ast", "ruff", "semgrep"]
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
```

#### 3.2 Create `src/batuta/scanner/prompts.py`
Define `SCANNER_SYSTEM_PROMPT` matching `docs/System Prompts & Agent Blueprints.md` Section 3 verbatim in operational rules:
- Evidence-based false-positive filtering (never invent line numbers, function names, or external dependencies).
- Exact `CodeLocation` pinpointing and concrete `reproduction_hypothesis`.
- Reliance on pre-hydrated `.batuta/knowledge/` slices (`[ACTIVE]` and `[SUSPECT]`) and emission of `discovered_insights` / `invalidated_knowledge_ids`.
- Token & Rank Discipline: if concurrency, taint flow, or cross-module invariant analysis drops `confidence_score < 0.75`, set `escalated_to_next_rank = True` so `current_rank + 1` inspects the expanded call graph.
- Provide `build_scanner_slice_prompt(...)` formatting the file slice (with 1-based line numbers!), raw static findings, and hydrated knowledge entries.

#### 3.3 Create `src/batuta/scanner/static_collectors.py` (`StaticAnalysisCollector`)
Implement deterministic static & AST scanning that works offline even on minimal hosts:
1. **File Discovery (`discover_source_files(repo_path: str | Path, max_files: int = 200) -> list[str]`)**:
   - Walks `repo_path`, skipping `.git`, `.venv`, `venv`, `__pycache__`, `node_modules`, `.mypy_cache`, `.pytest_cache`, `.ruff_cache`, `dist`, `build`, and `tests/`.
   - Collects `.py` source files (sorted deterministically).
2. **Built-In Python AST Defect & Security Detector (`scan_python_ast(repo_path: str | Path, rel_paths: list[str]) -> list[RawStaticFinding]`)**:
   - Inspects each Python file's AST for high-signal actionable defects:
     - `AST-SEC-EVAL` (`SECURITY` / `CRITICAL`): `eval(...)` or `exec(...)` calls.
     - `AST-SEC-SHELL-TRUE` (`SECURITY` / `HIGH`): `subprocess.*(..., shell=True)`.
     - `AST-SEC-UNSAFE-YAML` (`SECURITY` / `HIGH`): `yaml.load(...)` without `Loader=SafeLoader`.
     - `AST-BUG-MUTABLE-DEFAULT` (`BUG` / `MEDIUM`): mutable default argument (`list`, `dict`, `set` literal in `def` defaults).
     - `AST-BUG-SILENT-EXCEPT` (`BUG` / `MEDIUM`): bare `except:` or `except Exception:` whose body is solely `pass` (without `# noqa`).
     - `AST-PERF-NO-TIMEOUT` (`PERFORMANCE` / `MEDIUM`): `requests.get/post/put/delete(...)` missing a `timeout=` keyword argument.
     - `AST-DEBT-GOD-FUNCTION` (`TECH_DEBT` / `LOW`): function spanning `> 100` lines.
3. **Optional External Tool Collectors (`run_ruff_json`, `run_semgrep_json`)**:
   - If `enable_cli_scanners=True`, runs `ruff check --output-format json` and `semgrep scan --config docker/semgrep-rules.yaml --json` using `SandboxManager.sanitize_env()` (or via `SandboxManager` `arapuca_process` driver when configured and `shutil.which("arapuca")` is present) with a 30s timeout, normalizing findings into `RawStaticFinding`.

#### 3.4 Create `src/batuta/scanner/analyzer.py` (`ScannerAnalyzerAgent`)
```python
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
    ) -> None: ...
```
- **`scan_repository(repo_path: str | Path, target_files: list[str] | None = None) -> ScanSummary`**:
  1. Discovers source files (or uses explicit `target_files`) and collects `RawStaticFinding` items grouped by `file_path`.
  2. For each file with raw findings:
     - Hydrates `.batuta/knowledge/` entries for `[file_path]`.
     - **Dry-Run Mode (`self.dry_run is True`):** Deterministically converts each `RawStaticFinding` into a validated `FindingReport` (`confidence_score=0.90`, `model_routing` set to Rank 1 primary metadata) without network LLM calls.
     - **Live Mode:**
       - Starts at `rank = 1`.
       - Invokes `_invoke_structured(..., schema_cls=FindingReport)` on the numbered code slice (`+- 25 lines` around the finding).
       - **Vertical Step-Up Loop:** While `(report.confidence_score < self.confidence_threshold or report.escalated_to_next_rank)` and `rank < self.model_registry.max_rank`:
         - Steps up `rank += 1`, expands context to the full file + AST summaries of imported local modules, and re-evaluates with `escalated_from_rank = rank - 1` recorded in `ModelBindingMetadata`!
       - Filters out false positives / low-confidence noise (`report.confidence_score >= self.min_publish_confidence`).
  3. Returns `ScanSummary(...)`.

---

### Step 4: Embeddings, Deduplication & Triage Router (`src/batuta/backlog/embeddings.py` & `src/batuta/triage/`)

#### 4.1 Create `src/batuta/backlog/embeddings.py`
1. **`cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float`**:
   - Computes exact normalized dot product clamped to `[0.0, 1.0]`.
2. **`DeterministicHashEmbedder`**:
   - `dimensions: int = 256`
   - Tokenizes input text (`title`, `description`, `target_files` basenames/stems, camelCase & snake_case sub-tokens, plus word bigrams, stripping English stopwords like `"the"`, `"and"`, `"fix"`, `"in"`, `"to"`).
   - Hashes each feature token via `hashlib.blake2b(token.encode(), digest_size=4)` to `(bucket_idx, sign)` with higher weight (`2.0x`) on file paths and symbol identifiers, then L2-normalizes the 256-float vector!
   - Zero network calls, deterministic across platforms, `< 0.2ms` per ticket.
3. **`LiteLLMEmbedder`**:
   - Optional wrapper around `litellm.embedding(model=..., input=[text])` with automatic fallback to `DeterministicHashEmbedder` when offline or unconfigured.

#### 4.2 Create `src/batuta/triage/schemas.py` & `prompts.py`
Define **Agent 1: Orchestrator / Triage Router** schemas (`docs/System Prompts & Agent Blueprints.md` Section 2):

```python
class IncomingWorkItem(BaseModel):
    ticket_id: str
    source: Literal["HUMAN_CLI", "GITHUB_ISSUE", "AUTONOMOUS_SCANNER"]
    title: str
    description: str
    repo_url: str = "."
    base_branch: str = "main"
    target_files: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    finding_category: Literal["BUG", "SECURITY", "PERFORMANCE", "TECH_DEBT"] | None = None
    finding_severity: Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"] | None = None
    github_issue_number: int | None = None


class TriageDecision(BaseModel):
    model_routing: ModelBindingMetadata
    ticket_id: str
    track: Literal["TRACK_A_FEATURE", "TRACK_B_BUG"]
    priority_score: int = Field(ge=1, le=100, description="100 = highest urgency")
    preempt_active_track_b: bool
    is_duplicate: bool
    duplicate_of_id: str | None = None
    assigned_rank: int = Field(ge=1, description="Assigned capability rank from 1..N")
    requires_hitl_gate: bool
    routing_rationale: str = Field(max_length=300)
    target_modules: list[str]
    discovered_insights: list[CandidateInsight] = Field(default_factory=list)
    invalidated_knowledge_ids: list[str] = Field(default_factory=list)
```
In `prompts.py`, define `TRIAGE_ROUTER_SYSTEM_PROMPT` verbatim-aligned with `docs/System Prompts & Agent Blueprints.md` Section 2 plus `build_triage_prompt(...)`.

#### 4.3 Create `src/batuta/triage/deduplicator.py` (`BacklogDeduplicator`)
```python
@dataclass
class DeduplicationMatch:
    is_duplicate: bool
    duplicate_of_id: str | None
    similarity_score: float
    ambiguous_band: bool  # True when 0.72 <= similarity_score < 0.88
```
- Threshold constants (exact values from `docs/System Prompts & Agent Blueprints.md` Section 2):
  - `AMBIGUOUS_LOW = 0.72`
  - `DUPLICATE_HIGH = 0.88`
- Method `check_candidate(item: IncomingWorkItem, existing_tickets: list[BacklogTicket]) -> tuple[list[float], DeduplicationMatch]`:
  1. Computes normalized embedding vector for `f"{item.title}\n{item.description}\n{' '.join(item.target_files)}"`.
  2. Checks exact normalized title + `set(item.target_files)` match against active/open tickets (`status not in ("MERGED", "DUPLICATE", "FAILED")`) -> immediate `DeduplicationMatch(True, match.ticket_id, 1.0, False)`.
  3. Computes max `cosine_similarity` across existing active tickets:
     - `>= 0.88`: `DeduplicationMatch(True, best_id, max_sim, False)`
     - `0.72 <= max_sim < 0.88`: `DeduplicationMatch(False, best_id, max_sim, ambiguous_band=True)`
     - `< 0.72`: `DeduplicationMatch(False, None, max_sim, False)`

#### 4.4 Create `src/batuta/triage/router.py` (`TriageRouterAgent`)
Implement deterministic guardrails + LLM routing (`agent_name = "triage_router"`):
1. **Sensitive Module Governance Detector (`is_sensitive_governance_target(paths: list[str]) -> bool`)**:
   - Returns `True` if any path (lowercased) matches `"migration"`, `"schema"`, `"auth"`, `"crypto"`, `"security"`, `"billing"`, `".github/workflows"`, `"dockerfile"`, or `"docker-compose"`.
2. **Deterministic Track & Priority Floor/Ceiling Enforcement**:
   - Human features (`item.source == "HUMAN_CLI"` or `"type:feature"` in `item.labels`):
     - `track = "TRACK_A_FEATURE"`
     - `priority_score` clamped to `[80, 100]` (default `90`).
     - `preempt_active_track_b = True` (ALWAYS enforced).
   - Scanner / Bug items (`item.source == "AUTONOMOUS_SCANNER"` or `"type:bug"` / `"agent:queued"` in `item.labels`):
     - `track = "TRACK_B_BUG"`
     - `preempt_active_track_b = False`
     - `priority_score` clamped strictly to `[1, 79]` by severity/category:
       - `SECURITY` + `CRITICAL` (or `CRITICAL` severity): `70..79` (default `75`)
       - `BUG` / `HIGH`: `50..69` (default `60`)
       - `PERFORMANCE` / `MEDIUM`: `30..49` (default `40`)
       - `TECH_DEBT` / `LOW`: `10..29` (default `20`)
3. **Ambiguous Deduplication Step-Up (`dedup_match.ambiguous_band is True`)**:
   - Default Triage rank is `1`.
   - When `dedup_match.ambiguous_band` is `True` (`0.72 <= sim < 0.88`) or `len(item.target_files) > 3` (cross-cutting scope), `TriageRouterAgent` steps up to `requested_rank = min(2, registry.max_rank)` (with `escalated_from_rank = 1`) in live mode to adjudicate `is_duplicate` and `assigned_rank`!
   - Supports `dry_run=True` mode returning a deterministic, schema-valid `TriageDecision` with zero network calls.

---

### Step 5: Persistent Dual-Track Backlog Store & GitHub Sync (`src/batuta/backlog/`)

#### 5.1 Create `src/batuta/backlog/store.py` (`BacklogStore` & `BacklogTicket`)
Implement a durable SQLite-backed priority queue supporting Track A vs. Track B isolation and lossless preemption state transitions:

```python
TicketQueueStatus = Literal[
    "QUEUED",
    "IN_PROGRESS",
    "PAUSED_PREEMPTED",
    "PR_READY",
    "MERGED",
    "DUPLICATE",
    "ESCALATED_HITL",
    "FAILED",
]


class BacklogTicket(BaseModel):
    ticket_id: str
    track: Literal["TRACK_A_FEATURE", "TRACK_B_BUG"]
    priority_score: int = Field(ge=1, le=100)
    status: TicketQueueStatus = "QUEUED"
    title: str
    description: str
    repo_url: str = "."
    base_branch: str = "main"
    target_files: list[str] = Field(default_factory=list)
    assigned_rank: int = 1
    requires_hitl_gate: bool = False
    duplicate_of_id: str | None = None
    github_issue_number: int | None = None
    thread_id: str
    pr_url: str | None = None
    preempted_count: int = 0
    embedding: list[float] = Field(default_factory=list)
    created_at: str
    updated_at: str
```

`BacklogStore(db_path: str | Path = ".batuta/backlog.db")` methods:
1. `_init_db()`: Creates `backlog_tickets` table (with indices on `(status, track, priority_score)` and `github_issue_number`) using `sqlite3` with `PRAGMA journal_mode=WAL`.
2. `enqueue(item: IncomingWorkItem, decision: TriageDecision, embedding: list[float]) -> BacklogTicket`:
   - If `decision.is_duplicate` is `True`: inserts with `status = "DUPLICATE"` and `duplicate_of_id = decision.duplicate_of_id` so full audit history is preserved without scheduling execution!
   - Otherwise inserts with `status = "QUEUED"`, `thread_id = f"batuta-{item.ticket_id}"`.
3. `has_queued_track_a() -> bool`:
   - Fast `SELECT 1 FROM backlog_tickets WHERE track = 'TRACK_A_FEATURE' AND status = 'QUEUED' LIMIT 1`.
4. `peek_next_runnable() -> BacklogTicket | None` & `claim_next_runnable() -> BacklogTicket | None`:
   - Exact priority SQL query:
     ```sql
     SELECT * FROM backlog_tickets
     WHERE status IN ('QUEUED', 'PAUSED_PREEMPTED')
     ORDER BY
       CASE WHEN track = 'TRACK_A_FEATURE' THEN 0 ELSE 1 END ASC,
       priority_score DESC,
       created_at ASC
     LIMIT 1
     ```
   - `claim_next_runnable()` atomically transitions the selected ticket's `status` to `"IN_PROGRESS"` within a `BEGIN IMMEDIATE` transaction and returns it (along with a boolean or prior status indicating whether it is a fresh `"QUEUED"` run or a `"PAUSED_PREEMPTED"` resume!).
5. `mark_preempted(ticket_id: str) -> None`:
   - Sets `status = "PAUSED_PREEMPTED"` and increments `preempted_count = preempted_count + 1`.
6. `update_status(ticket_id: str, status: TicketQueueStatus, pr_url: str | None = None) -> None`
7. `list_active_for_dedup() -> list[BacklogTicket]`:
   - Returns all tickets where `status NOT IN ('MERGED', 'DUPLICATE', 'FAILED')`.
8. `get_ticket(ticket_id: str) -> BacklogTicket | None`

#### 5.2 Create `src/batuta/backlog/github_sync.py` (`GitHubIssueSync`)
Per `docs/04` Phase 3 (*"Dual-track queue manager with GitHub API webhooks: Track A: Human Features (`type:feature`), Track B: Autonomous Bugs (`type:bug`, `agent:queued`)"*):

1. **Webhook HMAC Signature Verifier (`verify_github_signature(raw_body: bytes, signature_header: str | None, webhook_secret: str) -> bool`)**:
   - Computes `expected = "sha256=" + hmac.new(webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()`.
   - Uses constant-time `hmac.compare_digest(expected, signature_header or "")`.
2. **Webhook Event Dispatcher (`handle_webhook_event(event_type: str, payload: dict[str, Any]) -> dict[str, Any]`)**:
   - **`event_type == "issues"`** (`action in ("opened", "labeled", "reopened")`):
     - Extracts `issue["number"]`, `issue["title"]`, `issue["body"]`, and label names `[lbl["name"] for lbl in issue.get("labels", [])]`.
     - Parses optional `target_files` block from issue markdown body (e.g., lines matching `` - `src/...` `` or `Target files: ...`).
     - If `"type:feature"` in labels: constructs `IncomingWorkItem(source="GITHUB_ISSUE", labels=labels, ...)` -> triages into `TRACK_A_FEATURE` -> enqueues into `BacklogStore` -> signals `PreemptionCoordinator.trigger_track_a_preemption(ticket_id)`!
     - If `"type:bug"` in labels and `"agent:queued"` in labels: triages into `TRACK_B_BUG` -> enqueues into `BacklogStore`.
   - **`event_type == "pull_request"`** (`action == "closed"` and `payload["pull_request"]["merged"] is True`):
     - Extracts `[TICKET-ID]` from PR title or `batuta/<ticket_id>` head branch name, updates `BacklogStore.update_status(ticket_id, "MERGED")`, and invokes `RetrospectiveCuratorAgent.sync_merged_pr(...)`!
3. **Autonomous Bug Issue Publisher (`publish_finding_issue(finding: FindingReport, repo_slug: str | None = None, dry_run: bool = False) -> int | None`)**:
   - Formats structured GitHub Issue body (root cause, reproduction hypothesis, affected `CodeLocation` ranges, suggested fix direction) with labels `["type:bug", "agent:queued"]`.
   - In `dry_run=True`, returns deterministic mock issue number without network calls; in live mode, executes `gh issue create --label type:bug --label agent:queued ...` and parses the issue number.

---

### Step 6: Lossless Priority Preemption & Phase 3 LangGraph Workflow

#### 6.1 Upgrade `src/batuta/graph/state.py`
1. Expand `HitlStage` and `BatutaPhase1State["status"]` (keeping all Phase 1 & Phase 2 values untouched):
   - Add `"TRIAGE_GOVERNANCE"` and `"PREEMPTED"` to `HitlStage`.
   - Add `"PAUSED_PREEMPTED"` to `BatutaPhase1State["status"]`.
2. Add `NotRequired` Phase 3 state fields on `BatutaPhase1State`:
   ```python
   track: NotRequired[Literal["TRACK_A_FEATURE", "TRACK_B_BUG"]]
   priority_score: NotRequired[int]
   requires_triage_hitl: NotRequired[bool]
   triage_approved: NotRequired[bool]
   preempted_at_node: NotRequired[str | None]
   ```

#### 6.2 Create `src/batuta/backlog/scheduler.py` (`PreemptionCoordinator` & `DualTrackScheduler`)
1. **`PreemptionCoordinator`**:
   - Thread/async-safe coordinator bound to optional `BacklogStore`:
     ```python
     class PreemptionCoordinator:
         def __init__(self, backlog_store: BacklogStore | None = None) -> None:
             self.backlog_store = backlog_store
             self._manual_preempt_flag: bool = False
     ```
   - `trigger_track_a_preemption() -> None`: sets `_manual_preempt_flag = True`.
   - `clear_preemption_flag() -> None`: sets `_manual_preempt_flag = False`.
   - `should_preempt_track_b() -> bool`: returns `True` if `self._manual_preempt_flag` is `True` OR `(self.backlog_store is not None and self.backlog_store.has_queued_track_a())`.
2. **`DualTrackScheduler`**:
   - Orchestrates scanning, feature injection, preemption, and execution across Track A and Track B using a shared checkpointer (`MemorySaver` or `AsyncPostgresSaver`):
   - `submit_work_item(item: IncomingWorkItem) -> tuple[BacklogTicket, TriageDecision]`:
     - Runs `BacklogDeduplicator.check_candidate(...)` + `TriageRouterAgent.triage(...)`.
     - Enqueues into `BacklogStore`.
     - If `decision.track == "TRACK_A_FEATURE"` and `not decision.is_duplicate`: calls `self.preemption.trigger_track_a_preemption()`.
   - `run_next_ticket(graph: Any) -> dict[str, Any] | None`:
     - Atomically claims highest-priority runnable ticket via `store.claim_next_runnable()` (remember: Track A `QUEUED` ALWAYS beats Track B `PAUSED_PREEMPTED` or `QUEUED`!).
     - If the claimed ticket is `TRACK_A_FEATURE` and no other `TRACK_A_FEATURE` remains queued, clears `_manual_preempt_flag`.
     - If the ticket's prior status was `"PAUSED_PREEMPTED"`:
       - Resumes its existing LangGraph thread (`thread_id = ticket.thread_id`) via `graph.invoke(Command(resume={"action": "RESUME_PREEMPTED"}), config={"configurable": {"thread_id": ticket.thread_id}})` — skipping already-completed `ingest_task`, `hydrate_context`, and `run_deliberation`!
     - Otherwise starts a fresh `graph.invoke(initial_state, config=...)` with `track=ticket.track`, `priority_score=ticket.priority_score`, `initial_rank=ticket.assigned_rank`, and `requires_triage_hitl=ticket.requires_hitl_gate`.
     - Inspects resulting state:
       - If paused due to preemption (`status == "PAUSED_PREEMPTED"` or interrupt payload `reason == "PREEMPTED_BY_TRACK_A"`): calls `store.mark_preempted(ticket.ticket_id)`.
       - Else if interrupted for human HITL (`__interrupt__` present): calls `store.update_status(ticket.ticket_id, "ESCALATED_HITL")`.
       - Else if `pr_url` created: calls `store.update_status(ticket.ticket_id, "PR_READY", pr_url=...)`.
       - Else: calls `store.update_status(ticket.ticket_id, "FAILED")`.

#### 6.3 Add `build_phase3_graph` in `src/batuta/graph/workflow.py`
**IMPORTANT:** Keep `build_phase1_graph` and `build_phase2_graph` 100% untouched!

1. Add optional Phase 3 fields on `WorkflowDependencies`:
   ```python
   preemption_coordinator: PreemptionCoordinator | None = None
   curator_agent: RetrospectiveCuratorAgent | None = None
   ```
2. Implement `build_phase3_graph(deps: WorkflowDependencies, checkpointer: Any | None = None) -> Any`:
   - Includes all Phase 2 capabilities (`run_deliberation`, `run_peer_review`, N-tier step-up, HITL gates) PLUS three Phase 3 capabilities:
     1. **Triage Sensitive-Module Governance Gate (`triage_governance_gate` node after `hydrate_context`):**
        - If `state.get("requires_triage_hitl") is True` and `not state.get("triage_approved")`:
          - Invokes `interrupt(InterruptReviewPayload(..., trigger_reason="Sensitive module touched (auth/schema/CI); governance approval required.").model_dump())`.
          - On `APPROVE`: sets `triage_approved = True` and proceeds to `run_deliberation`.
          - On `ABORT`: sets `status = "FAILED"` and jumps to `run_retrospective`.
     2. **Cooperative Lossless Track-B Preemption Guard (`_check_preemption(state, paused_before_node)`):**
        - Checked at entry to `run_deliberation`, `provision_sandbox`, `run_implementer`, and `run_peer_review`:
        - If `state.get("track") == "TRACK_B_BUG"` and `deps.preemption_coordinator is not None` and `deps.preemption_coordinator.should_preempt_track_b()`:
          - If `state.get("sandbox_id")` is active: destroys the ephemeral container cleanly (`deps.sandbox_manager.destroy(state["sandbox_id"])`) so zero resources are held while preempted!
          - Calls `resume_val = interrupt({"reason": "PREEMPTED_BY_TRACK_A", "thread_id": state["thread_id"], "ticket_id": state["task"]["ticket_id"], "paused_before_node": paused_before_node})`!
          - **Upon Resume (`Command(resume={"action": "RESUME_PREEMPTED"})`):**
            - If the container was destroyed while paused at `run_implementer` or `run_peer_review`, automatically re-provisions a fresh sandbox workspace on `state["branch_name"]` (re-applying the spec via `provision_sandbox -> run_implementer` if needed, while keeping the already-approved 6-turn `deliberation_result`, `implementation_spec`, and `test_plan` 100% intact without re-running deliberation!) and continues execution seamlessly!
     3. **Curator-Powered Retrospective (`run_retrospective`):**
        - Uses `RetrospectiveCuratorAgent` (`deps.curator_agent or RetrospectiveCuratorAgent(deps.knowledge_store, deps.model_registry, dry_run=deps.sandbox_manager.dry_run)`), computing both `git_blob_sha` and `ast_symbol_hash` anchors!

---

### Step 7: CLI Phase 3 Subcommands (`src/batuta/cli.py`)

Extend `src/batuta/cli.py` while keeping existing `batuta run` and `batuta resume` backward-compatible:

1. Update `--phase` choices on `run` and `resume` to `choices=[1, 2, 3]` (selecting `build_phase3_graph` when `args.phase == 3`, keeping `default=2` or `3` — keep `default=2` on `run`/`resume` if any Phase 2 test invokes `cli` without `--phase`, or `default=3` since `build_phase3_graph` is 100% compatible with `Phase1TaskInput` when `requires_triage_hitl` is `False`! Setting `choices=[1, 2, 3], default=3` works cleanly for all tasks).
2. Add four new Phase 3 subcommands to `build_parser()` and `main()`:
   - **`batuta scan`**:
     - Args: `--repo` (default `"."`), `--backlog-db` (default `".batuta/backlog.db"`), `--models-config`, `--knowledge-dir`, `--publish-github-issues` (flag), `--dry-run` (flag).
     - Scans `--repo` via `ScannerAnalyzerAgent.scan_repository(...)`, triages & deduplicates each `FindingReport` via `DualTrackScheduler.submit_work_item(...)` into `TRACK_B_BUG`, prints JSON summary (`scanned_files_count`, `raw_findings_count`, `queued_count`, `duplicate_count`), and exits `0`.
   - **`batuta inject-feature`**:
     - Args: `--ticket-id` (optional, auto-generated `FEAT-<uuid6>` if omitted), `--title` (required), `--description` (required), `--target-files` (nargs `"+"`, required), `--repo` (default `"."`), `--backlog-db` (default `".batuta/backlog.db"`), `--models-config`, `--knowledge-dir`, `--dry-run` (flag).
     - Submits a `HUMAN_CLI` `IncomingWorkItem` into `DualTrackScheduler`, ensuring `track == "TRACK_A_FEATURE"`, `priority_score >= 80`, and `preempt_active_track_b is True`, prints the created `BacklogTicket` JSON, and exits `0`.
   - **`batuta worker-once`**:
     - Args: `--backlog-db` (default `".batuta/backlog.db"`), `--models-config`, `--sandbox-config`, `--knowledge-dir`, `--driver`, `--postgres-dsn`, `--dry-run` (flag).
     - Runs one `DualTrackScheduler.run_next_ticket(...)` cycle using `build_phase3_graph` and prints the JSON execution outcome (or `{"event": "queue_empty"}` if no runnable items exist).
   - **`batuta post-merge`**:
     - Args: `--ticket-id` (required), `--repo` (default `"."`), `--merge-sha` (default `"HEAD"`), `--backlog-db` (default `".batuta/backlog.db"`), `--models-config`, `--knowledge-dir`, `--dry-run` (flag).
     - Updates ticket to `"MERGED"` in `BacklogStore` (if present) and runs `RetrospectiveCuratorAgent.sync_merged_pr(..., persist=not args.dry_run)`, printing the `RetrospectiveReport` JSON.

---

## 3. Comprehensive Phase 3 Verification & Test Plan (`tests/`)

All 9 existing Phase 1 & Phase 2 test files MUST pass unchanged, plus you MUST create 5 new test modules covering every Phase 3 exit criterion from `docs/02`, `docs/04`, and `docs/System Prompts & Agent Blueprints.md`:

### 3.1 New Test File 1: `tests/test_scanner_and_analyzer.py`
1. `test_static_ast_collector_detects_security_and_bug_patterns(tmp_path)`:
   - Write a sample Python file containing `eval(user_input)`, `subprocess.run(cmd, shell=True)`, `def bad(items=[]): ...`, and `requests.get(url)` without `timeout`.
   - Run `StaticAnalysisCollector.scan_python_ast(...)` and assert `AST-SEC-EVAL`, `AST-SEC-SHELL-TRUE`, `AST-BUG-MUTABLE-DEFAULT`, and `AST-PERF-NO-TIMEOUT` are reported with exact 1-based line numbers.
2. `test_scanner_analyzer_steps_up_rank_when_confidence_below_threshold(tmp_path, monkeypatch)`:
   - Mock `ModelRegistry.chat_completion`:
     - Rank 1 returns `confidence_score=0.62, escalated_to_next_rank=True`.
     - Rank 2 returns `confidence_score=0.91, escalated_to_next_rank=False`.
   - Assert `ScannerAnalyzerAgent.scan_repository(...)` steps up from Rank 1 to Rank 2 (`model_routing.resolved_rank == 2`, `escalated_from_rank == 1`) and emits the vetted `FindingReport`.
3. `test_scanner_discards_low_confidence_false_positives_at_max_rank(tmp_path, monkeypatch)`:
   - Mock `ModelRegistry.chat_completion` returning `confidence_score=0.35` across ranks -> assert finding is filtered out of `ScanSummary.vetted_findings`.

### 3.2 New Test File 2: `tests/test_triage_and_deduplication.py`
1. `test_exact_and_high_semantic_similarity_deduplication(tmp_path)`:
   - Enqueue a bug ticket on `src/auth/login.py` about `"Null pointer crash when session token header is empty"`.
   - Submit a near-identical phrasing on `src/auth/login.py` -> assert `is_duplicate is True` and `duplicate_of_id` matches the first ticket, with `status == "DUPLICATE"` in `BacklogStore`.
2. `test_ambiguous_similarity_band_072_to_088_triggers_rank_step_up(tmp_path, monkeypatch)`:
   - Construct or mock a `DeduplicationMatch(is_duplicate=False, duplicate_of_id="BUG-1", similarity_score=0.80, ambiguous_band=True)`.
   - Verify `TriageRouterAgent` escalates from Rank 1 to Rank 2 (`escalated_from_rank == 1`) to adjudicate whether it is a duplicate.
3. `test_track_classification_priority_bounds_and_sensitive_governance_gate`:
   - Verify human feature -> `TRACK_A_FEATURE`, `80 <= priority_score <= 100`, `preempt_active_track_b is True`.
   - Verify scanner bugs -> `TRACK_B_BUG`, `preempt_active_track_b is False`, and strict ordering: `CRITICAL SECURITY` (`70..79`) > `HIGH BUG` (`50..69`) > `MEDIUM PERFORMANCE` (`30..49`) > `LOW TECH_DEBT` (`10..29`).
   - Verify target path `migrations/002_users.sql` or `src/auth/jwt.py` forces `requires_hitl_gate is True`.

### 3.3 New Test File 3: `tests/test_dual_track_and_github.py`
1. `test_dual_track_queue_orders_track_a_ahead_of_all_track_b_severities(tmp_path)`:
   - Enqueue 3 `TRACK_B_BUG` tickets (`TECH_DEBT` score 20, `BUG` score 60, `SECURITY` score 78), then enqueue 1 `TRACK_A_FEATURE` (score 85).
   - Pop items sequentially via `claim_next_runnable()`: assert dequeue order is `[TRACK_A (85), SECURITY (78), BUG (60), TECH_DEBT (20)]`.
2. `test_github_webhook_hmac_verification_and_label_routing(tmp_path)`:
   - Test `verify_github_signature` rejects invalid signatures and accepts valid HMAC-SHA256 signatures.
   - Dispatch `issues` webhook with `labels=[{"name": "type:feature"}]` -> assert `TRACK_A_FEATURE` ticket queued and `PreemptionCoordinator.should_preempt_track_b() is True`.
   - Dispatch `issues` webhook with `labels=[{"name": "type:bug"}, {"name": "agent:queued"}]` -> assert `TRACK_B_BUG` ticket queued.

### 3.4 New Test File 4: `tests/test_preemption_and_phase3_e2e.py`
1. `test_track_a_feature_preempts_in_progress_track_b_without_losing_deliberation_state(tmp_path)`:
   - Start a `TRACK_B_BUG` ticket on `build_phase3_graph` with a shared `MemorySaver` checkpointer and `DualTrackScheduler`.
   - Have `run_deliberation` succeed (recording `deliberation_calls = 1`) and inject a `TRACK_A_FEATURE` into `BacklogStore` right before `provision_sandbox` / `run_implementer`!
   - Assert the `TRACK_B_BUG` run pauses cleanly via `interrupt()` (`reason == "PREEMPTED_BY_TRACK_A"`), destroys any active sandbox container, and transitions to `PAUSED_PREEMPTED` in `BacklogStore`.
   - Run `scheduler.run_next_ticket(graph)`: assert `TRACK_A_FEATURE` executes to `PR_READY` FIRST!
   - Run `scheduler.run_next_ticket(graph)` again: assert `TRACK_B_BUG` resumes from its checkpoint, does NOT re-run `run_deliberation` (`deliberation_calls` stays `1` for Track B!), completes verification & peer review, and reaches `PR_READY`!
2. `test_triage_sensitive_module_governance_interrupt(tmp_path)`:
   - Run `build_phase3_graph` on a ticket touching `src/auth/tokens.py` (`requires_triage_hitl=True`).
   - Assert graph pauses at `triage_governance_gate` before `run_deliberation`, and resuming with `APPROVE` completes the workflow.

### 3.5 New Test File 5: `tests/test_post_merge_curator.py`
1. `test_ast_symbol_hash_ignores_comments_but_flags_signature_changes(tmp_path)`:
   - Initialize a git repo with `src/service.py` (`def process(x: int) -> int: return x + 1`).
   - Anchor an `ACTIVE` `INVARIANT` entry with both `git_blob_sha` and `ast_symbol_hash`.
   - Commit a comment-only edit (`# added comment`) -> `git_blob_sha` changes, `ast_symbol_hash` stays identical -> assert `hydrate_for_files(..., current_blob_shas=..., current_ast_hashes=...)` keeps entry `ACTIVE`!
   - Commit a signature change (`def process(x: int, y: int) -> int: ...`) -> `ast_symbol_hash` changes -> assert `hydrate_for_files` transitions entry to `SUSPECT`!
2. `test_post_merge_curator_updates_arch_map_and_deprecates_deleted_files(tmp_path)`:
   - Initialize git repo with `src/legacy.py` (anchored by `INV-LEG` in `architecture_map.json`).
   - Create a commit that deletes `src/legacy.py` and adds `src/new_engine.py` (`class Engine: ...`).
   - Run `RetrospectiveCuratorAgent.sync_merged_pr("T-MERGE-1", tmp_path, persist=True)`.
   - Assert `INV-LEG` transitioned `ACTIVE -> SUSPECT` (and on a second invalidation moves to `quarantine.json`), a new `COMPONENT_BOUNDARY` entry for `src/new_engine.py` was written to `architecture_map.json`, and `KnowledgeStore` reloads cleanly from disk.

---

## 4. Final Definition of Done (Verification Commands)

Before declaring Phase 3 complete, the implementing agent MUST run all six commands below from the repository root and confirm **zero errors and 100% green tests**:

```bash
# 1. Editable install check
.venv/bin/pip install --no-deps -e .

# 2. Static lint check (zero warnings/errors)
.venv/bin/ruff check src/ tests/

# 3. Static type check (zero errors across all packages)
.venv/bin/mypy src/batuta/

# 4. Full Phase 1 + Phase 2 + Phase 3 test suite
.venv/bin/pytest -v tests/

# 5. CLI Autonomous Scan + Priority Feature Injection + Preemptive Worker Smoke Test
SMOKE_DB="/tmp/opencode/smoke-phase3-backlog.db"
rm -f "$SMOKE_DB"*
.venv/bin/python -m batuta.cli scan --repo . --backlog-db "$SMOKE_DB" --dry-run
.venv/bin/python -m batuta.cli inject-feature \
  --ticket-id FEAT-SMOKE-1 \
  --title "Add healthcheck endpoint" \
  --description "Expose deterministic gateway health status" \
  --target-files src/batuta/gateway/model_registry.py \
  --backlog-db "$SMOKE_DB" \
  --dry-run
.venv/bin/python -m batuta.cli worker-once --backlog-db "$SMOKE_DB" --dry-run

# 6. CLI Post-Merge Curator Smoke Test
.venv/bin/python -m batuta.cli post-merge --ticket-id FEAT-SMOKE-1 --repo . --dry-run
```
