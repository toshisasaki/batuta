from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlparse

from batuta.cli_style import dim, heading, status_badge
from batuta.defaults import get_bundled_default_path, resolve_config_path
from batuta.env_loader import write_dotenv_file
from batuta.vcs.git_safe import safe_host_git_cmd

if TYPE_CHECKING:
    from batuta.sandbox.profiles import SandboxProfile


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
    gitignore_entries = (".batuta/*.db*", ".batuta/.env", ".batuta/logs/", ".batuta/artifacts/")
    gitignore_updated = False
    existing_lines = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    missing_entries = [entry for entry in gitignore_entries if entry not in existing_lines]
    if missing_entries:
        sep = "" if (not existing_lines or existing_lines.endswith("\n")) else "\n"
        addition = "\n".join(missing_entries) + "\n"
        gitignore.write_text(f"{existing_lines}{sep}{addition}", encoding="utf-8")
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
            "batuta serve --with-worker --open",
        ],
    }


def _build_models_preset(preset: str) -> dict[str, Any]:
    """Builds a valid models.yaml structure tailored to a single provider or hybrid preset."""
    if preset == "local-agy":
        from batuta.gateway.agy_runner import AgyRuntimeConfig, build_local_agy_tiers

        agy_tiers = build_local_agy_tiers()
        max_rank = len(agy_tiers)
        return {
            "escalation_policy": {
                "max_rank": max_rank,
                "step_up_on_failure": True,
                "request_timeout_seconds": 180,
            },
            "tiers": agy_tiers,
            "agent_overrides": {
                "security_auditor": {"min_rank": 3, "max_rank": max_rank},
                "implementer_coder": {"min_rank": 2, "max_rank": max_rank},
                "lead_architect": {"min_rank": 3, "max_rank": max_rank},
                "qa_strategist": {"min_rank": 3, "max_rank": max_rank},
                "triage_router": {"min_rank": 1, "max_rank": max_rank},
                "scanner_analyzer": {"min_rank": 1, "max_rank": max_rank},
                "knowledge_curator": {"min_rank": 1, "max_rank": max_rank},
            },
            "embeddings": {
                "provider": "hash",
                "model": "text-embedding-3-small",
                "dimensions": 256,
            },
            "agy": AgyRuntimeConfig().model_dump(),
        }

    presets: dict[str, list[dict[str, Any]]] = {
        "local-ollama": [
            {
                "rank": 1,
                "primary": {
                    "provider": "openai_compatible",
                    "model": "qwen2.5-coder:7b",
                    "base_url": "http://localhost:11434/v1",
                },
                "fallbacks": [],
            },
            {
                "rank": 2,
                "primary": {
                    "provider": "openai_compatible",
                    "model": "qwen2.5-coder:14b",
                    "base_url": "http://localhost:11434/v1",
                },
                "fallbacks": [
                    {
                        "provider": "openai_compatible",
                        "model": "qwen2.5-coder:7b",
                        "base_url": "http://localhost:11434/v1",
                    }
                ],
            },
            {
                "rank": 3,
                "primary": {
                    "provider": "openai_compatible",
                    "model": "qwen2.5-coder:32b",
                    "base_url": "http://localhost:11434/v1",
                },
                "fallbacks": [
                    {
                        "provider": "openai_compatible",
                        "model": "qwen2.5-coder:14b",
                        "base_url": "http://localhost:11434/v1",
                    }
                ],
            },
        ],
        "gemini": [
            {
                "rank": 1,
                "primary": {
                    "provider": "google",
                    "model": "gemini-2.5-flash-lite",
                    "api_key_env": "GEMINI_API_KEY",
                },
                "fallbacks": [],
            },
            {
                "rank": 2,
                "primary": {
                    "provider": "google",
                    "model": "gemini-2.5-flash",
                    "api_key_env": "GEMINI_API_KEY",
                },
                "fallbacks": [],
            },
            {
                "rank": 3,
                "primary": {
                    "provider": "google",
                    "model": "gemini-2.5-pro",
                    "api_key_env": "GEMINI_API_KEY",
                },
                "fallbacks": [
                    {
                        "provider": "google",
                        "model": "gemini-2.5-flash",
                        "api_key_env": "GEMINI_API_KEY",
                    }
                ],
            },
        ],
        "openai": [
            {
                "rank": 1,
                "primary": {
                    "provider": "openai",
                    "model": "gpt-4o-mini",
                    "api_key_env": "OPENAI_API_KEY",
                },
                "fallbacks": [],
            },
            {
                "rank": 2,
                "primary": {
                    "provider": "openai",
                    "model": "gpt-4o",
                    "api_key_env": "OPENAI_API_KEY",
                },
                "fallbacks": [],
            },
            {
                "rank": 3,
                "primary": {
                    "provider": "openai",
                    "model": "o3-mini",
                    "api_key_env": "OPENAI_API_KEY",
                },
                "fallbacks": [
                    {
                        "provider": "openai",
                        "model": "gpt-4o",
                        "api_key_env": "OPENAI_API_KEY",
                    }
                ],
            },
        ],
        "anthropic": [
            {
                "rank": 1,
                "primary": {
                    "provider": "anthropic",
                    "model": "claude-3-5-haiku-20241022",
                    "api_key_env": "ANTHROPIC_API_KEY",
                },
                "fallbacks": [],
            },
            {
                "rank": 2,
                "primary": {
                    "provider": "anthropic",
                    "model": "claude-3-5-sonnet-20241022",
                    "api_key_env": "ANTHROPIC_API_KEY",
                },
                "fallbacks": [],
            },
            {
                "rank": 3,
                "primary": {
                    "provider": "anthropic",
                    "model": "claude-3-7-sonnet-20250219",
                    "api_key_env": "ANTHROPIC_API_KEY",
                },
                "fallbacks": [
                    {
                        "provider": "anthropic",
                        "model": "claude-3-5-sonnet-20241022",
                        "api_key_env": "ANTHROPIC_API_KEY",
                    }
                ],
            },
        ],
        "deepseek": [
            {
                "rank": 1,
                "primary": {
                    "provider": "deepseek",
                    "model": "deepseek-chat",
                    "api_key_env": "DEEPSEEK_API_KEY",
                },
                "fallbacks": [],
            },
            {
                "rank": 2,
                "primary": {
                    "provider": "deepseek",
                    "model": "deepseek-chat",
                    "api_key_env": "DEEPSEEK_API_KEY",
                },
                "fallbacks": [],
            },
            {
                "rank": 3,
                "primary": {
                    "provider": "deepseek",
                    "model": "deepseek-reasoner",
                    "api_key_env": "DEEPSEEK_API_KEY",
                },
                "fallbacks": [
                    {
                        "provider": "deepseek",
                        "model": "deepseek-chat",
                        "api_key_env": "DEEPSEEK_API_KEY",
                    }
                ],
            },
        ],
    }
    tiers = presets[preset]
    max_rank = len(tiers)
    return {
        "escalation_policy": {
            "max_rank": max_rank,
            "step_up_on_failure": True,
            "request_timeout_seconds": 300,
        },
        "tiers": tiers,
        "agent_overrides": {
            "security_auditor": {"min_rank": max_rank, "max_rank": max_rank},
            "implementer_coder": {"min_rank": min(2, max_rank), "max_rank": max_rank},
            "lead_architect": {"min_rank": max_rank, "max_rank": max_rank},
            "qa_strategist": {"min_rank": max_rank, "max_rank": max_rank},
            "triage_router": {"min_rank": 1, "max_rank": max_rank},
            "scanner_analyzer": {"min_rank": 1, "max_rank": max_rank},
            "knowledge_curator": {"min_rank": 1, "max_rank": max_rank},
        },
        "embeddings": {
            "provider": "hash",
            "model": "text-embedding-3-small",
            "dimensions": 256,
        },
    }


