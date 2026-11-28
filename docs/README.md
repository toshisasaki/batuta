# Batuta Documentation

Welcome to the complete documentation for **Batuta (`v2.3.0`)** — the Autonomous Multi-Agent Software Engineering Platform.

## Documentation Map

| Document | Audience | What You Will Learn |
| :--- | :--- | :--- |
| [**Quick Guide (HTML Landing Page)**](quick-guide.html) | New users & evaluators | Fast, visual overview of how Batuta works, how to install it, run your first workflow, and customize configs |
| [**Installation & Deployment Guide**](deployment.md) | Developers & DevOps engineers | 60-second local install (`uv`/`pipx`/`bootstrap.sh`/`install.ps1`), `batuta setup`, localhost `--open`, Docker Compose + PostgreSQL 16 + Caddy HTTPS, Podman, and `systemd` |
| [**Architecture, Execution Flow & Threat Model**](architecture.md) | Architects, security & platform engineers | Vision & goals, 6-plane architecture, technology stack, Mermaid execution/sequence/dataflow diagrams, and STRIDE threat model |
| [**Complete User Guide**](user-guide.md) | Developers & operators | Step-by-step installation, sandbox image build, provider setup, running/resuming tasks, autonomous scanning, MCP & Mobile PWA setup, and troubleshooting |
| [**Configuration Reference**](configuration.md) | Platform & DevOps engineers | Exhaustive schema tables for `models.yaml`, `sandbox.yaml`, `governance.yaml`, `benchmarks.yaml`, task JSON, env vars, SQLite/Postgres storage, and HTTP/MCP endpoints |
| [**Current Limitations**](limitations.md) | Decision makers & adopters | Candid list of `v2.3.0` constraints (TLS proxy, Python-focused AST scanner/SAST rules, Windows/WSL2 notes) and practical workarounds |
| [**CLI Manpage (`batuta(1)`)**](man/batuta.1) | Terminal & CLI power users | Standard UNIX manual page for the `batuta` binary (`man docs/man/batuta.1`) |

## Viewing the Manpage Locally

On Linux, macOS, or WSL2:

```bash
man docs/man/batuta.1
# Or with GNU man:
man -l docs/man/batuta.1
```

## Opening the HTML Quick Guide

Open `docs/quick-guide.html` directly in any web browser — it is completely self-contained with zero external build dependencies.
