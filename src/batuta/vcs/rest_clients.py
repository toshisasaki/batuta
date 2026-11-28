import os
import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote, urlparse

import httpx

VcsProvider = Literal["github", "gitlab", "forgejo"]


@dataclass(frozen=True)
class ParsedGitRemote:
    provider: VcsProvider
    host: str
    repo_slug: str
    api_base_url: str


_SCP_REMOTE_RE = re.compile(r"^(?:[^@]+@)?([^:/]+):(.+)$")


def parse_git_remote(remote_url: str) -> ParsedGitRemote:
    """Parses HTTPS or SSH git remote URLs into provider, host, repo_slug, and API base URL."""
    raw = remote_url.strip()
    scheme = "https"
    port: int | None = None
    if "://" in raw:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
        port = parsed.port
        if parsed.scheme in ("http", "https"):
            scheme = parsed.scheme
        path = parsed.path.lstrip("/")
    else:
        match = _SCP_REMOTE_RE.match(raw)
        if not match:
            raise ValueError(f"Unsupported git remote URL format: {remote_url}")
        host = match.group(1).lower()
        path = match.group(2).lstrip("/")

    path = path.removesuffix(".git")
    repo_slug = path.strip("/")
    if not host or not repo_slug:
        raise ValueError(f"Unable to extract host and repo_slug from: {remote_url}")

    host_with_port = f"{host}:{port}" if port is not None else host
    gh_api_env = os.environ.get("GITHUB_API_URL", "").strip()
    gh_env_host = (urlparse(gh_api_env).hostname or "").lower() if gh_api_env else ""

    if host == "github.com" or host.endswith(".github.com"):
        provider: VcsProvider = "github"
        api_base = (gh_api_env or "https://api.github.com").rstrip("/")
    elif (
        host == "gitlab.com"
        or host.endswith(".gitlab.com")
        or host.startswith("gitlab.")
        or ".gitlab." in host
    ):
        provider = "gitlab"
        api_base = f"{scheme}://{host_with_port}/api/v4"
    elif gh_api_env and gh_env_host and (gh_env_host == host or gh_env_host == f"api.{host}"):
        provider = "github"
        api_base = gh_api_env.rstrip("/")
    else:
        provider = "forgejo"
        api_base = f"{scheme}://{host_with_port}/api/v1"

    return ParsedGitRemote(
        provider=provider,
        host=host_with_port,
        repo_slug=repo_slug,
        api_base_url=api_base,
    )


def _resolve_provider_headers(provider: VcsProvider) -> dict[str, str] | None:
    if provider == "github":
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if not token:
            return None
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        }
    if provider == "gitlab":
        token = os.environ.get("GITLAB_TOKEN")
        return {"PRIVATE-TOKEN": token} if token else None
    token = os.environ.get("FORGEJO_TOKEN") or os.environ.get("GITEA_TOKEN")
    return {"Authorization": f"token {token}"} if token else None


def _post_vcs_json(
    url: str,
    headers: dict[str, str],
    payload: dict[str, object],
    timeout_seconds: float,
) -> dict[str, object]:
    with httpx.Client(timeout=timeout_seconds) as client:
        resp = client.post(url, headers=headers, json=payload)
        resp.raise_for_status()
        return dict(resp.json())


def create_pull_request_via_rest(
    remote_url: str,
    *,
    head_branch: str,
    base_branch: str,
    title: str,
    body: str,
    draft: bool = True,
    timeout_seconds: float = 20.0,
) -> str | None:
    """Creates a PR/MR via native REST API for GitHub, GitLab, or Forgejo when a token is set.

    Returns the created PR/MR web URL, or None if no matching provider token is configured.
    """
    remote = parse_git_remote(remote_url)
    headers = _resolve_provider_headers(remote.provider)
    if headers is None:
        return None

    if remote.provider == "github":
        url = f"{remote.api_base_url}/repos/{remote.repo_slug}/pulls"
        payload: dict[str, object] = {
            "title": title,
            "head": head_branch,
            "base": base_branch,
            "body": body,
            "draft": draft,
        }
        return str(_post_vcs_json(url, headers, payload, timeout_seconds)["html_url"])

    if remote.provider == "gitlab":
        encoded_slug = quote(remote.repo_slug, safe="")
        url = f"{remote.api_base_url}/projects/{encoded_slug}/merge_requests"
        mr_title = f"Draft: {title}" if draft and not title.startswith("Draft:") else title
        payload = {
            "source_branch": head_branch,
            "target_branch": base_branch,
            "title": mr_title,
            "description": body,
        }
        return str(_post_vcs_json(url, headers, payload, timeout_seconds)["web_url"])

    url = f"{remote.api_base_url}/repos/{remote.repo_slug}/pulls"
    pr_title = f"WIP: {title}" if draft and not title.startswith("WIP:") else title
    payload = {
        "title": pr_title,
        "head": head_branch,
        "base": base_branch,
        "body": body,
    }
    return str(_post_vcs_json(url, headers, payload, timeout_seconds)["html_url"])


def create_issue_via_rest(
    remote_or_slug: str,
    *,
    title: str,
    body: str,
    labels: list[str] | None = None,
    timeout_seconds: float = 20.0,
) -> int | None:
    """Creates an issue via GitHub, GitLab, or Forgejo REST API when a matching token is set."""
    if "://" in remote_or_slug or ":" in remote_or_slug:
        remote = parse_git_remote(remote_or_slug)
    else:
        remote = ParsedGitRemote(
            provider="github",
            host="github.com",
            repo_slug=remote_or_slug.strip("/"),
            api_base_url=os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/"),
        )

    headers = _resolve_provider_headers(remote.provider)
    if headers is None:
        return None

    if remote.provider == "gitlab":
        encoded_slug = quote(remote.repo_slug, safe="")
        url = f"{remote.api_base_url}/projects/{encoded_slug}/issues"
        payload: dict[str, object] = {"title": title, "description": body}
        if labels:
            payload["labels"] = ",".join(labels)
        return int(str(_post_vcs_json(url, headers, payload, timeout_seconds)["iid"]))

    url = f"{remote.api_base_url}/repos/{remote.repo_slug}/issues"
    payload = {"title": title, "body": body}
    if labels:
        payload["labels"] = labels
    return int(str(_post_vcs_json(url, headers, payload, timeout_seconds)["number"]))
