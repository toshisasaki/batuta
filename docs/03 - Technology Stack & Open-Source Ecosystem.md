# **03 \- Batuta: Technology Stack & Open-Source Ecosystem**

# **1\. Batuta Orchestration & Multi-Agent Frameworks**

* **LangGraph (`langchain-ai/langgraph`):** Serves as Batuta's deterministic outer workflow engine. Provides typed state schemas, conditional branching, cycle limits, human-in-the-loop interrupts, and durable checkpointing (backed by PostgreSQL or SQLite) so long-running coding tasks survive crashes and support priority preemption.  
* **AutoGen / AG2 & Microsoft Agent Framework (`microsoft/autogen`, `ag2ai/ag2`, `microsoft/agent-framework`):** Powers the conversational multi-agent debate layer. Enables group-chat patterns where Architect, QA, and Security agents critique proposals, enforcing Batuta's bounded 6-turn deliberation cap and unanimous three-way Pydantic sign-off gate (`ImplementationSpec`, `TestPlan`, `AuditVerdict`) before handing structured outputs back to LangGraph nodes. Note: Microsoft consolidated AutoGen and Semantic Kernel into `microsoft/agent-framework` while community development continues via `ag2`; wrapping the debate step behind a clean LangGraph node interface prevents vendor/API lock-in.  
* **Magentic-One Patterns (`MagenticOne-LangGraph`):** Reference architecture demonstrating how to map multi-agent planner/coder/terminal roles into a centralized LangGraph state graph with reducer-based message tracking.  
* **Framework-Agnostic Interoperability (MCP & A2A):** Use the Model Context Protocol (MCP) to expose repository tools, linters, and issue trackers uniformly across different agent runtimes, and structured JSON/Pydantic contracts to exchange state between LangGraph and external coding agents.

## **1.1 Provider-Agnostic LLM Gateway & Local Model Runtimes**

To decouple agent logic from specific model vendors and support both cloud and self-hosted runtimes, integrate unified provider abstraction tools and local inference engines:

* **LiteLLM (`BerriAI/litellm`) & Universal Model Clients:** Normalize API calls across Google AI (Gemini), OpenAI, Anthropic (Claude), and custom OpenAI-compatible endpoints using LangChain/AutoGen model abstractions powered by user-supplied environment keys (`GOOGLE_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`) and configurable base URLs. Power a user-defined N-tier capability ranking (`1..N`) featuring ordered per-tier fallback lists, horizontal failover on rate limits or errors, and vertical step-up escalation from lightweight models up to premier cloud reasoning models.  
* **Local Inference Runtimes:** Leverage engines such as **Ollama (`ollama/ollama`)**, **vLLM (`vllm-project/vllm`)**, and **LM Studio** for privacy-focused, air-gapped, or cost-free Rank 1 (baseline rank) execution of open-weights models (e.g., Llama 3, Qwen 2.5, DeepSeek-R1), enabling local-first processing before escalating vertically through the N-tier ranking as needed.

## **1.2 External MCP Control Server & Mobile HITL Stack**

* **MCP Server Implementation:** Python `mcp` SDK (`modelcontextprotocol/python-sdk` / FastMCP) exposing LangGraph thread states, `interrupt()` payloads, and `update_state` resume actions over `stdio` (for local IDEs and CLI agents like Claude Code, Gemini CLI, and Codex) and authenticated Streamable HTTP/SSE (for remote assistants and web frontends).  
* **Mobile HITL Dashboard & Notification Delivery:** Next.js / React or SvelteKit Progressive Web App (PWA) paired with WebAuthn/Passkey or OAuth2 authentication, Web Push API / ntfy / Pushover / Telegram/Slack webhook dispatchers for instant mobile alerts on LangGraph interrupts, and LangGraph Studio for local graph visualization and debugging.

## **1.3 Codebase Context Management & Knowledge Store Stack**

* **In-Repository Canonical Knowledge (`.batuta/knowledge/`):** Structured JSON and Markdown artifacts (`architecture_map.json`, `quirks_and_gotchas.md`, `failure_lessons.json`, `quarantine.json`) versioned directly in Git alongside the codebase so both Batuta agents and external MCP clients share a single source of truth.  
* **Semantic & AST Indexing (`pgvector` \+ `tree-sitter`):** PostgreSQL with `pgvector` for semantic retrieval of historical failure lessons and architectural rules, paired with `tree-sitter` AST symbol hashing and `git` blob SHA tracking to detect file staleness without re-scanning unchanged modules.  
* **Lifecycle & Retrospective Engine:** Deterministic state-transition rules managing the 4-state knowledge lifecycle (`ACTIVE -> SUSPECT -> QUARANTINED -> PRUNED`) driven by post-run and post-merge LangGraph retrospective nodes.

# **2\. Open-Source Autonomous Coding & CLI Agents**

Rather than writing file-editing and AST-navigation primitives from scratch, invoke specialized open-source coding harnesses inside the Execution Plane:

* **Aider (`Aider-AI/aider`):** Terminal-based AI pair programmer with strong repository map generation, multi-file diff editing, and automatic git commit/lint integration. Ideal as a headless worker invoked by the Implementer node.  
* **OpenHands (`All-Hands-AI/OpenHands`):** Full autonomous software engineering agent platform featuring a sandboxed Docker runtime, bash execution, browser/API inspection, and multi-step issue resolution.  
* **SWE-agent (`SWE-agent/SWE-agent`):** Provides agent-computer interface (ACI) primitives optimized for navigating large codebases, reproducing bugs, and validating patches against test suites.  
* **Pydantic AI (`pydantic/pydantic-ai`):** Useful for lightweight, type-safe helper agents (such as the Triage Router or Backlog Deduplicator) requiring strict schema validation and dependency injection.

