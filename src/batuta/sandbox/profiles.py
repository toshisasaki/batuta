import subprocess
from pathlib import Path
from typing import Any, Literal

import yaml

from batuta.defaults import resolve_config_path
from batuta.sandbox.manager import CommandResult

SandboxProfile = Literal["python", "node", "rust", "go", "polyglot"]


def default_image_tag_for_profile(profile: SandboxProfile) -> str:
    return "batuta-sandbox:latest" if profile == "python" else f"batuta-sandbox:{profile}"


def build_sandbox_image(
    profile: SandboxProfile = "python",
    tag: str | None = None,
    docker_dir: str | Path = "docker",
    dry_run: bool = False,
) -> CommandResult:
    """Builds a hardened offline Batuta sandbox image for the requested toolchain profile."""
    effective_tag = tag or default_image_tag_for_profile(profile)
    ddir = Path(docker_dir)
    cmd = [
        "docker",
        "build",
        "--build-arg",
        f"PROFILE={profile}",
        "-f",
        str(ddir / "Dockerfile.sandbox"),
        "-t",
        effective_tag,
        str(ddir),
    ]
    if dry_run:
        return CommandResult(command=cmd, exit_code=0, stdout="DRY_RUN_BUILD_OK", stderr="")

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return CommandResult(
        command=cmd,
        exit_code=proc.returncode,
        stdout=proc.stdout,
        stderr=proc.stderr,
    )


def inspect_sandbox_config(sandbox_config: str | Path = "config/sandbox.yaml") -> dict[str, Any]:
    """Inspects resolved sandbox configuration and checks whether the configured image exists."""
    resolved = resolve_config_path(sandbox_config, "sandbox.yaml")
    cfg = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    docker_cfg = (cfg.get("drivers") or {}).get("docker") or {}
    image = str(docker_cfg.get("image", "batuta-sandbox:latest"))
    profile = str(docker_cfg.get("profile", "python"))

    image_present = False
    try:
        proc = subprocess.run(
            ["docker", "image", "inspect", image],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        image_present = proc.returncode == 0
    except Exception:
        image_present = False

    return {
        "event": "sandbox_inspect",
        "config_path": str(resolved),
        "default_driver": cfg.get("default_driver", "docker"),
        "gvisor_enabled": bool(cfg.get("gvisor_enabled", True)),
        "docker_profile": profile,
        "docker_image": image,
        "reuse_container": bool(docker_cfg.get("reuse_container", True)),
        "image_present": image_present,
    }
