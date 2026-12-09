import hashlib
import os
import subprocess
from pathlib import Path

SAFE_GIT_CONFIG_FLAGS: tuple[str, ...] = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "diff.external=",
    "-c",
    "credential.helper=",
    "-c",
    "core.askPass=",
)


def safe_git_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Returns a subprocess env dict with interactive git prompts disabled."""
    env = dict(os.environ if base_env is None else base_env)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_ASKPASS", "")
    return env


def safe_host_git_cmd(
    workspace_path: str | Path,
    *args: str,
    disable_ssh_command: bool = False,
) -> list[str]:
    """Constructs a host git command neutralized against untrusted repo hooks and config."""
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

    attrs = git_dir / "info" / "attributes"
    if attrs.is_file():
        digests["info/attributes"] = _sha256_file(attrs)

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
    """Detects and cleans up any sandbox tampering with .git/config, info/attributes, or hooks."""
    if not before:
        return []
    git_dir = Path(workspace_path) / ".git"
    if not git_dir.is_dir() or git_dir.is_symlink():
        return [".git directory was deleted or replaced inside sandbox"]

    after = snapshot_git_metadata(workspace_path)
    tampered: list[str] = []

    if after.get("config") != before.get("config"):
        tampered.append(".git/config was modified inside sandbox")

    if after.get("info/attributes") != before.get("info/attributes"):
        tampered.append(".git/info/attributes was modified inside sandbox")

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
    """Returns (tracked_changed_paths, untracked_or_rename_dest_paths) from `git status --porcelain -z`."""
    ws = Path(workspace_path)
    if not (ws / ".git").exists():
        return [], []
    proc = subprocess.run(
        safe_host_git_cmd(ws, "status", "--porcelain", "-z", "-uall"),
        capture_output=True,
        text=True,
        env=safe_git_env(),
        timeout=15,
        check=False,
    )
    if proc.returncode != 0:
        return [], []

    tracked: list[str] = []
    untracked: list[str] = []
    tokens = proc.stdout.split("\x00")
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if len(entry) < 4:
            continue
        status = entry[:2]
        raw_path = entry[3:]
        rel_path = raw_path.replace("\\", "/")
        if not rel_path:
            continue
        # In -z format, renames/copies emit new path first, followed by original path in next NUL token
        if status[0] in ("R", "C") or status[1] in ("R", "C"):
            orig_path = tokens[idx].replace("\\", "/") if idx < len(tokens) else ""
            idx += 1
            if orig_path:
                tracked.append(orig_path)
            untracked.append(rel_path)
            continue
        if status == "??":
            untracked.append(rel_path)
        elif status[0] == "A" and status[1] in (" ", "M", "D"):
            # Newly staged file not yet in HEAD: must be both unstaged and unlinked if reverted
            tracked.append(rel_path)
            untracked.append(rel_path)
        else:
            tracked.append(rel_path)
    return list(dict.fromkeys(tracked)), list(dict.fromkeys(untracked))
