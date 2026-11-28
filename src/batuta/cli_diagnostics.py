import asyncio
import json
import os
import shutil
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from batuta.defaults import get_bundled_default_path, resolve_config_path
from batuta.gateway.model_registry import ModelRegistry
from batuta.governance.config import load_governance_config
from batuta.graph.sqlite_checkpointer import SqliteCheckpointSaver
from batuta.graph.workflow import create_checkpointer
from batuta.storage import (
    create_backlog_store,
    create_knowledge_store,
    create_telemetry_store,
)
from batuta.vcs.git_safe import safe_host_git_cmd


def run_init(repo_path: str | Path = ".", *, force: bool = False) -> dict[str, Any]:
    """Scaffolds .batuta/knowledge/ and .batuta/config/ inside a target repository."""
    repo = Path(repo_path).resolve()
    knowledge_dir = repo / ".batuta" / "knowledge"
    config_dir = repo / ".batuta" / "config"
    knowledge_dir.mkdir(parents=True, exist_ok=True)
    config_dir.mkdir(parents=True, exist_ok=True)

    created: list[str] = []
    skipped: list[str] = []

    knowledge_files: dict[str, str] = {
        "architecture_map.json": json.dumps({"entries": []}, indent=2) + "\n",
        "failure_lessons.json": json.dumps({"entries": []}, indent=2) + "\n",
        "quarantine.json": json.dumps({"quarantined_entries": []}, indent=2) + "\n",
        "quirks_and_gotchas.md": (
            "# Repository Quirks & Gotchas\n\n"
            "Document repository-specific build, test, or architectural invariants here.\n"
        ),
    }
    for fname, content in knowledge_files.items():
        dest = knowledge_dir / fname
        if dest.exists() and not force:
            skipped.append(dest.relative_to(repo).as_posix())
        else:
            dest.write_text(content, encoding="utf-8")
            created.append(dest.relative_to(repo).as_posix())

    for cfg_name in ("models.yaml", "sandbox.yaml", "governance.yaml"):
        dest = config_dir / cfg_name
        if dest.exists() and not force:
            skipped.append(dest.relative_to(repo).as_posix())
        else:
            src = get_bundled_default_path(cfg_name)
            shutil.copyfile(src, dest)
            created.append(dest.relative_to(repo).as_posix())

    gitignore = repo / ".gitignore"
    gitignore_entry = ".batuta/*.db*"
    gitignore_updated = False
    if gitignore.exists():
        existing = gitignore.read_text(encoding="utf-8")
        if gitignore_entry not in existing:
            sep = "" if existing.endswith("\n") or not existing else "\n"
            gitignore.write_text(f"{existing}{sep}{gitignore_entry}\n", encoding="utf-8")
            gitignore_updated = True
    else:
        gitignore.write_text(f"{gitignore_entry}\n", encoding="utf-8")
        gitignore_updated = True

    return {
        "event": "init_complete",
        "repo": str(repo),
        "created": created,
        "skipped": skipped,
        "gitignore_updated": gitignore_updated,
        "next_steps": [
            "batuta doctor",
            'batuta fix "Describe your task" --dry-run',
            "batuta status",
        ],
    }


