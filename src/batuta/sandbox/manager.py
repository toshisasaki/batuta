import fnmatch
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from batuta.defaults import resolve_config_path
from batuta.security import validate_cli_arg
from batuta.vcs.git_safe import SAFE_GIT_CONFIG_FLAGS, safe_git_env, safe_host_git_cmd

logger = logging.getLogger(__name__)

DriverKind = Literal["docker", "arapuca_vm", "arapuca_process"]


def resolve_container_runtime_binary() -> str:
    """Returns 'docker' if installed, falling back to 'podman' when only Podman is in PATH."""
    if shutil.which("docker"):
        return "docker"
    if shutil.which("podman"):
        return "podman"
    return "docker"


_STRIPPED_ENV_PATTERNS = (
    "ARAPUCA_*",
    "*API_KEY*",
    "*SECRET*",
    "*TOKEN*",
    "*PASSWORD*",
    "*PASSWD*",
    "*CREDENTIAL*",
    "*DATABASE_URL*",
    "*POSTGRES_DSN*",
    "*_DSN",
    "AWS_*",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "KUBECONFIG",
    "SSH_AUTH_SOCK",
    "SSH_AGENT_PID",
    "GIT_ASKPASS",
    "NPM_CONFIG__AUTH*",
    "PYPI_*",
)


@dataclass
class CommandResult:
    command: list[str]
    exit_code: int
    stdout: str
    stderr: str


@dataclass
class SandboxSession:
    sandbox_id: str
    driver: DriverKind
    workspace_path: str
    branch_name: str
    network_mode: str = "none"
    container_running: bool = False
    proxy_socket_dir: str | None = None
    proxy_token: str | None = None
    ephemeral_workspace: bool = False


