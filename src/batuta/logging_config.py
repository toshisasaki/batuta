import logging
import os
import sys

_LEVEL_MAP: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "WARN": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


def resolve_log_level(*, verbose: bool = False, quiet: bool = False) -> int:
    """Resolves effective log level from CLI flags and BATUTA_LOG_LEVEL environment variable."""
    if verbose:
        return logging.DEBUG
    if quiet:
        return logging.ERROR
    env_raw = os.environ.get("BATUTA_LOG_LEVEL", "").strip().upper()
    return _LEVEL_MAP.get(env_raw, logging.WARNING)


class _DynamicStderrHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """StreamHandler that tracks the current sys.stderr to avoid stale/closed stream errors."""

    def __init__(self) -> None:
        super().__init__(sys.stderr)

    def emit(self, record: logging.LogRecord) -> None:
        current = sys.stderr
        if current is None or getattr(current, "closed", False):
            return
        self.stream = current
        super().emit(record)


def configure_logging(*, verbose: bool = False, quiet: bool = False) -> int:
    """Configures structured stderr logging for the batuta package without duplicating handlers."""
    level = resolve_log_level(verbose=verbose, quiet=quiet)
    pkg_logger = logging.getLogger("batuta")
    pkg_logger.setLevel(level)

    has_batuta_handler = any(getattr(h, "_batuta_managed", False) for h in pkg_logger.handlers)
    if not has_batuta_handler:
        handler = _DynamicStderrHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        handler._batuta_managed = True  # type: ignore[attr-defined]
        pkg_logger.addHandler(handler)

    for h in pkg_logger.handlers:
        if getattr(h, "_batuta_managed", False):
            h.setLevel(level)

    return level
