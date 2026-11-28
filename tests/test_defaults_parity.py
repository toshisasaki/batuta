from pathlib import Path

import pytest

from batuta.defaults import get_bundled_default_path

_REPO_ROOT = Path(__file__).resolve().parent.parent

_PARITY_PAIRS: list[tuple[str, str]] = [
    ("config/models.yaml", "models.yaml"),
    ("config/sandbox.yaml", "sandbox.yaml"),
    ("config/governance.yaml", "governance.yaml"),
    ("config/benchmarks.yaml", "benchmarks.yaml"),
    ("docker/Dockerfile.sandbox", "Dockerfile.sandbox"),
    ("docker/entrypoint.sh", "entrypoint.sh"),
    ("docker/semgrep-rules.yaml", "semgrep-rules.yaml"),
]


@pytest.mark.parametrize(("repo_rel", "bundled_name"), _PARITY_PAIRS)
def test_bundled_defaults_match_repo_configs_and_docker_assets(
    repo_rel: str, bundled_name: str
) -> None:
    repo_file = _REPO_ROOT / repo_rel
    bundled_file = get_bundled_default_path(bundled_name)

    assert repo_file.is_file(), f"Missing repository file: {repo_file}"
    assert bundled_file.is_file(), f"Missing bundled default file: {bundled_file}"

    repo_text = repo_file.read_text(encoding="utf-8").replace("\r\n", "\n")
    bundled_text = bundled_file.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert bundled_text == repo_text, (
        f"Bundled default {bundled_file.name} drifted from {repo_rel}; sync both copies."
    )
