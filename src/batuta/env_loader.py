import os
from pathlib import Path

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def parse_dotenv_text(text: str) -> dict[str, str]:
    """Parses a .env file into a key-value dict without external dependencies."""
    parsed: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") and "=" in line[7:]:
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not key or any(ch.isspace() for ch in key):
            continue
        val = raw_val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            quote = val[0]
            inner = val[1:-1]
            if quote == '"':
                inner = (
                    inner.replace("\\n", "\n")
                    .replace("\\r", "\r")
                    .replace("\\t", "\t")
                    .replace('\\"', '"')
                    .replace("\\\\", "\\")
                )
            val = inner
        else:
            # Strip inline unquoted comments (`FOO=bar # comment`)
            if " #" in val:
                val = val.split(" #", 1)[0].rstrip()
        parsed[key] = val
    return parsed


def load_dotenv_files(
    base_dir: str | Path = ".",
    *,
    override: bool = False,
) -> list[Path]:
    """Auto-loads .batuta/.env and .env without overriding already-set environment variables.

    Set `BATUTA_NO_DOTENV=1` to disable automatic loading.
    """
    if os.environ.get("BATUTA_NO_DOTENV", "").strip().lower() in _TRUTHY:
        return []

    root = Path(base_dir)
    candidates = [root / ".batuta" / ".env", root / ".env"]
    loaded: list[Path] = []
    for path in candidates:
        if not path.is_file():
            continue
        try:
            entries = parse_dotenv_text(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        for key, value in entries.items():
            if override or key not in os.environ:
                os.environ[key] = value
        loaded.append(path)
    return loaded


def write_dotenv_file(env_path: str | Path, updates: dict[str, str]) -> Path:
    """Merges key/value pairs into a .env file with restrictive POSIX permissions (0600)."""
    target = Path(env_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, str] = {}
    if target.is_file():
        existing = parse_dotenv_text(target.read_text(encoding="utf-8", errors="replace"))
    existing.update({k: v for k, v in updates.items() if v is not None})

    lines = ["# Batuta local environment secrets (do not commit)"]
    for key, val in existing.items():
        if any(ch in val for ch in (" ", "#", '"', "'", "\n")):
            escaped = val.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
            lines.append(f'{key}="{escaped}"')
        else:
            lines.append(f"{key}={val}")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if os.name == "posix":
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    return target
