"""Shared security primitives for path containment, outbound URL validation, and CLI arg safety."""

from __future__ import annotations

import ipaddress
import os
import socket
from pathlib import Path
from urllib.parse import urlparse


def resolve_repo_path(
    root: str | Path,
    rel_path: str,
    *,
    allow_git: bool = False,
    reject_symlinks: bool = False,
) -> Path:
    """Resolves a relative path strictly inside *root*.

    Raises ``ValueError`` if *rel_path* is empty, absolute, escapes *root*, targets *root*
    itself, traverses a ``.git`` directory (unless ``allow_git=True``), or traverses/targets
    a symlink when ``reject_symlinks=True``.
    """
    raw = str(rel_path or "").strip()
    if not raw or "\x00" in raw:
        raise ValueError(f"Unsafe repository path rejected: {rel_path!r}")

    norm = raw.replace("\\", "/")
    if norm.startswith("/") or (len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha()):
        raise ValueError(f"Absolute path rejected: {rel_path!r}")

    rel = Path(norm)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"Path traversal rejected: {rel_path!r}")

    root_res = Path(root).resolve()

    if reject_symlinks:
        probe = root_res
        for part in rel.parts:
            probe = probe / part
            if probe.is_symlink():
                raise ValueError(f"Symlink path rejected: {rel_path!r}")

    candidate = (root_res / rel).resolve()
    if candidate == root_res or not candidate.is_relative_to(root_res):
        raise ValueError(f"Path escapes repository root: {rel_path!r}")

    rel_resolved = candidate.relative_to(root_res)
    if not allow_git and any(part.lower() == ".git" for part in rel_resolved.parts):
        raise ValueError(f"Access to .git metadata path rejected: {rel_path!r}")

    return candidate


def _is_disallowed_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str.split("%", 1)[0])
    except ValueError:
        return False
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_outbound_url(
    url: str,
    *,
    allow_http: bool = False,
    allow_private_ips: bool = False,
    allowed_hosts: set[str] | None = None,
) -> str:
    """Validates an outbound HTTP(S) URL against SSRF and cleartext scheme risks."""
    raw = str(url or "").strip()
    if not raw or any(c in raw for c in ("\r", "\n", "\x00")):
        raise ValueError(f"Invalid outbound URL: {url!r}")

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    allowed_schemes = ("https", "http") if allow_http else ("https",)
    if scheme not in allowed_schemes:
        raise ValueError(
            f"Disallowed URL scheme {scheme!r} for outbound request (allowed: {allowed_schemes})"
        )

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError(f"Outbound URL missing hostname: {url!r}")

    if allowed_hosts is not None:
        normalized_allow = {h.strip().lower().rstrip(".") for h in allowed_hosts if h.strip()}
        if host not in normalized_allow:
            raise ValueError(f"Outbound host {host!r} is not in allowlist")

    if not allow_private_ips:
        if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
            raise ValueError(f"Outbound loopback hostname rejected: {host!r}")

        if _is_disallowed_ip(host):
            raise ValueError(f"Outbound private/loopback/metadata IP rejected: {host!r}")

        try:
            infos = socket.getaddrinfo(host, parsed.port or (443 if scheme == "https" else 80))
        except socket.gaierror:
            infos = []
        for info in infos:
            sockaddr = info[4]
            if sockaddr and _is_disallowed_ip(str(sockaddr[0])):
                raise ValueError(
                    f"Outbound host {host!r} resolves to disallowed private/internal IP "
                    f"{sockaddr[0]!r}"
                )

    return raw


def allow_insecure_outbound_env(env_var: str = "BATUTA_ALLOW_INSECURE_OUTBOUND") -> bool:
    """Returns True when operator explicitly opts into HTTP/private-IP outbound targets."""
    return os.environ.get(env_var, "").strip().lower() in {"1", "true", "yes", "on"}


def validate_cli_arg(value: str, *, name: str = "argument") -> str:
    """Rejects CLI option-injection values (leading '-', null bytes, or newlines)."""
    raw = str(value or "").strip()
    if not raw:
        raise ValueError(f"Empty {name} rejected")
    if raw.startswith("-"):
        raise ValueError(f"Unsafe {name} starting with '-': {raw!r}")
    if any(ch in raw for ch in ("\x00", "\r", "\n")):
        raise ValueError(f"Unsafe control character in {name}: {raw!r}")
    return raw
