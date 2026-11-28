# Current Limitations & Known Constraints (`v2.2.0`)

Batuta `v2.2.0` builds on `v2.1.0` with full untruncated diff policy enforcement & `diff_sha256` attestation, universal `safe_host_git_cmd` isolation, multi-arch (`amd64`/`arm64`) SHA-256 verified & pinned `Dockerfile.sandbox`, per-IP `429` auth rate limiting, `HttpOnly` cookie PWA sessions + logout + SSE status & SW `/sse` bypass, scanner/triage telemetry & daily spend breakers, async batched OTLP/Langfuse/JSONL exporters, target-aware monorepo + `pnpm`/`yarn`/`bun` toolchain detection, CRLF/fuzzy matching & 2-attempt self-repair in `NativePatchWorkerAdapter`, prioritized context budgeting + bounded large-repo `file_finder`, polyglot post-merge curator indexing, LRU-bounded `SqliteCheckpointSaver` + `batuta gc` retention, parallel multi-ticket worker pools (`--concurrency`, default `min(N/2, 4)`) with exponential backoff retries, centralized stderr logging & live fix progress, upgraded `batuta doctor` (`SELECT 1`, configured image, multi-VCS), and a live `postgres:16` CI integration suite.

Teams adopting Batuta in production should still keep the following remaining constraints in mind:

---

## 1. Platform & Sandbox Runtime Constraints
- **Windows Native Sandbox Limitations:**
  - `asyncio.start_unix_server` is unavailable on native Windows; `ModelGatewayProxy` automatically falls back to loopback TCP (`127.0.0.1:<port>`).
  - Hardened Linux container isolation (`--runtime=runsc`, Unix Domain Socket bind mounts, `arapuca_vm`, `arapuca_process`) requires **Linux or WSL2**. On native Windows or minimal environments without `aider`, `coding_worker: auto` automatically falls back to `native_patch`.
- **gVisor Fallback Behavior:** When `gvisor_enabled: true` is set in `config/sandbox.yaml` on a host without `runsc` installed, the Docker driver logs a warning and falls back to the host's default OCI runtime (`runc`/`crun`). Operators running untrusted third-party repositories should verify `runsc` or `arapuca_vm` is installed rather than relying on fallback.
- **WSL2 `mypy` Performance:** Running `mypy` against a `.venv` mounted over `/mnt/c` (9p) can stall while indexing `site-packages`. Use `mypy --no-site-packages --cache-dir=/tmp/mypy_cache src/batuta/` in WSL2 environments.

## 2. Remote Control Server & Enterprise Identity
- **Plaintext HTTP Only (Bring Your Own TLS):** `BatutaControlHttpServer` (`batuta serve`) is a lightweight, DoS-bounded `asyncio` HTTP/1.1 + SSE server without built-in TLS termination. For remote or mobile access outside `127.0.0.1`, place it behind a TLS reverse proxy (Caddy, Nginx, Tailscale Serve, or Cloudflare Tunnel).
- **HMAC-SHA256 Signed Tokens vs. OIDC/SAML SSO:** `batuta token issue` and `batuta token revoke` provide cryptographic RBAC, `kid` key rotation (`BATUTA_CONTROL_PREVIOUS_TOKEN`), `jti` revocation, and optional `HttpOnly; SameSite=Strict` cookie sessions (`/api/v1/auth/session`), while full OIDC/SAML enterprise IdP federation is left to an upstream authenticating proxy.

## 3. Static Analysis Depth Without External CLI Scanners
- **Offline Polyglot Pattern Rules vs. Full Semantic SAST:** When `batuta scan` runs offline without `--enable-cli-scanners`, Python uses full `ast` parsing while TypeScript/JavaScript, Go, and Rust use lightweight regex sink detection. For deeper cross-function polyglot SAST, install `semgrep` and pass `--enable-cli-scanners` (which uses the bundled polyglot `semgrep-rules.yaml`).

## 4. VCS & Merge Governance
- **No Auto-Merge (By Design):** Batuta opens draft Pull/Merge Requests by default via native GitHub/GitLab/Forgejo REST APIs or `gh` CLI. Final merge approval remains a human responsibility enforced by branch protection rules.
