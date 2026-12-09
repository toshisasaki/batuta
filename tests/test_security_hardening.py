"""Security hardening tests for path containment, outbound SSRF, git safety, and sandbox isolation."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from batuta.gateway.model_registry import ModelRegistry
from batuta.gateway.proxy import ModelGatewayProxy
from batuta.sandbox.manager import SandboxManager
from batuta.security import resolve_repo_path, validate_cli_arg, validate_outbound_url
from batuta.vcs.rest_clients import create_pull_request_via_rest, parse_git_remote
from batuta.verification.diff_validator import DiffSpecValidator
from batuta.workers.adapters import AiderWorkerAdapter, NativePatchWorkerAdapter
from batuta.workers.coding_harness import HeadlessCodingHarness


def test_resolve_repo_path_blocks_traversal_symlinks_and_dot_git(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git" / "hooks").mkdir(parents=True)
    (repo / ".git" / "hooks" / "post-checkout").write_text("#!/bin/sh\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")

    outside = tmp_path / "secret.txt"
    outside.write_text("TOP_SECRET", encoding="utf-8")

    link_out = repo / "leak.txt"
    os.symlink(outside, link_out)
    link_git = repo / "hook_link"
    os.symlink(repo / ".git" / "hooks" / "post-checkout", link_git)

    assert resolve_repo_path(repo, "src/app.py") == (repo / "src" / "app.py").resolve()

    for bad in ("../secret.txt", "/etc/passwd", ".", "", ".git/config", "leak.txt", "hook_link"):
        with pytest.raises(ValueError):
            resolve_repo_path(repo, bad, reject_symlinks=True)

    # Even without reject_symlinks, symlink resolving to .git or outside repo is blocked
    with pytest.raises(ValueError):
        resolve_repo_path(repo, "leak.txt")
    with pytest.raises(ValueError):
        resolve_repo_path(repo, "hook_link")

    # NativePatchWorkerAdapter._safe_resolve enforces the same boundary
    with pytest.raises(ValueError):
        NativePatchWorkerAdapter._safe_resolve(repo, "hook_link")


def test_validate_outbound_url_blocks_ssrf_and_cleartext() -> None:
    assert validate_outbound_url("https://api.github.com/repos/a/b") == (
        "https://api.github.com/repos/a/b"
    )
    for bad in (
        "http://api.github.com/repos/a/b",
        "https://127.0.0.1/hook",
        "https://169.254.169.254/latest/meta-data/",
        "https://localhost/api",
        "https://10.0.0.5/internal",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError):
            validate_outbound_url(bad)


def test_vcs_rest_blocks_unallowlisted_hosts_and_fixes_ssh_ports(monkeypatch) -> None:
    monkeypatch.setenv("FORGEJO_TOKEN", "secret-forgejo-tok")
    monkeypatch.setenv("GITLAB_TOKEN", "secret-gitlab-tok")
    monkeypatch.delenv("FORGEJO_HOST", raising=False)
    monkeypatch.delenv("GITLAB_HOST", raising=False)

    # SSH port 2222 must not leak into HTTPS API base
    ssh_gl = parse_git_remote("ssh://git@gitlab.example.com:2222/org/repo.git")
    assert ssh_gl.api_base_url == "https://gitlab.example.com/api/v4"

    # Windows local path must not parse as Forgejo remote
    with pytest.raises(ValueError):
        parse_git_remote(r"C:\repos\app")

    # Unallowlisted Forgejo / GitLab host refuses to transmit credentials
    with pytest.raises(ValueError, match="unallowlisted host"):
        create_pull_request_via_rest(
            "https://attacker.tld/org/repo.git",
            head_branch="b",
            base_branch="main",
            title="t",
            body="b",
        )
    with pytest.raises(ValueError, match="unallowlisted host"):
        create_pull_request_via_rest(
            "https://gitlab.attacker.tld/org/repo.git",
            head_branch="b",
            base_branch="main",
            title="t",
            body="b",
        )


def test_diff_validator_does_not_dereference_symlinks_and_locks_down_commands(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.dev"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
    (repo / "app.py").write_text("a = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    secret = tmp_path / "host_secret.txt"
    secret.write_text("HOST_PRIVATE_KEY_DATA", encoding="utf-8")
    os.symlink(secret, repo / "sneaky_link.txt")

    diff = DiffSpecValidator.extract_workspace_diff(str(repo))
    assert "HOST_PRIVATE_KEY_DATA" not in diff
    assert "new file mode 120000" in diff

    safe_cmds = DiffSpecValidator.sanitize_test_plan_commands(
        [
            "pytest -q",
            "cargo test --all",
            "cargo run --bin evil",
            "go test ./...",
            "go test -exec sh ./...",
            "npx --no-install tsc --noEmit",
            "npx sh -c 'id'",
            "pnpm --dir web exec tsc --noEmit",
            "pnpm exec sh",
        ]
    )
    assert safe_cmds == [
        "pytest -q",
        "cargo test --all",
        "go test ./...",
        "npx --no-install tsc --noEmit",
        "pnpm --dir web exec tsc --noEmit",
    ]


def test_sandbox_argv_omits_secret_values_and_destroy_revokes_proxy_session(tmp_path: Path) -> None:
    registry = ModelRegistry("config/models.yaml")
    proxy = ModelGatewayProxy(registry)
    mgr = SandboxManager("config/sandbox.yaml", dry_run=True, proxy=proxy)
    session = mgr.provision("T-SEC", str(tmp_path), "batuta/T-SEC", driver="docker")

    token = proxy.set_session_routing(session.sandbox_id, rank=2)
    assert token in proxy._sessions_by_token

    cmd = mgr.build_command(session, ["pytest"], env={"OPENAI_API_KEY": token})
    # -e OPENAI_API_KEY must be passed without =<token> so /proc/<pid>/cmdline never leaks secrets
    assert "-e" in cmd
    assert "OPENAI_API_KEY" in cmd
    assert f"OPENAI_API_KEY={token}" not in cmd

    mgr.destroy(session.sandbox_id)
    assert token not in proxy._sessions_by_token


def test_cli_arg_and_conftest_scope_guards() -> None:
    with pytest.raises(ValueError):
        validate_cli_arg("--upload-pack=evil", name="repo_url")
    with pytest.raises(ValueError):
        AiderWorkerAdapter.build_command(["--evil-flag"], "fix")

    assert HeadlessCodingHarness._is_test_path("tests/test_app.py") is True
    assert HeadlessCodingHarness._is_test_path("tests/conftest.py") is False
