# Repository Quirks & Gotchas

- **Sandbox Isolation (`src/batuta/sandbox/manager.py`):** Never pass raw provider API keys (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`) into container environments; route through the local Model Gateway proxy.
- **Verification Gate Order (`src/batuta/verification/gate_runner.py`):** `GITLEAKS_SECRETS` failures must immediately escalate to HITL without attempting automated code repair retries.
