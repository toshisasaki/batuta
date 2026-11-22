# Current Limitations & Known Constraints (`v1.0.0`)

Batuta `v1.0.0` provides a complete, tested implementation across Phases 1–4. Before adopting it in production, teams should be aware of the following current limitations and operational constraints:

---

## 1. Language & Static Analysis Scope
- **Python-First AST Tooling:** `KnowledgeStore` AST symbol hashing (`compute_ast_symbol_hashes`), `RepoContextExtractor`, and the built-in offline scanner (`AST-SEC-*`, `AST-BUG-*`, `AST-PERF-*`, `AST-DEBT-*`) currently parse **Python** source files using Python's `ast` module. Non-Python repositories can still use Batuta's sandboxed execution, Git blob SHA tracking, `gitleaks`, `semgrep`, and custom `build_commands` / `lint_commands` / `test_commands`, but AST-level symbol staleness and built-in AST scanning are Python-only.
- **Offline Semgrep Ruleset Size:** `docker/semgrep-rules.yaml` ships with 10 curated OWASP/CWE rules for offline `--network=none` execution. Teams requiring broader framework-specific SAST coverage should append custom rules to `docker/semgrep-rules.yaml` and rebuild `batuta-sandbox:latest`.

## 2. Checkpointing & Cross-Process Resumption
- **PostgreSQL Required for Cross-Process HITL Resume:** By default (when `--postgres-dsn` and `BATUTA_POSTGRES_DSN` are unset), Batuta uses LangGraph's in-memory `MemorySaver`. While sufficient for `--dry-run`, tests, and single-process `batuta serve`, **interrupted threads cannot be resumed from a separate `batuta resume` CLI invocation unless PostgreSQL is configured**.
- **Single-Node SQLite State:** `.batuta/backlog.db`, `.batuta/telemetry.db`, and `.batuta/governance_audit.db` use local WAL-mode SQLite files. They support concurrent local processes on the same host, but do not yet replicate across multi-host worker clusters.

## 3. Sandbox & Platform Constraints
- **Windows Native Sandbox Limitations:**
  - `asyncio.start_unix_server` is unavailable on Windows; `ModelGatewayProxy` automatically falls back to loopback TCP (`127.0.0.1:<port>`).
  - Hardened Linux container isolation (`--runtime=runsc`, Unix Domain Socket bind mounts, `arapuca_vm`, `arapuca_process`) requires **Linux or WSL2**.
- **gVisor Fallback Behavior:** When `gvisor_enabled: true` is set in `config/sandbox.yaml` on a host without `runsc` installed, the Docker driver falls back to the host's default OCI runtime (`runc`/`crun`). Operators running untrusted repositories should verify `runsc` or `arapuca_vm` is installed rather than relying on fallback.
- **WSL2 `mypy` Performance:** Running `mypy` against a `.venv` mounted over `/mnt/c` (9p) can stall while indexing `site-packages`. Use `mypy --no-site-packages --cache-dir=/tmp/mypy_cache src/batuta/` in WSL2 environments.

## 4. Remote Control Server & Mobile PWA
- **Plaintext HTTP Only (Bring Your Own TLS):** `BatutaControlHttpServer` (`batuta serve`) is a lightweight `asyncio` HTTP/1.1 + SSE server without built-in TLS termination. For remote or mobile access outside `127.0.0.1`, you **must** place it behind a TLS reverse proxy (Caddy, Nginx, Tailscale Serve, or Cloudflare Tunnel).
- **Single Static Bearer Token:** Authentication uses a single shared `BATUTA_CONTROL_TOKEN` rather than per-user OAuth2/OIDC or RBAC. Reviewer identity in audit attestations is supplied by the authenticated client payload.
- **SSE Snapshot Semantics:** `GET /sse` currently emits the MCP `/mcp` endpoint discovery event and the current pending `hitl_interrupt` snapshot per connection rather than maintaining a long-lived push pub/sub broker; the PWA refreshes state on demand and via deep-linked push alerts (`ntfy` / webhooks).
- **Notification Webhook Secret Wiring:** `InterruptNotifier` supports HMAC-SHA256 `X-Batuta-Signature-256` signing when `webhook_secret` is passed programmatically, but `config/governance.yaml` does not yet expose a `webhook_secret_env` field for CLI-driven runs.

## 5. Worker Loop & Autonomous Operations
- **Single-Shot Worker CLI:** `batuta worker-once` claims and executes one ticket per invocation (using `build_phase3_graph`). Continuous daemon polling is currently left to external schedulers (`cron`, `systemd` timers, or CI schedules), and `worker-once` does not yet expose Phase 4 governance flags (`--governance-config`, `--telemetry-db`, `--audit-db`) directly.
- **Benchmark Suite Uses Simulated Token/Capability Models:** `batuta benchmark` evaluates candidate N-tier routing profiles deterministically against `config/benchmarks.yaml` (`min_capable_rank` and `simulated_tokens_per_attempt`) for fast, zero-cost routing optimization rather than replaying live LLM API calls.

## 6. External Tool Dependencies for Live Runs
- **GitHub CLI Required for Live PRs/Issues:** Live draft PR creation (`DraftPRPublisher`) and issue publishing (`GitHubIssueSync.publish_finding_issue`) shell out to the `gh` CLI and assume `gh auth login` has been completed on the host.
- **No Auto-Merge:** By design, Batuta only opens **draft** Pull Requests. Merging remains a human responsibility governed by repository branch protection rules.
