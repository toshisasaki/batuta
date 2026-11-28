import subprocess
from pathlib import Path
from typing import Any

import httpx

from batuta.gateway.model_registry import ModelBindingMetadata
from batuta.vcs.pr_publisher import DraftPRPublisher
from batuta.vcs.rest_clients import parse_git_remote


def _routing() -> ModelBindingMetadata:
    return ModelBindingMetadata(
        requested_rank=2,
        resolved_rank=2,
        max_configured_rank=4,
        resolved_provider="google",
        resolved_model="gemini-2.5-flash",
    )


def _passing_report() -> dict[str, Any]:
    return {
        "overall_passed": True,
        "gate_results": [
            {"gate_name": "GITLEAKS_SECRETS", "passed": True, "exit_code": 0},
            {"gate_name": "UNIT_TESTS", "passed": True, "exit_code": 0},
        ],
    }


def test_parse_git_remote_github_gitlab_and_forgejo(monkeypatch) -> None:
    monkeypatch.delenv("GITHUB_API_URL", raising=False)
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)

    gh_https = parse_git_remote("https://github.com/acme/batuta.git")
    assert gh_https.provider == "github"
    assert gh_https.repo_slug == "acme/batuta"
    assert gh_https.api_base_url == "https://api.github.com"

    gh_ssh = parse_git_remote("git@github.com:acme/batuta.git")
    assert gh_ssh.provider == "github"
    assert gh_ssh.repo_slug == "acme/batuta"

    gl = parse_git_remote("ssh://git@gitlab.com/group/sub/repo.git")
    assert gl.provider == "gitlab"
    assert gl.repo_slug == "group/sub/repo"
    assert gl.api_base_url == "https://gitlab.com/api/v4"

    fj = parse_git_remote("https://codeberg.org/team/app.git")
    assert fj.provider == "forgejo"
    assert fj.repo_slug == "team/app"
    assert fj.api_base_url == "https://codeberg.org/api/v1"


def test_pr_publisher_uses_rest_api_for_github_gitlab_and_forgejo_without_gh_cli(
    tmp_path: Path, monkeypatch
) -> None:
    captured_calls: list[dict[str, Any]] = []

    class _FakeResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._payload

    def _fake_post(self, url: str, *, headers=None, json=None):
        captured_calls.append({"url": url, "headers": headers, "json": json})
        if "merge_requests" in url:
            return _FakeResp({"web_url": "https://gitlab.com/group/repo/-/merge_requests/7"})
        return _FakeResp({"html_url": f"{url}/42"})

    monkeypatch.setattr(httpx.Client, "post", _fake_post)

    pub = DraftPRPublisher()
    assert "--draft" not in pub.build_gh_pr_command(
        "b", "main", "T-1", "t", _routing(), 1, draft=False
    )

    for remote_url, env_key, expected_substr, draft in (
        ("https://github.com/acme/batuta.git", "GITHUB_TOKEN", "/repos/acme/batuta/pulls/42", True),
        (
            "https://gitlab.com/group/repo.git",
            "GITLAB_TOKEN",
            "https://gitlab.com/group/repo/-/merge_requests/7",
            False,
        ),
        (
            "https://codeberg.org/team/app.git",
            "FORGEJO_TOKEN",
            "/repos/team/app/pulls/42",
            True,
        ),
    ):
        for k in ("GITHUB_TOKEN", "GH_TOKEN", "GITLAB_TOKEN", "FORGEJO_TOKEN", "GITEA_TOKEN"):
            monkeypatch.delenv(k, raising=False)
        monkeypatch.setenv(env_key, "tok-abc")

        def _fake_run(cmd, *, _remote=remote_url, **kw):
            if cmd[0] == "gh":
                raise AssertionError("gh CLI should not be invoked when REST token is present")
            if "get-url" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=_remote + "\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", _fake_run)
        url = pub.publish(
            workspace_path=str(tmp_path),
            branch_name="batuta/T-1",
            base_branch="main",
            ticket_id="T-1",
            title="Add REST support",
            routing=_routing(),
            attempt_number=1,
            verification_report=_passing_report(),
            dry_run=False,
            draft=draft,
        )
        assert expected_substr in url

    assert len(captured_calls) == 3
    assert captured_calls[0]["json"]["draft"] is True
    assert captured_calls[1]["json"]["title"] == "[T-1] Add REST support"
    assert captured_calls[2]["json"]["title"].startswith("WIP: ")


def test_parse_git_remote_host_precedence_ports_and_dot_git_removal_detection(
    tmp_path: Path, monkeypatch
) -> None:
    from batuta.vcs.git_safe import snapshot_git_metadata, verify_git_metadata_unchanged

    # GITHUB_API_URL / GITLAB_TOKEN must NOT hijack Forgejo or GitLab remotes
    monkeypatch.setenv("GITHUB_API_URL", "https://api.github.com")
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-xyz")

    fj_local = parse_git_remote("http://git.internal:3000/team/service.git")
    assert fj_local.provider == "forgejo"
    assert fj_local.api_base_url == "http://git.internal:3000/api/v1"

    gl_self = parse_git_remote("http://gitlab.internal:8080/org/app.git")
    assert gl_self.provider == "gitlab"
    assert gl_self.api_base_url == "http://gitlab.internal:8080/api/v4"

    # Deleting .git inside sandbox triggers tamper detection
    repo = tmp_path / "repo_del"
    (repo / ".git" / "hooks").mkdir(parents=True)
    (repo / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    snap = snapshot_git_metadata(repo)
    import shutil

    shutil.rmtree(repo / ".git")
    errors = verify_git_metadata_unchanged(repo, snap)
    assert any("deleted or replaced" in e for e in errors)
