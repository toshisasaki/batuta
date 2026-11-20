# **04 \- Batuta: Phased Implementation Plan**

# **Executive Overview**

This document outlines the structured 8-week implementation strategy for deploying Batuta, an Autonomous AI Software Development Workflow. The roadmap progresses from core sandbox execution through multi-agent deliberation and continuous bug discovery to enterprise-grade governance and observability.

| Phase | Timeline | Focus Area | Core Deliverable |
| :---- | :---- | :---- | :---- |
| **Phase 1** | Weeks 1–2 | Sandbox & Deterministic Pipeline | Single-agent execution loop with isolated Docker runtime |
| **Phase 2** | Weeks 3–4 | Multi-Agent Deliberation & Quality | Pre-execution debate layer with architectural and security gating |
| **Phase 3** | Weeks 5–6 | Autonomous Backlog & Discovery | Dual-track scheduling and background static/LLM scanning |
| **Phase 4** | Weeks 7–8 | Governance & Optimization | Token budget controls, HITL interrupts, and tracing telemetry |

---

# **Phase 1: Foundation, Sandbox & Deterministic Execution Pipeline (Weeks 1–2)**

**Goal:** Establish a safe, single-agent execution loop capable of taking a well-defined ticket, editing code in an isolated container, running tests and linters, and opening a draft Pull Request.

## **Key Activities**

* **Sandbox Environment:** Set up a Docker-based ephemeral sandbox template with repository dependencies pre-cached and outbound network access strictly restricted.  
* **State Management:** Build the core LangGraph state machine configured with PostgreSQL checkpointing (`Ingest -> Implement -> Verify -> PR`).  
* **Coding Worker Integration:** Integrate a headless coding worker (e.g., Aider or OpenHands) inside the sandbox to apply patches derived from structured task prompts.  
* **Verification Gates:** Wire deterministic verification gates—including unit test runners, code linters, and `gitleaks` secret scanners—with a strict retry budget (maximum of 3 repair iterations) integrated with N-tier vertical step-up escalation (attempt 1 at baseline rank, stepping up current\_rank \+ 1 up to Rank N on subsequent retries before HITL escalation).  
* **Provider-Agnostic Model Gateway:** Configure the unified N-tier LLM routing layer (e.g., LiteLLM or universal model adapters) with user-configurable API keys, endpoint bindings, and arbitrary capability ranks (`1..N`) with ordered fallback chains in `config/models.yaml` supporting Google AI, OpenAI, Anthropic, and local OpenAI-compatible endpoints (Ollama/vLLM).

## **Key Deliverables**

* Dockerfile container templates for secure execution.  
* LangGraph state machine codebase with persistence layer.  
* Integrated CLI worker harness for localized file patching.  
* Automated repair loop with standard linting and security steps.

## **Exit Criteria**

A manually submitted JSON task triggers an isolated container run, successfully passes all local tests and linters, and produces a clean draft Pull Request accompanied by full execution logs.

---

# **Phase 2: Multi-Agent Deliberation & Quality/Security Critique (Weeks 3–4)**

Goal: Introduce a conversational debate layer prior to code generation so architectural trade-offs, test coverage requirements, and security constraints are thoroughly vetted upfront.

## **Key Activities**

* **Debate Framework & Gating:** Implement an AutoGen / AG2 (or Microsoft Agent Framework) group chat node inside the LangGraph `Debating` state, requiring unanimous three-way sign-off from all agent personas before advancing to Implementation (with unresolved deadlocks escalating to HITL).  
* **Persona Specification:** Configure three specialized agent personas:  
  * **Lead Architect:** Evaluates design principles, modularity, and structural changes.  
  * **QA & Test Strategist:** Defines required test cases, edge scenarios, and coverage goals.  
  * **Security & Standards Auditor:** Enforces compliance, safe API usage, and vulnerability mitigation.  
* **Structured Output Design & Unanimous Approval:** Define strict structured outputs (`ImplementationSpec`, `TestPlan`, and `AuditVerdict`) using Pydantic schemas, enforcing explicit sign-off from the Lead Architect (quality/maintainability), QA & Test Strategist (testability/edge cases), and Security & Standards Auditor (security/standards) to proceed, while standardizing strictly on Batuta's bounded 6-turn deliberation cap before HITL escalation.  
* **SAST Integration:** Add Semgrep static application security testing (SAST) rules to the Verification Gate and empower the Security Auditor to review final diffs against the agreed specification.

## **Key Deliverables**

* Multi-agent conversation orchestrator with defined persona prompts.  
* Pydantic schemas for structured specifications and test plans.  
* Semgrep rule engine integrated into the execution gate.  
* Automated diff-checking mechanism matching output against specifications.

## **Exit Criteria**

Every task generates a documented architectural and testing plan prior to implementation, requiring unanimous three-way sign-off from the Lead Architect, QA & Test Strategist, and Security Auditor to advance from the Debating state (with deadlocks escalating to HITL), and patches introducing known SAST violations or missing required tests are automatically rejected.

---

# **Phase 3: Autonomous Bug Discovery & Dual-Track Backlog (Weeks 5–6)**