def _tcp_probe(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def run_doctor(
    repo_path: str | Path = ".",
    *,
    models_config: str = "config/models.yaml",
    sandbox_config: str = "config/sandbox.yaml",
    checkpoints_db: str = ".batuta/checkpoints.db",
    postgres_dsn: str | None = None,
) -> dict[str, Any]:
    """Runs non-destructive pre-flight environment checks concurrently."""
    repo = Path(repo_path).resolve()
    probe_cache: dict[tuple[str, int], bool] = {}

    def _cached_tcp_probe(host: str, port: int) -> bool:
        key = (host, port)
        if key not in probe_cache:
            probe_cache[key] = _tcp_probe(host, port)
        return probe_cache[key]

    def _check_git() -> dict[str, str]:
        try:
            git_proc = subprocess.run(
                safe_host_git_cmd(repo, "rev-parse", "--is-inside-work-tree"),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return {
                "name": "git_repository",
                "status": "FAIL",
                "detail": f"Git check failed ({exc})",
                "fix": "Ensure git is installed and responsive",
            }
        if git_proc.returncode == 0 and git_proc.stdout.strip() == "true":
            try:
                status_proc = subprocess.run(
                    safe_host_git_cmd(repo, "status", "--porcelain"),
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                dirty = bool(status_proc.stdout.strip())
            except (subprocess.TimeoutExpired, OSError):
                dirty = False
            return {
                "name": "git_repository",
                "status": "WARN" if dirty else "PASS",
                "detail": "Git worktree detected (uncommitted changes present)"
                if dirty
                else "Clean git worktree detected",
                "fix": "git status" if dirty else "",
            }
        return {
            "name": "git_repository",
            "status": "FAIL",
            "detail": f"{repo} is not a git repository",
            "fix": f"git -C {repo} init -b main",
        }

    def _check_models() -> dict[str, str]:
        resolved_models = resolve_config_path(models_config, "models.yaml")
        try:
            registry = ModelRegistry(resolved_models)
            live_ranks: list[int] = []
            for tier in registry.config.tiers:
                candidates = [tier.primary, *tier.fallbacks]
                tier_ready = False
                for ep in candidates:
                    if ep.provider == "openai_compatible" and ep.base_url:
                        parsed = urlparse(ep.base_url)
                        host = parsed.hostname or "127.0.0.1"
                        port = parsed.port or (443 if parsed.scheme == "https" else 80)
                        if _cached_tcp_probe(host, port):
                            tier_ready = True
                            break
                    elif ep.api_key_env and os.environ.get(ep.api_key_env):
                        tier_ready = True
                        break
                if tier_ready:
                    live_ranks.append(tier.rank)
            return {
                "name": "model_gateway",
                "status": "PASS" if live_ranks else "WARN",
                "detail": f"Config: {resolved_models}; ready ranks: {live_ranks or 'none (dry-run only)'}",
                "fix": ""
                if live_ranks
                else "Export GEMINI_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY or start Ollama on localhost:11434",
            }
        except Exception as exc:
            return {
                "name": "model_gateway",
                "status": "FAIL",
                "detail": f"Failed to load models config ({resolved_models}): {exc}",
                "fix": "batuta init",
            }

    def _check_sandbox_and_worker() -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        resolved_sandbox = resolve_config_path(sandbox_config, "sandbox.yaml")
        sandbox_cfg: dict[str, Any] = {}
        try:
            sandbox_cfg = yaml.safe_load(resolved_sandbox.read_text(encoding="utf-8")) or {}
        except Exception:
            sandbox_cfg = {}
        docker_cfg = (sandbox_cfg.get("drivers") or {}).get("docker") or {}
        configured_image = str(docker_cfg.get("image") or "batuta-sandbox:latest")
        configured_profile = str(docker_cfg.get("profile") or "python")
        coding_worker_mode = str(sandbox_cfg.get("coding_worker") or "auto").strip().lower()

        docker_bin = shutil.which("docker")
        podman_bin = shutil.which("podman")
        container_bin = docker_bin or podman_bin
        container_name = "docker" if docker_bin else ("podman" if podman_bin else "")
        arapuca_bin = shutil.which("arapuca")
        docker_reachable = False
        if container_bin:
            try:
                info_proc = subprocess.run(
                    [container_name, "info", "--format", "{{.ServerVersion}}"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
            except (subprocess.TimeoutExpired, OSError):
                info_proc = None
            if info_proc is not None and info_proc.returncode == 0:
                docker_reachable = True
                try:
                    img_proc = subprocess.run(
                        [container_name, "image", "inspect", configured_image],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=False,
                    )
                    has_img = img_proc.returncode == 0
                except (subprocess.TimeoutExpired, OSError):
                    has_img = False
                engine_label = container_name.capitalize()
                out.append(
                    {
                        "name": "sandbox_runtime",
                        "status": "PASS" if has_img else "WARN",
                        "detail": f"{engine_label} daemon reachable ({info_proc.stdout.strip()}); "
                        f"{configured_image}={'present' if has_img else 'missing'}; config={resolved_sandbox}",
                        "fix": ""
                        if has_img
                        else f"batuta sandbox build --profile {configured_profile}",
                    }
                )
            else:
                out.append(
                    {
                        "name": "sandbox_runtime",
                        "status": "WARN",
                        "detail": f"{container_name.capitalize()} CLI found but daemon is not reachable (dry-run works)",
                        "fix": "Start Docker/Podman daemon",
                    }
                )
        elif arapuca_bin:
            out.append(
                {
                    "name": "sandbox_runtime",
                    "status": "PASS",
                    "detail": f"Arapuca binary found at {arapuca_bin}",
                    "fix": "",
                }
            )
        else:
            out.append(
                {
                    "name": "sandbox_runtime",
                    "status": "WARN",
                    "detail": "Neither docker nor arapuca found in PATH (dry-run mode available)",
                    "fix": "Install Docker/Podman or Arapuca for live sandbox execution",
                }
            )

        aider_bin = shutil.which("aider")
        if coding_worker_mode == "auto":
            active_desc = (
                "aider (Docker/PATH)"
                if (docker_reachable or aider_bin)
                else "native_patch (zero-CLI fallback)"
            )
            out.append(
                {
                    "name": "coding_worker",
                    "status": "PASS",
                    "detail": f"Mode=auto; resolved adapter: {active_desc}",
                    "fix": "",
                }
            )
        elif coding_worker_mode == "native_patch":
            out.append(
                {
                    "name": "coding_worker",
                    "status": "PASS",
                    "detail": "Mode=native_patch (built-in structured patcher ready)",
                    "fix": "",
                }
            )
        elif coding_worker_mode == "aider":
            aider_ready = docker_reachable or bool(aider_bin)
            out.append(
                {
                    "name": "coding_worker",
                    "status": "PASS" if aider_ready else "WARN",
                    "detail": "Mode=aider ready"
                    if aider_ready
                    else "Mode=aider configured but neither Docker daemon nor host aider CLI is available",
                    "fix": "" if aider_ready else "Install aider-chat or set coding_worker: auto",
                }
            )
        else:
            custom_cfg = sandbox_cfg.get("custom_worker_cli") or sandbox_cfg.get("custom_cli") or {}
            cmd_tpl = list(custom_cfg.get("command_template") or [])
            cli_bin = str(cmd_tpl[0]) if cmd_tpl else ""
            cli_ready = docker_reachable or bool(cli_bin and shutil.which(cli_bin))
            out.append(
                {
                    "name": "coding_worker",
                    "status": "PASS" if cli_ready else "WARN",
                    "detail": f"Mode={coding_worker_mode} ({cli_bin or 'plugin'})",
                    "fix": ""
                    if cli_ready
                    else f"Install {cli_bin or coding_worker_mode} or start Docker",
                }
            )
        return out

    def _check_vcs() -> dict[str, str]:
        ready_vcs: list[str] = []
        has_gh_env_token = bool(os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"))
        gh_bin = shutil.which("gh")
        if has_gh_env_token:
            ready_vcs.append("github")
        elif gh_bin:
            try:
                gh_auth = subprocess.run(
                    ["gh", "auth", "status"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if gh_auth.returncode == 0:
                    ready_vcs.append("github")
            except (subprocess.TimeoutExpired, OSError):
                pass

        if os.environ.get("GITLAB_TOKEN"):
            ready_vcs.append("gitlab")
        if os.environ.get("FORGEJO_TOKEN") or os.environ.get("GITEA_TOKEN"):
            ready_vcs.append("forgejo")

        if ready_vcs:
            return {
                "name": "vcs_provider",
                "status": "PASS",
                "detail": f"Ready VCS provider(s): {', '.join(ready_vcs)}",
                "fix": "",
            }
        return {
            "name": "vcs_provider",
            "status": "WARN",
            "detail": "No authenticated VCS provider detected (dry-run PR publishing still works)",
            "fix": "Run `gh auth login` or export GITHUB_TOKEN / GITLAB_TOKEN / FORGEJO_TOKEN",
        }

    def _check_storage() -> dict[str, str]:
        dsn = postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
        if dsn:
            try:
                import psycopg

                with psycopg.connect(dsn, connect_timeout=3) as pg_conn:
                    row = pg_conn.execute("SELECT 1").fetchone()
                    if not row:
                        raise RuntimeError("SELECT 1 returned no rows")
                return {
                    "name": "checkpointer_storage",
                    "status": "PASS",
                    "detail": "PostgreSQL checkpointer connectivity verified (SELECT 1 OK)",
                    "fix": "",
                }
            except ModuleNotFoundError:
                return {
                    "name": "checkpointer_storage",
                    "status": "FAIL",
                    "detail": "BATUTA_POSTGRES_DSN is set but PostgreSQL drivers are not installed",
                    "fix": 'pip install "batuta[postgres]"',
                }
            except Exception as exc:
                return {
                    "name": "checkpointer_storage",
                    "status": "FAIL",
                    "detail": f"PostgreSQL checkpointer connection failed: {exc}",
                    "fix": "Verify BATUTA_POSTGRES_DSN and PostgreSQL server reachability",
                }
        try:
            import sqlite3
            from contextlib import closing

            cp_path = Path(checkpoints_db)
            if not cp_path.is_absolute():
                cp_path = repo / cp_path
            if cp_path.exists():
                with closing(sqlite3.connect(str(cp_path), timeout=3.0)) as conn:
                    conn.execute("SELECT 1").fetchone()
            else:
                probe_dir = cp_path.parent
                while not probe_dir.exists() and probe_dir.parent != probe_dir:
                    probe_dir = probe_dir.parent
                if not os.access(probe_dir, os.W_OK):
                    raise PermissionError(f"Directory is not writable: {probe_dir}")
            return {
                "name": "checkpointer_storage",
                "status": "PASS",
                "detail": f"Local SQLite checkpointer writable at {cp_path}",
                "fix": "",
            }
        except Exception as exc:
            return {
                "name": "checkpointer_storage",
                "status": "FAIL",
                "detail": f"Cannot initialize SQLite checkpointer: {exc}",
                "fix": "Check directory permissions for .batuta/",
            }

    with ThreadPoolExecutor(max_workers=5) as pool:
        f_git = pool.submit(_check_git)
        f_models = pool.submit(_check_models)
        f_sandbox = pool.submit(_check_sandbox_and_worker)
        f_vcs = pool.submit(_check_vcs)
        f_storage = pool.submit(_check_storage)
        checks: list[dict[str, str]] = [
            f_git.result(),
            f_models.result(),
            *f_sandbox.result(),
            f_vcs.result(),
            f_storage.result(),
        ]

    overall = "PASS"
    if any(c["status"] == "FAIL" for c in checks):
        overall = "FAIL"
    elif any(c["status"] == "WARN" for c in checks):
        overall = "WARN"

    return {
        "event": "doctor_report",
        "repo": str(repo),
        "overall_status": overall,
        "checks": checks,
    }


def format_doctor_text(report: dict[str, Any]) -> str:
    lines = [f"Batuta Doctor ({report['repo']}) — Overall: {report['overall_status']}"]
    for chk in report["checks"]:
        lines.append(f"  [{chk['status']}] {chk['name']}: {chk['detail']}")
        if chk.get("fix"):
            lines.append(f"         Fix: {chk['fix']}")
    return "\n".join(lines)


def _extract_interrupts_from_tuple(tid: str, tup: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if tup is None:
        return found
    writes = getattr(tup, "pending_writes", None) or []
    for _, channel, val in writes:
        if channel == "__interrupt__" and val:
            intr_list = val if isinstance(val, (list, tuple)) else [val]
            for intr in intr_list:
                payload = getattr(intr, "value", intr)
                if isinstance(payload, dict) and "trigger_reason" in payload:
                    found.append(
                        {
                            "thread_id": tid,
                            "ticket_id": payload.get("ticket_id", ""),
                            "risk_level": payload.get("risk_level", "HIGH"),
                            "trigger_reason": payload.get("trigger_reason", ""),
                            "resume_command": (
                                f"batuta resume --thread-id {tid} "
                                f"--decision APPROVE --reviewer <you>"
                            ),
                        }
                    )
    return found


async def _acollect_postgres_pending_interrupts(dsn: str) -> list[dict[str, Any]]:
    pending: list[dict[str, Any]] = []
    seen_threads: set[str] = set()
    async with create_checkpointer(postgres_dsn=dsn, sqlite_path=None) as saver:
        if not hasattr(saver, "alist"):
            return pending
        async for tup in saver.alist(None):
            cfg = getattr(tup, "config", None) or {}
            tid = str((cfg.get("configurable") or {}).get("thread_id") or "")
            if not tid or tid in seen_threads:
                continue
            seen_threads.add(tid)
            latest = await saver.aget_tuple({"configurable": {"thread_id": tid}})
            pending.extend(_extract_interrupts_from_tuple(tid, latest))
    return pending


def _collect_postgres_pending_interrupts(dsn: str) -> list[dict[str, Any]]:
    try:
        return asyncio.run(_acollect_postgres_pending_interrupts(dsn))
    except Exception:
        return []


def run_status(
    repo_path: str | Path = ".",
    *,
    backlog_db: str = ".batuta/backlog.db",
    telemetry_db: str = ".batuta/telemetry.db",
    checkpoints_db: str = ".batuta/checkpoints.db",
    knowledge_dir: str = ".batuta/knowledge",
    governance_config: str = "config/governance.yaml",
    postgres_dsn: str | None = None,
) -> dict[str, Any]:
    """Builds a unified operator status snapshot across checkpoints, backlog, telemetry & memory."""
    repo = Path(repo_path).resolve()

    def _rel(p: str) -> Path:
        path = Path(p)
        return path if path.is_absolute() else repo / path

    gov_cfg = load_governance_config(governance_config)

    # Backlog
    b_path = _rel(backlog_db)
    effective_dsn = postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
    use_pg = bool(effective_dsn)
    tickets = (
        create_backlog_store(b_path, postgres_dsn=effective_dsn).list_tickets(limit=50)
        if (use_pg or b_path.exists())
        else []
    )
    track_a = [t for t in tickets if t.track == "TRACK_A_FEATURE"]
    track_b = [t for t in tickets if t.track == "TRACK_B_BUG"]
    queued = [t for t in tickets if t.status in ("QUEUED", "PAUSED_PREEMPTED", "IN_PROGRESS")]

    # Pending HITL threads from Postgres or SQLite checkpoints
    cp_path = _rel(checkpoints_db)
    pending_interrupts: list[dict[str, Any]] = []
    if use_pg and effective_dsn:
        pending_interrupts.extend(_collect_postgres_pending_interrupts(effective_dsn))
    elif cp_path.exists():
        saver = SqliteCheckpointSaver(cp_path)
        for tid in saver.list_thread_ids():
            tup = saver.get_tuple({"configurable": {"thread_id": tid}})
            pending_interrupts.extend(_extract_interrupts_from_tuple(tid, tup))

    # Telemetry
    t_path = _rel(telemetry_db)
    metrics = (
        create_telemetry_store(t_path, postgres_dsn=effective_dsn)
        .get_dashboard_metrics()
        .model_dump()
        if (use_pg or t_path.exists())
        else {
            "total_tickets_tracked": 0,
            "total_tokens": 0,
            "total_cost_usd": 0.0,
            "daily_cost_usd": 0.0,
            "estimated_tokens_saved_by_hydration": 0,
        }
    )

    # Knowledge store
    k_path = _rel(knowledge_dir)
    if use_pg or k_path.exists():
        kstore = create_knowledge_store(k_path, postgres_dsn=effective_dsn)
        k_counts = {
            "active": sum(1 for e in kstore.entries.values() if e.state == "ACTIVE"),
            "suspect": sum(1 for e in kstore.entries.values() if e.state == "SUSPECT"),
            "quarantined": len(kstore.quarantined),
        }
    else:
        k_counts = {"active": 0, "suspect": 0, "quarantined": 0}

    return {
        "event": "status_report",
        "repo": str(repo),
        "pending_interrupts": pending_interrupts,
        "backlog": {
            "track_a_count": len(track_a),
            "track_b_count": len(track_b),
            "top_items": [
                {
                    "ticket_id": t.ticket_id,
                    "track": t.track,
                    "priority_score": t.priority_score,
                    "status": t.status,
                    "title": t.title,
                }
                for t in queued[:5]
            ],
        },
        "telemetry": {
            "total_tickets_tracked": metrics.get("total_tickets_tracked", 0),
            "total_tokens": metrics.get("total_tokens", 0),
            "daily_cost_usd": metrics.get("daily_cost_usd", 0.0),
            "max_daily_cost_usd": gov_cfg.circuit_breakers.max_daily_cost_usd,
            "estimated_tokens_saved_by_hydration": metrics.get(
                "estimated_tokens_saved_by_hydration", 0
            ),
        },
        "knowledge": k_counts,
    }


def format_status_text(report: dict[str, Any]) -> str:
    lines = [f"Batuta Status ({report['repo']})"]
    interrupts = report["pending_interrupts"]
    lines.append(f"\nPending HITL Interrupts ({len(interrupts)}):")
    if not interrupts:
        lines.append("  None")
    else:
        for item in interrupts:
            lines.append(
                f"  - [{item['risk_level']}] {item['thread_id']}: {item['trigger_reason']}"
            )
            lines.append(f"    Resume: {item['resume_command']}")

    bl = report["backlog"]
    lines.append(
        f"\nBacklog Queue (Track A: {bl['track_a_count']}, Track B: {bl['track_b_count']}):"
    )
    if not bl["top_items"]:
        lines.append("  Queue empty")
    else:
        for t in bl["top_items"]:
            lines.append(
                f"  - [{t['track']}] P{t['priority_score']} ({t['status']}) {t['ticket_id']}: {t['title']}"
            )

    tel = report["telemetry"]
    lines.append(
        f"\nTelemetry & Budget: {tel['total_tokens']} tokens | "
        f"${tel['daily_cost_usd']:.4f} / ${tel['max_daily_cost_usd']:.2f} daily | "
        f"{tel['estimated_tokens_saved_by_hydration']} tokens saved by hydration"
    )
    kn = report["knowledge"]
    lines.append(
        f"Knowledge Store: ACTIVE={kn['active']} | SUSPECT={kn['suspect']} | QUARANTINED={kn['quarantined']}"
    )
    return "\n".join(lines)