# **3\. Code Quality, Static Analysis & Security Tooling**

Agents must verify changes with deterministic tools rather than relying solely on LLM self-reflection:

* **Static Analysis & Linting:** Language-native toolchains (e.g., `clippy` / `cargo test` for Rust, `ruff` / `mypy` / `pytest` for Python, `eslint` / `tsc` for TypeScript) integrated as mandatory Verification Gate steps.  
* **Security Scanning (SAST & Dependencies):**  
  * **Semgrep (`semgrep/semgrep`):** Fast, customizable static analysis rules for catching security anti-patterns and enforcing team-specific architectural boundaries.  
  * **Trivy / Grype / cargo-audit / pip-audit:** Automated vulnerability scanning for third-party dependencies and container images.  
  * **Gitleaks (`gitleaks/gitleaks`):** Pre-commit and pre-PR secret scanning to ensure credentials or tokens are never committed.

# **4\. Sandboxing, State Persistence & Observability**

| Layer | Recommended Open-Source Tools | Purpose |
| :---- | :---- | :---- |
| **Execution Sandbox** | Arapuca (Process & libkrun MicroVM modes), Docker / Podman \+ gVisor (runsc), or Firecracker microVMs | Dual-mode pluggable isolation: daemonless sub-5ms OS process confinement (Landlock, seccomp-bpf, Seatbelt, AppContainer) for background scanning/local CLI, and OCI containers (with gVisor) or Arapuca libkrun KVM microVMs for untrusted code execution and verification. |
| **State & Backlog Store** | PostgreSQL \+ GitHub Issues / Projects API | Stores LangGraph checkpoints, task priority queues (Features vs. Bugs), syncs human-visible tickets, and stores `.batuta/knowledge/` indices, AST/commit SHA anchors, and 4-state knowledge lifecycle metadata in PostgreSQL (`pgvector`). |
| **Observability & Tracing** | OpenTelemetry, Langfuse (`langfuse/langfuse`), or Arize Phoenix | Self-hosted trace inspection for debugging multi-agent debates, token spend, and failure loops. |
| **Git & CI Integration** | GitHub CLI (`gh`), Forgejo / Gitea, GitHub Actions | Automates branch creation, PR submission with debate summaries, and final CI verification. |
| **Remote Control & HITL Interface** | FastMCP (Python MCP SDK), LangGraph Studio, PWA Dashboard, Web Push / ntfy | Exposes workflow control and interrupt approvals to IDEs, CLI tools, voice assistants, and mobile browsers with push notifications. |

## **4.1 Pluggable Sandbox Architecture (Docker/gVisor & Arapuca)**

* **Arapuca Process Mode (`arapuca`):** Daemonless, cross-platform Rust sandbox (Linux Landlock \+ seccomp-bpf \+ cgroups v2, macOS Seatbelt, Windows AppContainer) with \<5ms startup overhead, fail-closed security, `ARAPUCA_*` environment stripping, `AGENT_NETWORK_PROXY` survival, and SOC 2 compliance audit logging. Ideal for the Scanner & Analyzer Agent and local developer CLI runs.  
* **Container & MicroVM Execution Mode (`Dockerfile.sandbox` \+ `gVisor` / `arapuca vm`):** Reproducible pre-cached toolchain environments (`aider-chat`, `ruff`, `mypy`, `pytest`, `semgrep`, `gitleaks`) running either as hardened OCI containers (`--network none`, `--read-only`, `--cap-drop ALL`, `--runtime=runsc` via gVisor) or hardware-isolated KVM microVMs via `arapuca vm` (`libkrun` \+ `virtiofs` \+ `vsock` guest agent) with built-in host proxy routing to the Model Gateway.

| Sandbox Engine | Startup Latency | Isolation Boundary | Kernel Sharing | Resource Overhead | Primary Use Case |
| :---- | :---- | :---- | :---- | :---- | :---- |
| **Proposed Docker Sandbox (runc)** | \~300ms \- 1s | Namespaces, cgroups, Capabilities | Shared Host Kernel | Low-Medium (\~50MB/container) | Baseline containerized tool execution |
| **Arapuca (Process Mode)** | \<5ms | OS Landlock, seccomp-bpf, Seatbelt, AppContainer | Shared Host Kernel | Near-Zero (\<5MB process limit) | Fast background scanning, local CLI agents |
| **Arapuca (libkrun VM Mode)** | \~50ms \- 100ms | Hardware KVM / Hypervisor Boundary | Isolated Guest Kernel | Lightweight (\~15-30MB RAM base) | High-security untrusted code execution |
| **Anthropic srt (bwrap/Seatbelt)** | \<10ms | Bubblewrap (Linux) / Seatbelt (macOS) | Shared Host Kernel | Near-Zero | Subprocess isolation for CLI tools |
| **Docker \+ gVisor (runsc)** | \~500ms \- 1.5s | Application Kernel in Userspace | Interposed Sentry Kernel | Medium (\~80MB/container) | Hardened OCI container execution |
| **Firecracker MicroVM (E2B OSS)** | \~150ms \- 300ms | Hardware KVM / Minimal VMM | Isolated Guest Kernel | Medium (\~128MB RAM minimum) | Multi-tenant isolated cloud sandboxes |

