import os
import re
import tempfile
from pathlib import Path

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_ESCAPE_MAP = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
_DOUBLE_QUOTE_ESCAPE_RE = re.compile(r'\\([nrt"\\])')


def _parse_quoted_value(val: str) -> str | None:
    """Parses a single- or double-quoted value, allowing optional trailing `# comment`."""
    if not val or val[0] not in ("'", '"'):
        return None
    quote = val[0]
    idx = 1
    escaped = False
    while idx < len(val):
        ch = val[idx]
        if quote == '"' and escaped:
            escaped = False
            idx += 1
            continue
        if quote == '"' and ch == "\\":
            escaped = True
            idx += 1
            continue
        if ch == quote:
            rest = val[idx + 1 :].strip()
            if not rest or rest.startswith("#"):
                inner = val[1:idx]
                if quote == '"':
                    inner = _DOUBLE_QUOTE_ESCAPE_RE.sub(lambda m: _ESCAPE_MAP[m.group(1)], inner)
                return inner
            return None
        idx += 1
    return None


def parse_dotenv_text(text: str) -> dict[str, str]:
    """Parses a .env file into a key-value dict without external dependencies."""
    parsed: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if re.match(r"^export[ \t]+", line) and "=" in line:
            line = re.sub(r"^export[ \t]+", "", line, count=1).strip()
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not key or any(ch.isspace() for ch in key):
            continue
        val = raw_val.strip()
        quoted = _parse_quoted_value(val)
        if quoted is not None:
            val = quoted
        else:
            # Strip inline unquoted comments (`FOO=bar # comment` or `FOO=bar\t# comment`)
            val = re.split(r"[ \t]+#", val, maxsplit=1)[0].rstrip()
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
            if override or key not in os.environ or (os.environ.get(key) == "" and value != ""):
                os.environ[key] = value
        loaded.append(path)
    return loaded


def write_dotenv_file(env_path: str | Path, updates: dict[str, str]) -> Path:
    """Merges key/value pairs into a .env file atomically with 0600 POSIX permissions."""
    target = Path(env_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, str] = {}
    if target.is_file():
        existing = parse_dotenv_text(target.read_text(encoding="utf-8", errors="replace"))
    existing.update({k: v for k, v in updates.items() if v is not None})

    lines = ["# Batuta local environment secrets (do not commit)"]
    for key, val in existing.items():
        needs_quote = (
            any(ch in val for ch in (" ", "#", '"', "'", "\n", "\r", "\t", "\\"))
            or val != val.strip()
        )
        if needs_quote:
            escaped = (
                val.replace("\\", "\\\\")
                .replace('"', '\\"')
                .replace("\n", "\\n")
                .replace("\r", "\\r")
                .replace("\t", "\\t")
            )
            lines.append(f'{key}="{escaped}"')
        else:
            lines.append(f"{key}={val}")

    content = "\n".join(lines) + "\n"
    # Atomic write with 0600 permissions from creation (no world-readable chmod TOCTOU window)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".env.", suffix=".tmp")
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target
