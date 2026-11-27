# Current Limitations & Known Constraints (`v2.1.0`)

Batuta `v2.1.0` adds read-only `.git` sandbox isolation & neutralized host Git commands, pluggable coding workers (`auto` / `aider` / `native_patch` / `custom_cli` + entry-point plugins), end-to-end `AsyncPostgresSaver` & `psycopg_pool` pooling, worker heartbeat lease recovery, `PostgresKnowledgeStore` + file-locked local merging, Postgres `LISTEN/NOTIFY` SSE fan-out, HTTP DoS bounds + CSP/cookie sessions + `jti` token revocation, polyglot SAST rules + `--since` diff scanning, configurable `LiteLLMEmbedder` + optional `pgvector`, concurrent peer review, GitLab/Forgejo inbound webhooks, and GitHub Actions CI.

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