Goal: Enable continuous background repository scanning and build a prioritized dual-track queue separating autonomous bug fixes from human feature requests.

## **Key Activities**

* **Repository Scanner:** Build the **Scanner & Analyzer Agent** combining static analysis outputs with targeted LLM module audits to identify latent bugs, edge-case crashes, and technical debt.  
* **Deduplication Engine:** Implement a backlog deduplication and triage service utilizing semantic embeddings and structured issue matching to prevent duplicate tickets.  
* **Dual-Track Scheduler:** Construct a dual-track scheduler synchronized with GitHub Issues labels:  
  * **Track A:** Human Features (`type:feature`)  
  * **Track B:** Autonomous Bugs (`type:bug`, `agent:queued`)  
* **Priority Preemption:** Implement priority preemption within LangGraph so queued human feature requests immediately pause or take precedence over background bug-fixing workers.

## **Key Deliverables**

* Automated Scanner & Analyzer Agent service.  
* Embedding-based issue deduplication module.  
* Dual-track queue manager with GitHub API webhooks.  
* State machine preemption logic for immediate feature handling.

## **Exit Criteria**

The system autonomously populates a clean backlog of valid bugs from an existing codebase, resolves low-risk bugs end-to-end, and immediately prioritizes a newly labeled feature request upon injection.

---

# **Phase 4: Observability, Governance & Continuous Optimization (Weeks 7–8)**

Goal: Harden the system for unattended operational environments with granular cost controls, human approval gates, and performance telemetry.

## **Key Activities**

* **Telemetry Deployment:** Deploy self-hosted observability (Langfuse or OpenTelemetry traces) to track token consumption, debate efficiency, and execution pass/fail rates per agent role.  
* **Human-in-the-Loop (HITL):** Configure HITL interrupts in LangGraph for high-impact actions, including database schema migrations, dependency upgrades, or modifications touching sensitive security modules.  
* **MCP Control Server & Mobile Approval Dashboard:** Build an Model Context Protocol (MCP) server exposing tools (`list_pending_approvals`, `get_interrupt_context`, `submit_human_decision`, and `inject_priority_feature`) over stdio and authenticated HTTP/SSE for IDEs, CLI tools, and voice assistants, paired with a mobile-first PWA dashboard featuring push notifications and passkey/OAuth authentication to inspect diffs/specs and resume interrupted LangGraph threads remotely.  
* **Circuit Breakers:** Implement strict token consumption and execution time circuit breakers per ticket to prevent runaway loops on ambiguous or complex bugs.  
* **Benchmarking & Routing:** Establish evaluation benchmarks using historical repository issues to tune agent prompts and optimize provider-agnostic N-tier capability rankings, step-up escalation thresholds, and ordered fallback chains across Google AI, OpenAI, Anthropic, and local models.

## **Key Deliverables**

* Centralized telemetry dashboard monitoring tokens, costs, and success metrics.  
* HITL interrupt policies, MCP remote control server (for IDEs/CLIs/assistants), and mobile-first PWA approval dashboard with push notifications.  
* Automated circuit breaker middleware for runtime execution limits.  
* Model-routing configurations paired with performance evaluation suites.

## **Exit Criteria**

Unattended multi-day operation achieved with predictable token budgets, zero unapproved high-risk merges, high resolution rates across autonomous bugs and human feature requests, and verification that high-risk interrupts trigger mobile push notifications and can be inspected and approved/resumed remotely via both the mobile dashboard and an MCP-connected CLI/assistant client.

---

# **Sign-off & Governance Approvals**

| Role | Approver | Approval Status | Date |
| :---- | :---- | :---- | :---- |
| Lead Systems Architect | Person | Pending | Date |
| Head of Security | Person | Pending | Date |
| Engineering Director | Person | Pending | Date |

---

# **7\. Living Codebase Memory & Phased Knowledge Lifecycle Architecture**

## **Hybrid Storage Architecture**

The memory system combines version-controlled in-repository artifacts under `.batuta/knowledge/` (`architecture_map.json`, `quirks_and_gotchas.md`, `failure_lessons.json`, and `quarantine.json`) with an indexed semantic/AST cache in PostgreSQL (`pgvector`) keyed by file path, AST symbol hash, and `last_verified_commit`.

## **4-State Phased Knowledge Deprecation Lifecycle**

| State | Trigger / Condition | System Behavior | Transition Action |
| :---- | :---- | :---- | :---- |
| **ACTIVE** | Verified insight or mapping matching current HEAD and AST hashes. | Injected into pre-flight context for relevant target modules. | Transitions to SUSPECT if unreferenced across 5 consecutive runs touching the file or AST hash changes. |
| **SUSPECT** | Marked Apparently Useless or modified file hash detected. | Injected into context with re-validation flag for explicit agent verification. | Re-promoted to ACTIVE if validated; moves to QUARANTINED if invalidated by agent/run. |
| **QUARANTINED** | Deprecated or explicitly invalidated insight. | Excluded from prompt injection; moved to quarantine.json for audit history. | Automatically purged and transitions to PRUNED after 30 days in quarantine. |
| **PRUNED** | 30-day quarantine expiration complete. | Permanently removed from version-controlled knowledge base and pgvector index. | Final archived state. |