class SandboxManager:
    """Pluggable Ephemeral Sandbox Manager supporting Docker (runc/runsc) and Arapuca (VM/Process)."""

    def __init__(
        self,
        config_path: str | Path = "config/sandbox.yaml",
        dry_run: bool = False,
        proxy: Any | None = None,
    ) -> None:
        resolved = resolve_config_path(config_path, "sandbox.yaml")
        self.config = yaml.safe_load(resolved.read_text(encoding="utf-8"))
        self.default_driver: DriverKind = self.config.get("default_driver", "docker")
        self.dry_run = dry_run
        self._proxy = proxy
        self._active_sessions: dict[str, SandboxSession] = {}
        self._cached_docker_runtime: str | None = None
        self._destroy_hooks: list[Callable[[str], None]] = []

    def register_destroy_hook(self, hook: Callable[[str], None]) -> None:
        """Registers an idempotent callback invoked when a sandbox session is destroyed."""
        if hook not in self._destroy_hooks:
            self._destroy_hooks.append(hook)

    def set_proxy(self, proxy: Any | None) -> None:
        """Attaches a ModelGatewayProxy so destroy() revokes session bearer tokens."""
        self._proxy = proxy

    def get_session(self, session_id: str) -> SandboxSession:
        """Returns the active SandboxSession for session_id (raises KeyError if absent)."""
        return self._active_sessions[session_id]

    @staticmethod
    def sanitize_env(
        extra_env: dict[str, str] | None = None,
        extra_strip_patterns: tuple[str, ...] | list[str] | None = None,
    ) -> dict[str, str]:
        """Strips host API keys, tokens, secrets, DB URLs, and SSH/cloud creds before sandbox exec."""
        patterns = list(_STRIPPED_ENV_PATTERNS)
        if extra_strip_patterns:
            patterns.extend(str(p).upper() for p in extra_strip_patterns if p)
        clean: dict[str, str] = {}
        for key, value in os.environ.items():
            upper = key.upper()
            if any(fnmatch.fnmatch(upper, pat) for pat in patterns):
                continue
            clean[key] = value
        if extra_env:
            clean.update(extra_env)
        return clean

    def _resolve_docker_runtime(self) -> str:
        driver_cfg = self.config["drivers"]["docker"]
        desired = (
            driver_cfg.get("runtime", "runc") if self.config.get("gvisor_enabled", True) else "runc"
        )
        if self.dry_run or desired != "runsc":
            return desired

        if self._cached_docker_runtime is not None:
            return self._cached_docker_runtime

        engine = resolve_container_runtime_binary()
        try:
            proc = subprocess.run(
                [engine, "info", "--format", "{{json .Runtimes}}"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                runtimes = json.loads(proc.stdout.strip())
                if isinstance(runtimes, dict) and "runsc" in runtimes:
                    self._cached_docker_runtime = "runsc"
                    return "runsc"
            # Podman CLI exposes host.ociRuntime.name (e.g. "crun") instead of .Runtimes
            podman_proc = subprocess.run(
                [engine, "info", "--format", "{{.Host.OCIRuntime.Name}}"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if podman_proc.returncode == 0 and podman_proc.stdout.strip():
                detected = podman_proc.stdout.strip().splitlines()[-1].strip()
                if detected and " " not in detected:
                    logger.warning(
                        "gVisor runtime 'runsc' unavailable on host; falling back to '%s'.",
                        detected,
                    )
                    self._cached_docker_runtime = detected
                    return detected
        except Exception as exc:
            logger.warning("Failed to probe docker runtimes, falling back to runc: %s", exc)

        logger.warning("gVisor runtime 'runsc' unavailable on host; falling back to 'runc'.")
        self._cached_docker_runtime = "runc"
        return "runc"

    def prepare_workspace(
        self,
        repo_url: str,
        base_branch: str,
        branch_name: str,
        ticket_id: str,
    ) -> str:
        safe_ticket = re.sub(r"[^a-zA-Z0-9_.-]+", "-", ticket_id).strip(".-") or "ticket"
        safe_repo = validate_cli_arg(repo_url, name="repo_url")
        safe_base = validate_cli_arg(base_branch, name="base_branch")
        safe_branch = validate_cli_arg(branch_name, name="branch_name")

        ws_path = tempfile.mkdtemp(prefix=f"batuta-ws-{safe_ticket[:40]}-")
        if os.name == "posix":
            os.chmod(ws_path, 0o700)

        git_env = safe_git_env()
        clone_cmd = [
            "git",
            *SAFE_GIT_CONFIG_FLAGS,
            "clone",
            "--branch",
            safe_base,
            "--single-branch",
            "--",
            safe_repo,
            ws_path,
        ]
        proc = subprocess.run(
            clone_cmd,
            capture_output=True,
            text=True,
            env=git_env,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            # Fallback if repo_url has no matching branch or is a bare/default repo
            shutil.rmtree(ws_path, ignore_errors=True)
            fallback_proc = subprocess.run(
                ["git", *SAFE_GIT_CONFIG_FLAGS, "clone", "--", safe_repo, ws_path],
                capture_output=True,
                text=True,
                env=git_env,
                timeout=120,
                check=False,
            )
            if fallback_proc.returncode != 0:
                shutil.rmtree(ws_path, ignore_errors=True)
                raise RuntimeError(
                    f"Failed to clone repository {repo_url}: {fallback_proc.stderr.strip()}"
                )

        try:
            subprocess.run(
                safe_host_git_cmd(ws_path, "checkout", "-B", safe_branch),
                capture_output=True,
                text=True,
                env=git_env,
                timeout=30,
                check=True,
            )
            self._align_workspace_permissions(ws_path)
        except Exception:
            shutil.rmtree(ws_path, ignore_errors=True)
            raise
        return ws_path

    @staticmethod
    def _resolve_docker_user(driver_cfg: dict[str, object]) -> tuple[str, str, str]:
        raw = str(driver_cfg.get("user", "10001:10001")).strip()
        if raw.lower() in ("host", "auto") and hasattr(os, "getuid") and hasattr(os, "getgid"):
            uid_s = str(os.getuid())
            gid_s = str(os.getgid())
            return f"{uid_s}:{gid_s}", uid_s, gid_s
        if ":" in raw:
            uid_s, gid_s = raw.split(":", 1)
            return raw, uid_s or "10001", gid_s or "10001"
        return "10001:10001", "10001", "10001"

    def align_workspace_permissions(self, ws_path: str) -> None:
        """Public helper aligning host-edited workspace files for container UID access."""
        self._align_workspace_permissions(ws_path)

    def _align_workspace_permissions(self, ws_path: str) -> None:
        """Grants non-.git write access on ephemeral clones when container UID differs from host."""
        if os.name != "posix" or not hasattr(os, "getuid"):
            return
        docker_cfg = (self.config.get("drivers") or {}).get("docker") or {}
        _, uid_s, _ = self._resolve_docker_user(docker_cfg)
        if uid_s == str(os.getuid()):
            return
        root = Path(ws_path)
        # Prefer POSIX ACLs (setfacl) so the workspace stays 0700 to other host users
        if shutil.which("setfacl"):
            acl_proc = subprocess.run(
                ["setfacl", "-R", "-m", f"u:{uid_s}:rwX", str(root)],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if acl_proc.returncode == 0:
                if (root / ".git").exists():
                    subprocess.run(
                        ["setfacl", "-R", "-m", f"u:{uid_s}:rX", str(root / ".git")],
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                return
        # Fallback when setfacl is unavailable: keep parent traversal minimal while permitting UID
        try:
            os.chmod(root, 0o775)
            for dirpath, dirnames, filenames in os.walk(root):
                if ".git" in dirnames:
                    dirnames.remove(".git")
                for dname in dirnames:
                    p = Path(dirpath) / dname
                    if not p.is_symlink():
                        os.chmod(p, p.stat().st_mode | 0o775)
                for fname in filenames:
                    p = Path(dirpath) / fname
                    if not p.is_symlink():
                        os.chmod(p, p.stat().st_mode | 0o664)
        except OSError:
            pass

    def provision(
        self,
        ticket_id: str,
        workspace_path: str,
        branch_name: str,
        driver: DriverKind | None = None,
        proxy_socket_dir: str | None = None,
        proxy_token: str | None = None,
        ephemeral_workspace: bool = False,
    ) -> SandboxSession:
        active_driver: DriverKind = driver or self.default_driver
        safe_ticket = re.sub(r"[^a-zA-Z0-9_.-]+", "-", ticket_id).strip(".-") or "ticket"
        sandbox_id = f"batuta-{active_driver}-{safe_ticket[:40]}-{uuid.uuid4().hex[:8]}"
        session = SandboxSession(
            sandbox_id=sandbox_id,
            driver=active_driver,
            workspace_path=workspace_path,
            branch_name=branch_name,
            network_mode="none",
            proxy_socket_dir=proxy_socket_dir,
            proxy_token=proxy_token,
            ephemeral_workspace=ephemeral_workspace,
        )
        self._active_sessions[sandbox_id] = session
        return session

    def build_command(
        self,
        session: SandboxSession,
        cmd: list[str],
        env: dict[str, str] | None = None,
    ) -> list[str]:
        driver_cfg = self.config["drivers"][session.driver]
        resources = driver_cfg.get("resources", {})

        if session.driver == "docker":
            engine = resolve_container_runtime_binary()
            runtime = self._resolve_docker_runtime()
            user_arg, _, _ = self._resolve_docker_user(driver_cfg)
            cpus = str(resources.get("cpus", 2.0))
            memory = str(resources.get("memory", "4g"))
            pids_limit = str(resources.get("pids_limit", 256))
            docker_cmd = [
                engine,
                "run",
                "--rm",
                f"--name={session.sandbox_id}",
                f"--runtime={runtime}",
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true",
                f"--user={user_arg}",
                f"--cpus={cpus}",
                f"--memory={memory}",
                f"--memory-swap={memory}",
                f"--pids-limit={pids_limit}",
                "--tmpfs=/tmp:rw,noexec,nosuid,size=512m",
                "--tmpfs=/home/batuta:rw,nosuid,size=512m,mode=1777",
                "-e",
                "HOME=/home/batuta",
                "-e",
                "GOTMPDIR=/home/batuta/.cache/go-tmp",
                "-e",
                "CARGO_TARGET_DIR=/home/batuta/.cache/cargo-target",
                "-e",
                f"BATUTA_BRANCH={session.branch_name}",
                "-v",
                f"{session.workspace_path}:/workspace:rw",
            ]
            git_meta_path = Path(session.workspace_path) / ".git"
            if git_meta_path.exists():
                docker_cmd.extend(["-v", f"{git_meta_path}:/workspace/.git:ro"])
            if session.proxy_socket_dir:
                docker_cmd.extend(["-v", f"{session.proxy_socket_dir}:/run/batuta:rw"])
            if env:
                for k in env:
                    # Pass variable name only so Docker reads from sanitized subprocess env
                    # without exposing secret bearer tokens in host /proc/<pid>/cmdline.
                    docker_cmd.extend(["-e", k])
            docker_cmd.append(driver_cfg["image"])
            docker_cmd.extend(cmd)
            return docker_cmd

        elif session.driver == "arapuca_vm":
            cpus = str(resources.get("cpus", 2))
            memory_mb = str(resources.get("memory_mb", 4096))
            vm_cmd = [
                driver_cfg.get("binary", "arapuca"),
                "vm",
                "run",
                "--rootfs",
                driver_cfg["rootfs"],
                "--mount",
                f"{session.workspace_path}:/workspace:virtiofs",
                "--proxy",
                driver_cfg["agent_proxy"],
                "--cpus",
                cpus,
                "--memory-mb",
                memory_mb,
            ]
            if driver_cfg.get("vsock_auth", True):
                vm_cmd.append("--vsock-auth")
            if driver_cfg.get("fail_closed", True):
                vm_cmd.append("--fail-closed")
            if env:
                for k, v in env.items():
                    vm_cmd.extend(["--env", f"{k}={v}"])
            vm_cmd.append("--")
            vm_cmd.extend(cmd)
            return vm_cmd

        elif session.driver == "arapuca_process":
            proc_cmd = [
                driver_cfg.get("binary", "arapuca"),
                "run",
                "--fail-closed",
                "--workdir",
                session.workspace_path,
            ]
            if driver_cfg.get("audit_logging", True):
                proc_cmd.append("--audit-log")
            proc_cmd.append("--")
            proc_cmd.extend(cmd)
            return proc_cmd

        raise ValueError(f"Unsupported sandbox driver: {session.driver}")

    def start_container(
        self,
        session_id: str,
        env: dict[str, str] | None = None,
    ) -> CommandResult:
        """Starts a persistent detached Docker container for subsequent `docker exec` invocations."""
        session = self._active_sessions[session_id]
        if session.driver != "docker":
            return CommandResult(command=[], exit_code=0, stdout="", stderr="")

        run_cmd = self.build_command(session, ["sleep", "infinity"], env=env)
        # Keep --rm alongside -d so crashed hosts do not leak stopped containers permanently
        run_cmd.insert(2, "-d")
        run_cmd.insert(3, "--label=batuta.managed=true")

        if self.dry_run:
            session.container_running = True
            return CommandResult(command=run_cmd, exit_code=0, stdout="DRY_RUN_STARTED", stderr="")

        proc = subprocess.run(
            run_cmd,
            capture_output=True,
            text=True,
            timeout=60,
            env=self.sanitize_env(env),
            check=False,
        )
        stderr = proc.stderr
        if proc.returncode == 0:
            session.container_running = True
        elif "Unable to find image" in stderr or "pull access denied" in stderr:
            image = self.config["drivers"]["docker"].get("image", "batuta-sandbox:latest")
            profile = self.config["drivers"]["docker"].get("profile", "python")
            stderr = (
                f"{stderr.rstrip()}\nHint: Build the local sandbox image first via: "
                f"batuta sandbox build --profile {profile} --tag {image}"
            )
        return CommandResult(
            command=run_cmd,
            exit_code=proc.returncode,
            stdout=proc.stdout,
            stderr=stderr,
        )

    def exec_in_sandbox(
        self,
        session_id: str,
        cmd: list[str],
        env: dict[str, str] | None = None,
        timeout_seconds: int | None = None,
    ) -> CommandResult:
        session = self._active_sessions[session_id]
        engine = resolve_container_runtime_binary()
        driver_cfg = self.config["drivers"][session.driver]
        timeout = timeout_seconds or int(
            driver_cfg.get("resources", {}).get("timeout_seconds", 600)
        )
        if session.driver == "docker" and session.container_running:
            wrapped_cmd = [engine, "exec"]
            if env:
                for k in env:
                    wrapped_cmd.extend(["-e", k])
            wrapped_cmd.append(session.sandbox_id)
            if not self.dry_run:
                wrapped_cmd.extend(["timeout", "-k", "5", str(timeout)])
            wrapped_cmd.extend(cmd)
        else:
            wrapped_cmd = self.build_command(session, cmd, env=env)
        if self.dry_run:
            return CommandResult(command=wrapped_cmd, exit_code=0, stdout="DRY_RUN_OK", stderr="")

        extra_strip = driver_cfg.get("strip_env")
        sanitized_env = self.sanitize_env(env, extra_strip_patterns=extra_strip)

        proc_handle: subprocess.Popen[str] | None = None
        try:
            proc_handle = subprocess.Popen(
                wrapped_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=sanitized_env,
                start_new_session=(os.name == "posix"),
            )
            stdout, stderr = proc_handle.communicate(timeout=timeout)
            return CommandResult(
                command=wrapped_cmd,
                exit_code=proc_handle.returncode,
                stdout=stdout,
                stderr=stderr,
            )
        except subprocess.TimeoutExpired:
            if proc_handle is not None:
                try:
                    if os.name == "posix":
                        os.killpg(proc_handle.pid, signal.SIGKILL)
                    else:
                        proc_handle.kill()
                except OSError:
                    pass
                try:
                    proc_handle.communicate(timeout=5)
                except Exception:
                    pass
            if session.driver == "docker":
                # Always force-remove container on timeout to kill orphaned in-container procs
                subprocess.run(
                    [engine, "rm", "-f", session.sandbox_id],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                session.container_running = False
            return CommandResult(
                command=wrapped_cmd,
                exit_code=124,
                stdout="",
                stderr=f"Command timed out after {timeout}s",
            )

    def destroy(self, session_id: str, cleanup_workspace: bool = True) -> None:
        session = self._active_sessions.pop(session_id, None)
        if self._proxy is not None:
            try:
                self._proxy.clear_session(session_id)
            except Exception:
                pass
        for hook in list(self._destroy_hooks):
            try:
                hook(session_id)
            except Exception:
                pass
        if session is None:
            return
        if session.container_running and not self.dry_run and session.driver == "docker":
            subprocess.run(
                [resolve_container_runtime_binary(), "rm", "-f", session.sandbox_id],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        if cleanup_workspace and session.ephemeral_workspace and session.workspace_path:
            shutil.rmtree(session.workspace_path, ignore_errors=True)
