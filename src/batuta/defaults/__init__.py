from importlib import resources
from pathlib import Path


def get_bundled_default_path(filename: str) -> Path:
    """Returns the filesystem Path to a bundled default YAML config inside batuta.defaults."""
    traversable = resources.files("batuta.defaults").joinpath(filename)
    return Path(str(traversable))


def resolve_config_path(
    requested_path: str | Path,
    default_filename: str,
    *,
    repo_path: str | Path | None = None,
) -> Path:
    """Resolves a config path with fallback to .batuta/config/ and bundled package defaults.

    If *requested_path* is a non-default explicit user path that does not exist on disk,
    raises ``FileNotFoundError`` instead of silently falling back to weaker defaults.
    """
    explicit = Path(requested_path)
    if explicit.exists():
        return explicit

    default_rel = f"config/{default_filename}"
    norm_req = str(requested_path).replace("\\", "/").lstrip("./")
    is_default_sentinel = norm_req in {default_rel, default_filename, f".batuta/{default_rel}"}

    if repo_path is not None:
        repo_local = Path(repo_path) / ".batuta" / "config" / default_filename
        if repo_local.exists():
            return repo_local

    local_init = Path(".batuta") / "config" / default_filename
    if local_init.exists():
        return local_init

    if not is_default_sentinel:
        raise FileNotFoundError(
            f"Explicit config file not found: {requested_path} (expected {default_filename})"
        )

    bundled = get_bundled_default_path(default_filename)
    if bundled.exists():
        return bundled

    return explicit
