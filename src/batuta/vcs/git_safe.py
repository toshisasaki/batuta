import hashlib
import subprocess
from pathlib import Path

SAFE_GIT_CONFIG_FLAGS: tuple[str, ...] = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
)


def safe_host_git_cmd(
    workspace_path: str | Path,
    *args: str,
    disable_ssh_command: bool = False,
) -> list[str]:
    """Constructs a host git command neutralized against untrusted repo hooks and fsmonitor."""
    cmd = ["git", *SAFE_GIT_CONFIG_FLAGS]
    if disable_ssh_command:
        cmd.extend(["-c", "core.sshCommand=ssh"])
    cmd.extend(["-C", str(workspace_path), *args])
    return cmd


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot_git_metadata(workspace_path: str | Path) -> dict[str, str]:
    """Captures SHA-256 digests of .git/config and .git/hooks/* before sandbox execution."""
    git_dir = Path(workspace_path) / ".git"
    if not git_dir.is_dir():
        return {}

    digests: dict[str, str] = {}
    cfg = git_dir / "config"
    if cfg.is_file():
        digests["config"] = _sha256_file(cfg)

    hooks_dir = git_dir / "hooks"
    if hooks_dir.is_dir():
        for item in sorted(hooks_dir.iterdir()):
            if item.is_file():
                digests[f"hooks/{item.name}"] = _sha256_file(item)
    return digests


def verify_git_metadata_unchanged(
    workspace_path: str | Path,
    before: dict[str, str],
) -> list[str]:
    """Detects and cleans up any sandbox tampering with .git/config or .git/hooks/*."""
    if not before:
        return []
    git_dir = Path(workspace_path) / ".git"
    if not git_dir.is_dir() or git_dir.is_symlink():
        return [".git directory was deleted or replaced inside sandbox"]

    after = snapshot_git_metadata(workspace_path)
    tampered: list[str] = []

    if after.get("config") != before.get("config"):
        tampered.append(".git/config was modified inside sandbox")

    for rel_key, digest in after.items():
        if not rel_key.startswith("hooks/"):
            continue
        if rel_key not in before:
            tampered.append(f"Unauthorized git hook planted inside sandbox: .git/{rel_key}")
            (git_dir / rel_key).unlink(missing_ok=True)
        elif before[rel_key] != digest:
            tampered.append(f"Git hook modified inside sandbox: .git/{rel_key}")
            if not rel_key.endswith(".sample"):
                (git_dir / rel_key).unlink(missing_ok=True)

    return tampered


def parse_porcelain_changes(workspace_path: str | Path) -> tuple[list[str], list[str]]:
    """Returns (tracked_changed_paths, untracked_or_rename_dest_paths) from `git status --porcelain`."""
    ws = Path(workspace_path)
    if not (ws / ".git").exists():
        return [], []
    proc = subprocess.run(
        safe_host_git_cmd(ws, "status", "--porcelain", "-uall"),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return [], []

    tracked: list[str] = []
    untracked: list[str] = []
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        status = line[:2]
        raw_path = line[3:].strip()
        if " -> " in raw_path:
            old_raw, new_raw = raw_path.split(" -> ", 1)
            old_path = old_raw.strip().strip('"').replace("\\", "/")
            new_path = new_raw.strip().strip('"').replace("\\", "/")
            if old_path:
                tracked.append(old_path)
            if new_path:
                untracked.append(new_path)
            continue
        rel_path = raw_path.strip('"').replace("\\", "/")
        if not rel_path:
            continue
        if status == "??":
            untracked.append(rel_path)
        else:
            tracked.append(rel_path)
    return list(dict.fromkeys(tracked)), list(dict.fromkeys(untracked))
