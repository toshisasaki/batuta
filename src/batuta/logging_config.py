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


def configure_logging(*, verbose: bool = False, quiet: bool = False) -> int:
    """Configures structured stderr logging for the batuta package without duplicating handlers."""
    level = resolve_log_level(verbose=verbose, quiet=quiet)
    pkg_logger = logging.getLogger("batuta")
    pkg_logger.setLevel(level)

    has_batuta_handler = any(getattr(h, "_batuta_managed", False) for h in pkg_logger.handlers)
    if not has_batuta_handler:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        handler._batuta_managed = True  # type: ignore[attr-defined]
        pkg_logger.addHandler(handler)

    for h in pkg_logger.handlers:
        if getattr(h, "_batuta_managed", False):
            h.setLevel(level)

    return level
