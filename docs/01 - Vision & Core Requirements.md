# **01 \- Batuta: Vision & Core Requirements**

# **1\. Executive Vision**

Build Batuta, a self-sustaining, multi-agent software engineering platform that operates continuously on existing codebases to detect defects, log structured findings, and implement vetted fixes—while seamlessly accepting human-injected feature requests and priority overrides. It maintains a living, self-healing codebase knowledge store and executes post-run retrospectives to prevent repetitive codebase investigation and continuously learn from failed attempts and architectural discoveries.

Rather than relying on a single monolithic LLM loop, the system separates exploratory architectural debate from deterministic execution, testing, and security enforcement.

# **2\. Batuta Core Functional Pillars**

## **Autonomous Bug Discovery & Backlog Generation**

* **Continuous Scanning:** Continuously scan repositories using static analysis, linters, dependency scanners, and LLM-powered semantic code review.  
* **Defect Identification:** Target bugs, performance bottlenecks, technical debt, and security vulnerabilities across the system.  
* **Structured Backlog Management:** Automatically deduplicate, categorize, and log findings into a central structured backlog.

## **Dual-Track Work Management (Bugs vs. Features)**

* **Strict Classification:** Maintain clear operational boundaries between background autonomous bug-fix tasks and human-submitted feature requests.  
* **Dynamic Priority Preemption:** Support priority overrides so human-injected features immediately preempt background maintenance work without losing state on in-progress tasks.

## **Multi-Agent Architectural Debate & Design**

* **Specialized Agent Consensus:** Convene specialized agents (Lead Architect for quality & maintainability, QA & Test Strategist for testability & edge-case coverage, and Security & Standards Auditor for security & standards compliance) and require unanimous three-way sign-off as a hard gating prerequisite on both the technical specification and testing strategy before any sandboxed implementation begins. Unresolved deadlocks after the bounded turn cap (6 turns) escalate to a Human-in-the-Loop (HITL) interrupt.  
* **Trade-off Evaluation:** Debate competing implementation approaches and evaluate structural and performance trade-offs.  
* **Technical Specification:** Formalize consensus into a unified technical spec alongside a comprehensive testing strategy.

## **Isolated Implementation & Validation Loop**

* **Sandboxed Execution:** Execute approved specifications using dedicated coding and testing agents inside isolated runtime environments.  
* **Automated Gating:** Enforce mandatory pass criteria across unit tests, integration tests, static code analysis, and security checks before opening or merging pull requests.

## **Remote Control, Mobile Approvals & External MCP Interoperability**

* **Unified MCP Control Interface:** Expose workflow state, backlog management, and human-in-the-loop (HITL) interrupt gates via a Model Context Protocol (MCP) server, enabling seamless remote control from IDEs, CLI coding agents (e.g., Claude Code, Gemini CLI, Codex), voice assistants, and web clients.  
* **Mobile-First Approval Dashboard & Notifications:** Support push notifications (webhooks/PWA) when LangGraph workflows pause at high-risk HITL interrupts, allowing authorized users to inspect condensed architectural specs, security verdicts, and diffs from a mobile browser to approve, request revisions, or abort runs remotely.

## **Living Codebase Memory & Continuous Retrospective Layer**

* **Pre-Flight Context Hydration:** Maintain persistent, version-controlled codebase knowledge (.batuta/knowledge/ coupled with indexed semantic/AST embeddings) so agents receive pre-digested module boundaries, domain invariants, and historical failure lessons without repeating initial codebase exploration on every run.  
* **Continuous In-Run Annotation:** Require agents across all phases (Triage, Debate, Implementation, Verification, and Security Audit) to annotate non-obvious codebase particularities, verification failure root causes, and architectural discoveries into the active workflow state.  
* **Post-Run & Post-Merge Retrospective:** Execute a dedicated Retrospective & Knowledge Curator step after every run (whether merged, rejected, or escalated to HITL) to synchronize architectural maps with merged diffs and distill failure lessons.  
* **Phased Knowledge Deprecation (ACTIVE \-\> SUSPECT \-\> QUARANTINED \-\> PRUNED):** Prevent knowledge bloat and impulsive deletion by evaluating stale or unused knowledge entries through a multi-stage lifecycle—first marking questionable entries as SUSPECT for verification, moving confirmed obsolete entries to QUARANTINED (excluded from prompts), and finally PRUNED after a safe retention window.

# **3\. Batuta Non-Functional & Engineering Quality Standards**

* 

| Quality Pillar | Focus Area | Core Standard & Implementation |
| :---- | :---- | :---- |
| **Code Quality & Maintainability** | Architecture & Style | Enforce strict adherence to repository style guides, modularity principles, clean abstractions, and documentation standards. Reject overly complex or monolithic patches during peer review. |
| **Security-First Guardrails** | Risk Prevention | Prevent introduction of vulnerabilities (e.g., injection flaws, insecure dependencies, leaked secrets, unsafe concurrency) through dedicated security critique during design debate and automated SAST/dependency gating prior to merge. |
| **Deterministic State & Recovery** | System Resilience | Ensure long-running workflows survive process interruptions via checkpointed state machines, allowing tasks to pause, resume, or roll back cleanly. |
| **Human-in-the-Loop Governance** | Control & Audit | Provide clear approval gates for high-risk changes, architectural shifts, and final pull request merges, backed by full audit logs of agent debates and test results. |
| **Continuous Self-Improvement & Context Hygiene** | Knowledge & Token Efficiency | Eliminate redundant repository investigation via commit-SHA/AST-anchored context caching, mandatory failure retrospectives, and phased deprecation of obsolete knowledge entries. |

* **Dynamic Model Routing & Token Optimization:** Require a provider-agnostic N-tier model ranking and routing layer with user-configurable API keys and local endpoints—allowing teams to configure and prioritize an arbitrary number of capability ranks (e.g., Rank 1 through Rank N, ordered from fast/cost-effective models to premier reasoning models) across Google AI, OpenAI, Anthropic, or self-hosted local models, with automated step-up escalation and ordered fallback chains while optimizing token usage across scanning, planning, implementation, and verification.

