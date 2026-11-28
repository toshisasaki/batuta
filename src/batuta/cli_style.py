"""Zero-dependency ANSI terminal styling & friendly error formatting for the Batuta CLI."""

from __future__ import annotations

import os
import sys
from typing import Any

BOLD = "1"
DIM = "2"
RED = "31"
GREEN = "32"
YELLOW = "33"
CYAN = "36"

_STATUS_COLORS: dict[str, tuple[str, ...]] = {
    "PASS": (BOLD, GREEN),
    "OK": (BOLD, GREEN),
    "LOW": (GREEN,),
    "ACTIVE": (GREEN,),
    "COMPLETED": (BOLD, GREEN),
    "MERGED": (BOLD, GREEN),
    "WARN": (BOLD, YELLOW),
    "WARNING": (BOLD, YELLOW),
    "HIGH": (BOLD, YELLOW),
    "SUSPECT": (YELLOW,),
    "ESCALATED_HITL": (BOLD, YELLOW),
    "PAUSED_PREEMPTED": (YELLOW,),
    "FAIL": (BOLD, RED),
    "FAILED": (BOLD, RED),
    "CRITICAL": (BOLD, RED),
    "ERROR": (BOLD, RED),
    "ABORTED": (RED,),
    "QUARANTINED": (RED,),
    "MEDIUM": (CYAN,),
    "IN_PROGRESS": (CYAN,),
    "QUEUED": (CYAN,),
}


def colors_enabled(stream: Any = None) -> bool:
    """Returns True when ANSI colors should be emitted (respects NO_COLOR and FORCE_COLOR)."""
    if os.environ.get("NO_COLOR"):
        return False
    force = os.environ.get("FORCE_COLOR", "").strip().lower()
    if force in ("1", "true", "yes"):
        return True
    if force in ("0", "false", "no"):
        return False
    target = stream if stream is not None else sys.stdout
    isatty = getattr(target, "isatty", None)
    return bool(callable(isatty) and isatty())


def style(text: str, *codes: str, stream: Any = None) -> str:
    """Wraps text in ANSI escape codes when terminal colors are enabled."""
    if not codes or not colors_enabled(stream):
        return text
    return f"\033[{';'.join(codes)}m{text}\033[0m"


def heading(text: str, *, stream: Any = None) -> str:
    return style(text, BOLD, CYAN, stream=stream)


def dim(text: str, *, stream: Any = None) -> str:
    return style(text, DIM, stream=stream)


def status_badge(status: str, *, brackets: bool = True, stream: Any = None) -> str:
    label = f"[{status}]" if brackets else status
    codes = _STATUS_COLORS.get(status.upper(), ())
    return style(label, *codes, stream=stream) if codes else label


def format_friendly_error(exc: BaseException, *, stream: Any = None) -> str:
    """Formats common operational exceptions into concise, actionable CLI error text."""
    prefix = style("Error:", BOLD, RED, stream=stream)
    msg = str(exc).strip() or exc.__class__.__name__
    lines = [f"{prefix} {msg}"]

    hint = ""
    if isinstance(exc, FileNotFoundError):
        hint = "Check the file path or run `batuta init` to scaffold default .batuta/ configs."
    elif "psycopg" in msg.lower() or "batuta[postgres]" in msg.lower():
        hint = 'Install the PostgreSQL extra with: pip install "batuta[postgres]"'
    elif "yaml" in exc.__class__.__name__.lower():
        hint = "Validate YAML syntax with `batuta config show` or reset with `batuta init --force`."
    elif "BATUTA_CONTROL_TOKEN" in msg:
        hint = "Run `batuta setup` or set BATUTA_CONTROL_TOKEN in .batuta/.env."

    if hint:
        fix_lbl = style("Fix:", BOLD, CYAN, stream=stream)
        lines.append(f"  {fix_lbl} {hint}")
    lines.append(dim("  Tip: re-run with -v / --verbose for a full stack trace.", stream=stream))
    return "\n".join(lines)