def _detect_default_profile(repo: Path) -> SandboxProfile:
    from batuta.verification.project_detector import detect_project_toolchain

    detected = detect_project_toolchain(repo)
    lang = str(detected.get("language") or "python").lower()
    mapping: dict[str, SandboxProfile] = {
        "python": "python",
        "node": "node",
        "typescript": "node",
        "javascript": "node",
        "rust": "rust",
        "go": "go",
    }
    return mapping.get(lang, "python")


def _detect_recommended_preset() -> str:
    cloud_keys = {
        "gemini": bool(os.environ.get("GEMINI_API_KEY")),
        "openai": bool(os.environ.get("OPENAI_API_KEY")),
        "anthropic": bool(os.environ.get("ANTHROPIC_API_KEY")),
        "deepseek": bool(os.environ.get("DEEPSEEK_API_KEY")),
    }
    active = [name for name, present in cloud_keys.items() if present]
    if len(active) == 1:
        return active[0]
    if not active and _tcp_probe("127.0.0.1", 11434, timeout=0.25):
        return "local-ollama"
    if not active and shutil.which("agy"):
        return "local-agy"
    return "hybrid"


def run_interactive_init(
    repo_path: str | Path = ".",
    *,
    force: bool = False,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Guided interactive setup wizard tailoring .batuta/config/ and .batuta/.env."""
    import yaml

    from batuta.sandbox.profiles import default_image_tag_for_profile

    repo = Path(repo_path).resolve()
    base = run_init(repo, force=force)
    config_dir = repo / ".batuta" / "config"

    recommended_preset = _detect_recommended_preset()
    recommended_profile = _detect_default_profile(repo)
    container_engine = (
        "docker"
        if shutil.which("docker")
        else ("podman" if shutil.which("podman") else "none (native_patch fallback)")
    )

    output_fn(f"\nBatuta Interactive Setup ({repo})")
    output_fn(f"  Detected container runtime : {container_engine}")
    output_fn(f"  Detected project profile   : {recommended_profile}")
    output_fn(f"  Recommended model preset   : {recommended_preset}\n")

    preset_choices = (
        "hybrid",
        "gemini",
        "openai",
        "anthropic",
        "deepseek",
        "local-ollama",
        "local-agy",
    )
    raw_preset = (
        input_fn(
            f"1) Model provider preset [{'/'.join(preset_choices)}] (default: {recommended_preset}): "
        )
        .strip()
        .lower()
    )
    preset = raw_preset if raw_preset in preset_choices else recommended_preset
    if preset != "hybrid":
        models_dest = config_dir / "models.yaml"
        models_dest.write_text(
            yaml.safe_dump(_build_models_preset(preset), sort_keys=False),
            encoding="utf-8",
        )

    profile_choices: tuple[SandboxProfile, ...] = ("python", "node", "rust", "go", "polyglot")
    raw_profile = (
        input_fn(
            f"2) Sandbox toolchain profile [{'/'.join(profile_choices)}] (default: {recommended_profile}): "
        )
        .strip()
        .lower()
    )
    selected_profile: SandboxProfile = (
        raw_profile  # type: ignore[assignment]
        if raw_profile in profile_choices
        else recommended_profile
    )
    sb_dest = config_dir / "sandbox.yaml"
    if sb_dest.is_file():
        sb_cfg = yaml.safe_load(sb_dest.read_text(encoding="utf-8")) or {}
        if preset == "local-agy":
            sb_cfg["coding_worker"] = "agy"
        drivers = sb_cfg.setdefault("drivers", {})
        docker_cfg = drivers.setdefault("docker", {})
        docker_cfg["profile"] = selected_profile
        docker_cfg["image"] = default_image_tag_for_profile(selected_profile)
        sb_dest.write_text(yaml.safe_dump(sb_cfg, sort_keys=False), encoding="utf-8")

    env_updates: dict[str, str] = {}
    key_env_by_preset = {
        "gemini": "GEMINI_API_KEY",
        "openai": "OPENAI_API_KEY",
        "anthropic": "ANTHROPIC_API_KEY",
        "deepseek": "DEEPSEEK_API_KEY",
    }
    needed_key = key_env_by_preset.get(preset)
    if needed_key and not os.environ.get(needed_key):
        supplied_key = input_fn(
            f"3) Paste {needed_key} to save in .batuta/.env (leave blank to skip): "
        ).strip()
        if supplied_key:
            env_updates[needed_key] = supplied_key
            os.environ[needed_key] = supplied_key

    raw_gen_tok = (
        input_fn("4) Generate a local BATUTA_CONTROL_TOKEN in .batuta/.env? [Y/n]: ")
        .strip()
        .lower()
    )
    if raw_gen_tok not in ("n", "no") and not os.environ.get("BATUTA_CONTROL_TOKEN"):
        gen_tok = secrets.token_urlsafe(24)
        env_updates["BATUTA_CONTROL_TOKEN"] = gen_tok
        os.environ["BATUTA_CONTROL_TOKEN"] = gen_tok

    dotenv_path: str | None = None
    if env_updates:
        written = write_dotenv_file(repo / ".batuta" / ".env", env_updates)
        dotenv_path = str(written)

    raw_doc = input_fn("5) Run `batuta doctor` pre-flight check now? [Y/n]: ").strip().lower()
    doctor_report: dict[str, Any] | None = None
    if raw_doc not in ("n", "no"):
        doctor_report = run_doctor(
            repo,
            models_config=str(config_dir / "models.yaml"),
            sandbox_config=str(config_dir / "sandbox.yaml"),
        )
        output_fn("\n" + format_doctor_text(doctor_report))

    base.update(
        {
            "interactive": True,
            "preset": preset,
            "sandbox_profile": selected_profile,
            "dotenv_path": dotenv_path,
            "doctor_overall_status": doctor_report["overall_status"] if doctor_report else None,
        }
    )
    return base


def _tcp_probe(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _truthy_env(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


def _load_registry_for_diagnostics(
    models_path: Path,
    *,
    use_local_agy: bool = False,
    agy_model: str | None = None,
    agy_permission_mode: str | None = None,
) -> Any:
    from batuta.gateway.agy_runner import AgyCliRunner, AgyPermissionMode
    from batuta.gateway.model_registry import ModelRegistry

    registry = ModelRegistry(models_path)
    effective_use_agy = bool(use_local_agy) or _truthy_env("BATUTA_USE_LOCAL_AGY")
    effective_model = agy_model or os.environ.get("BATUTA_AGY_MODEL") or None
    raw_perm = agy_permission_mode or os.environ.get("BATUTA_AGY_PERMISSION_MODE") or None
    effective_perm: AgyPermissionMode | None = None
    if raw_perm and str(raw_perm).strip().lower() in (
        "accept-edits",
        "auto",
        "dangerously-skip-permissions",
    ):
        effective_perm = cast(AgyPermissionMode, str(raw_perm).strip().lower())
    effective_bin = os.environ.get("BATUTA_AGY_BINARY") or None

    if effective_use_agy:
        registry.apply_local_agy_override(
            model=effective_model,
            permission_mode=effective_perm,
            binary=effective_bin,
        )
    elif effective_perm or effective_bin:
        if effective_perm:
            registry.config.agy.permission_mode = effective_perm
        if effective_bin:
            registry.config.agy.binary = effective_bin
        registry._agy_runner = AgyCliRunner(registry.config.agy)
    return registry


def run_doctor(
    repo_path: str | Path = ".",
    *,
    models_config: str = "config/models.yaml",
    sandbox_config: str = "config/sandbox.yaml",
    checkpoints_db: str = ".batuta/checkpoints.db",
    postgres_dsn: str | None = None,
    use_local_agy: bool = False,
    agy_model: str | None = None,
    agy_permission_mode: str | None = None,
    agy_coding_worker: str | None = None,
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
        from batuta.gateway.agy_runner import check_agy_health

        resolved_models = resolve_config_path(models_config, "models.yaml")
        try:
            registry = _load_registry_for_diagnostics(
                resolved_models,
                use_local_agy=use_local_agy,
                agy_model=agy_model,
                agy_permission_mode=agy_permission_mode,
            )
            live_ranks: list[int] = []
            agy_health_cache: dict[str, dict[str, Any]] = {}
            agy_fix_hint = ""
            for tier in registry.config.tiers:
                candidates = [tier.primary, *tier.fallbacks]
                tier_ready = False
                for ep in candidates:
                    if ep.provider == "agy_cli":
                        bin_name = ep.agy_binary or registry.agy_config.binary
                        health = agy_health_cache.get(bin_name)
                        if health is None:
                            health = check_agy_health(bin_name)
                            agy_health_cache[bin_name] = health
                        if health["ready"]:
                            tier_ready = True
                            break
                        agy_fix_hint = str(health.get("fix") or "")
                    elif ep.provider == "openai_compatible" and ep.base_url:
                        parsed = urlparse(ep.base_url)
                        host = parsed.hostname or "127.0.0.1"
                        port = parsed.port or (443 if parsed.scheme == "https" else 80)
                        if _cached_tcp_probe(host, port):
                            tier_ready = True
                            break
                    else:
                        key_env = ep.api_key_env or (
                            "DEEPSEEK_API_KEY" if ep.provider == "deepseek" else None
                        )
                        if key_env and os.environ.get(key_env):
                            tier_ready = True
                            break
                if tier_ready:
                    live_ranks.append(tier.rank)
            mode_note = " (local agy override)" if (use_local_agy or _truthy_env("BATUTA_USE_LOCAL_AGY")) else ""
            default_fix = (
                agy_fix_hint
                or "Export GEMINI_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY / DEEPSEEK_API_KEY, start Ollama on localhost:11434, or pass --use-local-agy"
            )
            return {
                "name": "model_gateway",
                "status": "PASS" if live_ranks else "WARN",
                "detail": f"Config: {resolved_models}{mode_note}; ready ranks: {live_ranks or 'none (dry-run only)'}",
                "fix": "" if live_ranks else default_fix,
            }
        except Exception as exc:
            return {
                "name": "model_gateway",
                "status": "FAIL",
                "detail": f"Failed to load models config ({resolved_models}): {exc}",
                "fix": "batuta init",
            }

    def _check_sandbox_and_worker() -> list[dict[str, str]]:
        import yaml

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
        resolved_models = resolve_config_path(models_config, "models.yaml")
        models_use_agy = bool(use_local_agy) or _truthy_env("BATUTA_USE_LOCAL_AGY")
        agy_binary = os.environ.get("BATUTA_AGY_BINARY") or "agy"
        agy_perm = agy_permission_mode or os.environ.get("BATUTA_AGY_PERMISSION_MODE") or "accept-edits"
        try:
            diag_reg = _load_registry_for_diagnostics(
                resolved_models,
                use_local_agy=use_local_agy,
                agy_model=agy_model,
                agy_permission_mode=agy_permission_mode,
            )
            models_use_agy = models_use_agy or diag_reg.has_agy_cli
            agy_binary = diag_reg.agy_config.binary
            agy_perm = diag_reg.agy_config.permission_mode
        except Exception:
            pass

        effective_worker_mode = (
            (agy_coding_worker or os.environ.get("BATUTA_AGY_CODING_MODE") or coding_worker_mode)
            .strip()
            .lower()
        )
        agy_bin_path = shutil.which(agy_binary)

        if models_use_agy and effective_worker_mode not in ("auto", "agy", "acp"):
            out.append(
                {
                    "name": "coding_worker",
                    "status": "FAIL",
                    "detail": (
                        f"Mode={effective_worker_mode} is incompatible with local agy_cli "
                        "(Antigravity Terms of Use Section 6(b) prohibits using agy as a raw "
                        "inference backend for external coding loops)"
                    ),
                    "fix": "Set coding_worker: agy, acp, or auto in sandbox.yaml and unset BATUTA_AGY_CODING_MODE",
                }
            )
        elif effective_worker_mode == "acp":
            from batuta.workers.acp_client import AcpConfig, is_agy_acp_command

            try:
                acp_cfg = AcpConfig(**(sandbox_cfg.get("acp") or {}))
            except Exception as exc:
                out.append(
                    {
                        "name": "coding_worker",
                        "status": "FAIL",
                        "detail": f"Mode=acp invalid configuration: {exc}",
                        "fix": "Fix the `acp:` section in sandbox.yaml (remove any forbidden agy flags)",
                    }
                )
            else:
                acp_bin = acp_cfg.command[0]
                acp_bin_path = shutil.which(acp_bin) or (acp_bin if Path(acp_bin).is_file() else None)
                uses_agy_acp = is_agy_acp_command(acp_cfg.command, agy_binary=agy_binary)
                if not acp_bin_path:
                    out.append(
                        {
                            "name": "coding_worker",
                            "status": "WARN",
                            "detail": f"Mode=acp; ACP binary '{acp_bin}' not found in PATH",
                            "fix": "Install Antigravity CLI (`agy`) and authenticate via `agy acp --login` or `agy`",
                        }
                    )
                elif acp_cfg.dangerously_skip_permissions or agy_perm == "dangerously-skip-permissions":
                    out.append(
                        {
                            "name": "coding_worker",
                            "status": "WARN",
                            "detail": (
                                f"Mode=acp; resolved adapter: acp ({acp_bin_path}, "
                                "dangerously_skip_permissions=True — use only in isolated VMs/containers)"
                            ),
                            "fix": "Set acp.dangerously_skip_permissions: false for standard workstations",
                        }
                    )
                else:
                    note = "single-user sequential ACP mode" if uses_agy_acp else "ACP stdio agent"
                    out.append(
                        {
                            "name": "coding_worker",
                            "status": "PASS",
                            "detail": (
                                f"Mode=acp; resolved adapter: acp ({acp_bin_path}, "
                                f"session_mode={acp_cfg.session_mode}, max_concurrent={acp_cfg.max_concurrent_calls}, {note})"
                            ),
                            "fix": "",
                        }
                    )
        elif effective_worker_mode == "agy" or (effective_worker_mode == "auto" and models_use_agy):
            if not agy_bin_path:
                out.append(
                    {
                        "name": "coding_worker",
                        "status": "WARN",
                        "detail": f"Mode={effective_worker_mode}; local `{agy_binary}` binary not found in PATH",
                        "fix": "Install Antigravity CLI (`agy`) or switch models.yaml to API/Ollama providers",
                    }
                )
            elif agy_perm == "dangerously-skip-permissions":
                out.append(
                    {
                        "name": "coding_worker",
                        "status": "WARN",
                        "detail": (
                            f"Mode={effective_worker_mode}; resolved adapter: agy ({agy_bin_path}, "
                            "permission_mode=dangerously-skip-permissions — use only in isolated VMs/containers)"
                        ),
                        "fix": "Use --agy-permission-mode accept-edits on standard workstations",
                    }
                )
            else:
                out.append(
                    {
                        "name": "coding_worker",
                        "status": "PASS",
                        "detail": (
                            f"Mode={effective_worker_mode}; resolved adapter: agy ({agy_bin_path}, "
                            f"permission_mode={agy_perm}, single-user local subagent mode)"
                        ),
                        "fix": "",
                    }
                )
        elif effective_worker_mode == "auto":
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
        elif effective_worker_mode == "native_patch":
            out.append(
                {
                    "name": "coding_worker",
                    "status": "PASS",
                    "detail": "Mode=native_patch (built-in structured patcher ready)",
                    "fix": "",
                }
            )
        elif effective_worker_mode == "aider":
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
                    "detail": f"Mode={effective_worker_mode} ({cli_bin or 'plugin'})",
                    "fix": ""
                    if cli_ready
                    else f"Install {cli_bin or effective_worker_mode} or start Docker",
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
    overall = status_badge(str(report["overall_status"]), brackets=False)
    title = heading(f"Batuta Doctor ({report['repo']})")
    lines = [f"{title} — Overall: {overall}"]
    for chk in report["checks"]:
        badge = status_badge(str(chk["status"]))
        lines.append(f"  {badge} {chk['name']}: {chk['detail']}")
        if chk.get("fix"):
            lines.append(f"         {dim('Fix:')} {chk['fix']}")
    return "\n".join(lines)


def _extract_interrupts_from_tuple(
    tid: str, tup: Any, *, include_details: bool = False
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if tup is None:
        return found
    checkpoint_obj = getattr(tup, "checkpoint", None) or {}
    channel_values = (
        checkpoint_obj.get("channel_values", {}) if isinstance(checkpoint_obj, dict) else {}
    )
    writes = getattr(tup, "pending_writes", None) or []
    for _, channel, val in writes:
        if channel == "__interrupt__" and val:
            intr_list = val if isinstance(val, (list, tuple)) else [val]
            for intr in intr_list:
                payload = getattr(intr, "value", intr)
                if isinstance(payload, dict) and "trigger_reason" in payload:
                    item: dict[str, Any] = {
                        "thread_id": tid,
                        "ticket_id": payload.get("ticket_id", ""),
                        "risk_level": payload.get("risk_level", "HIGH"),
                        "trigger_reason": payload.get("trigger_reason", ""),
                        "resume_command": (
                            f"batuta resume --thread-id {tid} --decision APPROVE --reviewer <you>"
                        ),
                    }
                    if include_details:
                        patch_res = channel_values.get("patch_result") or {}
                        latest_diff = str(
                            channel_values.get("latest_git_diff")
                            or (patch_res.get("git_diff") if isinstance(patch_res, dict) else "")
                            or ""
                        )
                        item["architectural_summary"] = str(
                            payload.get("architectural_summary") or ""
                        )
                        item["security_verdict_summary"] = str(
                            payload.get("security_verdict_summary") or ""
                        )
                        item["diff_stat_summary"] = str(payload.get("diff_stat_summary") or "")
                        item["latest_git_diff"] = latest_diff
                    found.append(item)
    return found


async def _acollect_postgres_pending_interrupts(
    dsn: str, *, include_details: bool = False
) -> list[dict[str, Any]]:
    from batuta.graph.workflow import create_checkpointer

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
            pending.extend(
                _extract_interrupts_from_tuple(tid, latest, include_details=include_details)
            )
    return pending


def _collect_postgres_pending_interrupts(
    dsn: str, *, include_details: bool = False
) -> list[dict[str, Any]]:
    import asyncio

    try:
        return asyncio.run(
            _acollect_postgres_pending_interrupts(dsn, include_details=include_details)
        )
    except Exception:
        return []


async def acollect_pending_interrupts_detailed(
    repo_path: str | Path = ".",
    *,
    checkpoints_db: str = ".batuta/checkpoints.db",
    postgres_dsn: str | None = None,
    thread_id: str | None = None,
) -> list[dict[str, Any]]:
    """Async version of collect_pending_interrupts_detailed safe inside running event loops."""
    repo = Path(repo_path).resolve()
    effective_dsn = postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
    pending: list[dict[str, Any]] = []
    if effective_dsn:
        pending.extend(
            await _acollect_postgres_pending_interrupts(effective_dsn, include_details=True)
        )
    else:
        cp_path = Path(checkpoints_db)
        if not cp_path.is_absolute():
            cp_path = repo / cp_path
        if cp_path.exists():
            from batuta.graph.sqlite_checkpointer import SqliteCheckpointSaver

            saver = SqliteCheckpointSaver(cp_path)
            for tid in saver.list_thread_ids():
                if thread_id and tid != thread_id:
                    continue
                tup = saver.get_tuple({"configurable": {"thread_id": tid}})
                pending.extend(_extract_interrupts_from_tuple(tid, tup, include_details=True))
    if thread_id:
        pending = [p for p in pending if p.get("thread_id") == thread_id]
    return pending


def collect_pending_interrupts_detailed(
    repo_path: str | Path = ".",
    *,
    checkpoints_db: str = ".batuta/checkpoints.db",
    postgres_dsn: str | None = None,
    thread_id: str | None = None,
) -> list[dict[str, Any]]:
    """Lists paused HITL interrupts with diff & summary metadata for interactive approval."""
    repo = Path(repo_path).resolve()
    effective_dsn = postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
    pending: list[dict[str, Any]] = []
    if effective_dsn:
        pending.extend(_collect_postgres_pending_interrupts(effective_dsn, include_details=True))
    else:
        cp_path = Path(checkpoints_db)
        if not cp_path.is_absolute():
            cp_path = repo / cp_path
        if cp_path.exists():
            from batuta.graph.sqlite_checkpointer import SqliteCheckpointSaver

            saver = SqliteCheckpointSaver(cp_path)
            for tid in saver.list_thread_ids():
                if thread_id and tid != thread_id:
                    continue
                tup = saver.get_tuple({"configurable": {"thread_id": tid}})
                pending.extend(_extract_interrupts_from_tuple(tid, tup, include_details=True))
    if thread_id:
        pending = [p for p in pending if p.get("thread_id") == thread_id]
    return pending


def detect_default_reviewer(repo_path: str | Path = ".") -> str:
    """Detects default reviewer identity from git config user.email or OS user."""
    repo = Path(repo_path).resolve()
    try:
        proc = subprocess.run(
            safe_host_git_cmd(repo, "config", "user.email"),
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (subprocess.TimeoutExpired, OSError):
        pass
    return (
        os.environ.get("BATUTA_REVIEWER")
        or os.environ.get("USER")
        or os.environ.get("USERNAME")
        or "reviewer"
    )


def _resolve_config_with_source(requested: str, default_name: str, repo: Path) -> tuple[Path, str]:
    explicit = Path(requested)
    if explicit.exists():
        return explicit.resolve(), "explicit"
    repo_rel = repo / requested
    if not explicit.is_absolute() and repo_rel.exists():
        return repo_rel.resolve(), "explicit"
    repo_local = repo / ".batuta" / "config" / default_name
    if repo_local.exists():
        return repo_local.resolve(), "repo (.batuta/config)"
    cwd_local = Path(".batuta") / "config" / default_name
    if cwd_local.exists():
        return cwd_local.resolve(), "repo (.batuta/config)"
    bundled = get_bundled_default_path(default_name)
    if bundled.exists():
        return bundled.resolve(), "bundled default"
    return explicit, "missing"


def run_config_show(
    repo_path: str | Path = ".",
    *,
    models_config: str = "config/models.yaml",
    sandbox_config: str = "config/sandbox.yaml",
    governance_config: str = "config/governance.yaml",
    benchmarks_config: str = "config/benchmarks.yaml",
    use_local_agy: bool = False,
    agy_model: str | None = None,
    agy_permission_mode: str | None = None,
    agy_coding_worker: str | None = None,
) -> dict[str, Any]:
    """Resolves active config file sources and summarizes runtime settings."""
    repo = Path(repo_path).resolve()
    files: dict[str, dict[str, str]] = {}
    resolved_paths: dict[str, Path] = {}
    for key, req, default_name in (
        ("models", models_config, "models.yaml"),
        ("sandbox", sandbox_config, "sandbox.yaml"),
        ("governance", governance_config, "governance.yaml"),
        ("benchmarks", benchmarks_config, "benchmarks.yaml"),
    ):
        rpath, src = _resolve_config_with_source(req, default_name, repo)
        resolved_paths[key] = rpath
        files[key] = {"path": str(rpath), "source": src}

    import yaml

    from batuta.governance.config import load_governance_config
    from batuta.sandbox.manager import resolve_container_runtime_binary

    registry = _load_registry_for_diagnostics(
        resolved_paths["models"],
        use_local_agy=use_local_agy,
        agy_model=agy_model,
        agy_permission_mode=agy_permission_mode,
    )

    def _fmt_ep(ep: Any) -> str:
        base = f"{ep.provider}/{ep.model}"
        return f"{base} [effort={ep.effort}]" if getattr(ep, "effort", None) else base

    tiers = [
        {
            "rank": t.rank,
            "primary": _fmt_ep(t.primary),
            "fallbacks": [_fmt_ep(f) for f in t.fallbacks],
        }
        for t in registry.config.tiers
    ]

    sb_raw = (
        yaml.safe_load(resolved_paths["sandbox"].read_text(encoding="utf-8")) or {}
        if resolved_paths["sandbox"].is_file()
        else {}
    )
    docker_cfg = (sb_raw.get("drivers") or {}).get("docker") or {}
    gov_cfg = load_governance_config(resolved_paths["governance"])
    effective_worker = (
        agy_coding_worker
        or os.environ.get("BATUTA_AGY_CODING_MODE")
        or sb_raw.get("coding_worker", "auto")
    )

    result: dict[str, Any] = {
        "event": "config_show",
        "repo": str(repo),
        "files": files,
        "models": {
            "max_rank": registry.max_rank,
            "step_up_on_failure": registry.config.escalation_policy.step_up_on_failure,
            "request_timeout_seconds": registry.config.escalation_policy.request_timeout_seconds,
            "local_agy_override": bool(use_local_agy or _truthy_env("BATUTA_USE_LOCAL_AGY")),
            "tiers": tiers,
        },
        "sandbox": {
            "default_driver": sb_raw.get("default_driver", "docker"),
            "coding_worker": effective_worker,
            "container_runtime": resolve_container_runtime_binary(),
            "docker_profile": docker_cfg.get("profile", "python"),
            "docker_image": docker_cfg.get("image", "batuta-sandbox:latest"),
            "gvisor_enabled": bool(sb_raw.get("gvisor_enabled", True)),
        },
        "governance": {
            "max_tokens_per_ticket": gov_cfg.circuit_breakers.max_tokens_per_ticket,
            "max_cost_usd_per_ticket": gov_cfg.circuit_breakers.max_cost_usd_per_ticket,
            "max_daily_cost_usd": gov_cfg.circuit_breakers.max_daily_cost_usd,
            "max_wall_time_seconds_per_ticket": gov_cfg.circuit_breakers.max_wall_time_seconds_per_ticket,
            "control_server_host": gov_cfg.control_server.host,
            "control_server_port": gov_cfg.control_server.port,
            "require_signed_reviewer_tokens": gov_cfg.control_server.require_signed_reviewer_tokens,
            "trust_proxy_headers": gov_cfg.control_server.trust_proxy_headers,
        },
    }
    if registry.has_agy_cli:
        result["agy"] = registry.agy_config.model_dump()
    if str(effective_worker).strip().lower() == "acp":
        from batuta.workers.acp_client import AcpConfig

        result["acp"] = AcpConfig(**(sb_raw.get("acp") or {})).model_dump()
    return result


def format_config_show_text(report: dict[str, Any]) -> str:
    lines = [heading(f"Batuta Active Configuration ({report['repo']})")]
    lines.append(f"\n{heading('Config Files:')}")
    for name, info in report["files"].items():
        lines.append(f"  {name:<11} [{info['source']}] {info['path']}")

    models = report["models"]
    override_note = ", local_agy_override=True" if models.get("local_agy_override") else ""
    lines.append(
        f"\n{heading('Model Gateway')} (max_rank={models['max_rank']}, "
        f"step_up={models['step_up_on_failure']}, timeout={models['request_timeout_seconds']}s"
        f"{override_note}):"
    )
    for tier in models["tiers"]:
        fb = f" (fallbacks: {', '.join(tier['fallbacks'])})" if tier["fallbacks"] else ""
        lines.append(f"  Rank {tier['rank']}: {tier['primary']}{fb}")

    agy_cfg = report.get("agy")
    if isinstance(agy_cfg, dict):
        lines.append(
            f"\n{heading('Local Antigravity CLI (agy) Headless Subagents:')}\n"
            f"  binary={agy_cfg['binary']} | permission_mode={agy_cfg['permission_mode']} | "
            f"sandbox={agy_cfg['use_sandbox']} | json_schema={agy_cfg.get('use_json_schema', True)} | "
            f"max_concurrent={agy_cfg['max_concurrent_calls']} | cooldown={agy_cfg.get('cooldown_seconds', 2.0)}s\n"
            f"  limits: max_turns/ticket={agy_cfg.get('max_turns_per_ticket', 12)}, "
            f"max_daily_turns={agy_cfg.get('max_daily_turns', 100)} | "
            f"timeouts: planning={agy_cfg['planning_timeout_seconds']}s, "
            f"coding={agy_cfg['coding_timeout_seconds']}s | log_dir={agy_cfg['log_dir']}"
        )

    acp_cfg = report.get("acp")
    if isinstance(acp_cfg, dict):
        lines.append(
            f"\n{heading('Agent Client Protocol (ACP) Coding Worker:')}\n"
            f"  command={' '.join(acp_cfg['command'])} | session_mode={acp_cfg['session_mode']} | "
            f"sandbox={acp_cfg['use_sandbox']} | reuse_session={acp_cfg['reuse_session_across_retries']}\n"
            f"  max_concurrent={acp_cfg['max_concurrent_calls']} | cooldown={acp_cfg['cooldown_seconds']}s | "
            f"turn_timeout={acp_cfg['turn_timeout_seconds']}s | log_dir={acp_cfg['log_dir']}"
        )

    sb = report["sandbox"]
    lines.append(
        f"\n{heading('Sandbox & Coding Worker:')}\n"
        f"  driver={sb['default_driver']} | runtime={sb['container_runtime']} | "
        f"coding_worker={sb['coding_worker']} | profile={sb['docker_profile']} | "
        f"image={sb['docker_image']}"
    )

    gov = report["governance"]
    lines.append(
        f"\n{heading('Governance & Circuit Breakers:')}\n"
        f"  ticket_limits: {gov['max_tokens_per_ticket']} tokens, "
        f"${gov['max_cost_usd_per_ticket']:.2f}/ticket, "
        f"${gov['max_daily_cost_usd']:.2f}/day, "
        f"{gov['max_wall_time_seconds_per_ticket']}s wall-time\n"
        f"  control_server: http://{gov['control_server_host']}:{gov['control_server_port']} | "
        f"signed_tokens={gov['require_signed_reviewer_tokens']} | "
        f"trust_proxy_headers={gov['trust_proxy_headers']}"
    )
    return "\n".join(lines)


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

    from batuta.governance.config import load_governance_config
    from batuta.storage import (
        create_backlog_store,
        create_knowledge_store,
        create_telemetry_store,
    )

    gov_cfg = load_governance_config(governance_config)

    # Backlog
    b_path = _rel(backlog_db)
    effective_dsn = postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
    use_pg = bool(effective_dsn)
    backlog_store = (
        create_backlog_store(b_path, postgres_dsn=effective_dsn)
        if (use_pg or b_path.exists())
        else None
    )
    tickets = backlog_store.list_tickets(limit=50) if backlog_store is not None else []
    track_counts = (
        backlog_store.count_by_track()
        if (backlog_store is not None and hasattr(backlog_store, "count_by_track"))
        else {}
    )
    track_a_count = track_counts.get(
        "TRACK_A_FEATURE", sum(1 for t in tickets if t.track == "TRACK_A_FEATURE")
    )
    track_b_count = track_counts.get(
        "TRACK_B_BUG", sum(1 for t in tickets if t.track == "TRACK_B_BUG")
    )
    queued = [t for t in tickets if t.status in ("QUEUED", "PAUSED_PREEMPTED", "IN_PROGRESS")]

    # Pending HITL threads from Postgres or SQLite checkpoints
    cp_path = _rel(checkpoints_db)
    pending_interrupts: list[dict[str, Any]] = []
    if use_pg and effective_dsn:
        pending_interrupts.extend(_collect_postgres_pending_interrupts(effective_dsn))
    elif cp_path.exists():
        from batuta.graph.sqlite_checkpointer import SqliteCheckpointSaver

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
            "track_a_count": track_a_count,
            "track_b_count": track_b_count,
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
    lines = [heading(f"Batuta Status ({report['repo']})")]
    interrupts = report["pending_interrupts"]
    lines.append(f"\n{heading(f'Pending HITL Interrupts ({len(interrupts)}):')}")
    if not interrupts:
        lines.append("  None")
    else:
        for item in interrupts:
            risk = status_badge(str(item["risk_level"]))
            lines.append(f"  - {risk} {item['thread_id']}: {item['trigger_reason']}")
            lines.append(f"    {dim('Resume:')} {item['resume_command']}")

    bl = report["backlog"]
    bl_heading = heading(
        f"Backlog Queue (Track A: {bl['track_a_count']}, Track B: {bl['track_b_count']}):"
    )
    lines.append(f"\n{bl_heading}")
    if not bl["top_items"]:
        lines.append("  Queue empty")
    else:
        for t in bl["top_items"]:
            st = status_badge(str(t["status"]), brackets=False)
            lines.append(
                f"  - [{t['track']}] P{t['priority_score']} ({st}) {t['ticket_id']}: {t['title']}"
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
