# Current Limitations & Known Constraints (`v2.0.0`)

Batuta `v2.0.0` delivers a unified, de-phased architecture with zero-setup cross-process SQLite checkpointing, multi-host PostgreSQL `FOR UPDATE SKIP LOCKED` backends, continuous workers, RBAC-enforced HMAC-SHA256 signed reviewer tokens, native GitHub/GitLab/Forgejo REST publishing, polyglot toolchains & symbol hashing, live SSE streaming, bundled sandbox Dockerfile builds, and `batuta init/doctor/fix/status`.

Before adopting Batuta in production, teams should still be aware of the following remaining `v2.0.0` constraints:

---

## 1. Static Analysis & Scanner Language Scope
- **Built-In Offline AST Scanner Is Python-Focused:** While `v2.0.0` supports auto-detected polyglot build/lint/test toolchains (`Cargo.toml`, `go.mod`, `package.json`/`tsconfig.json`, `pyproject.toml`), polyglot symbol hashing (`.ts/.tsx/.js/.jsx/.rs/.go`), and multi-toolchain container profiles (`batuta sandbox build --profile polyglot`), the built-in offline `batuta scan` AST rules (`AST-SEC-*`, `AST-BUG-*`, `AST-PERF-*`, `AST-DEBT-*`) and bundled `semgrep-rules.yaml` (10 OWASP/CWE rules) currently target **Python** source files. Teams scanning non-Python repos should add language-specific Semgrep rules to `docker/semgrep-rules.yaml` and rebuild their sandbox image.

## 2. Sandbox & Platform Constraints
- **Windows Native Sandbox Limitations:**
  - `asyncio.start_unix_server` is unavailable on Windows; `ModelGatewayProxy` automatically falls back to loopback TCP (`127.0.0.1:<port>`).
  - Hardened Linux container isolation (`--runtime=runsc`, Unix Domain Socket bind mounts, `arapuca_vm`, `arapuca_process`) requires **Linux or WSL2**.
- **gVisor Fallback Behavior:** When `gvisor_enabled: true` is set in `config/sandbox.yaml` on a host without `runsc` installed, the Docker driver logs a warning and falls back to the host's default OCI runtime (`runc`/`crun`). Operators running untrusted third-party repositories should verify `runsc` or `arapuca_vm` is installed rather than relying on fallback.
- **WSL2 `mypy` Performance:** Running `mypy` against a `.venv` mounted over `/mnt/c` (9p) can stall while indexing `site-packages`. Use `mypy --no-site-packages --cache-dir=/tmp/mypy_cache src/batuta/` in WSL2 environments.

## 3. Remote Control Server & Security
- **Plaintext HTTP Only (Bring Your Own TLS):** `BatutaControlHttpServer` (`batuta serve`) is a lightweight `asyncio` HTTP/1.1 + SSE server without built-in TLS termination. For remote or mobile access outside `127.0.0.1`, you **must** place it behind a TLS reverse proxy (Caddy, Nginx, Tailscale Serve, or Cloudflare Tunnel).
- **HMAC-SHA256 Signed Reviewer Tokens vs. Full OIDC/SSO:** `batuta token issue` binds `reviewer_identity` cryptographically to short-lived `btk.*` HMAC-SHA256 tokens (preventing identity spoofing when `require_signed_reviewer_tokens: true`), but enterprise OIDC/SAML SSO federation and external token revocation lists are not yet built in.
- **Local Single-Node SSE Pub/Sub:** The live `/sse` event bus broadcasts in-process events on the active `batuta serve` instance; multi-replica `batuta serve` deployments behind a load balancer do not yet replicate SSE events across replicas (e.g., via Postgres `LISTEN/NOTIFY`).

## 4. VCS & Merge Governance
- **No Auto-Merge (By Design):** Batuta opens draft Pull/Merge Requests by default (with `draft=False` supported programmatically) via native GitHub/GitLab/Forgejo REST APIs or `gh` CLI. Final merge approval remains a human responsibility protected by repository branch protection rules.
