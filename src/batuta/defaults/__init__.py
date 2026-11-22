from importlib import resources
from pathlib import Path


def get_bundled_default_path(filename: str) -> Path:
    """Returns the filesystem Path to a bundled default YAML config inside batuta.defaults."""
    traversable = resources.files("batuta.defaults").joinpath(filename)
    return Path(str(traversable))


def resolve_config_path(requested_path: str | Path, default_filename: str) -> Path:
    """Resolves a config path with fallback to .batuta/config/ and bundled package defaults.

    Resolution order:
    1. Explicit `requested_path` if it exists on disk.
    2. `.batuta/config/<default_filename>` relative to current working directory.
    3. Bundled package fallback `batuta.defaults/<default_filename>`.
    """
    explicit = Path(requested_path)
    if explicit.exists():
        return explicit

    local_init = Path(".batuta") / "config" / default_filename
    if local_init.exists():
        return local_init

    bundled = get_bundled_default_path(default_filename)
    if bundled.exists():
        return bundled

    return explicit
