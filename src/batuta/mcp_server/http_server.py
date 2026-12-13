import asyncio
import hmac
import json
import logging
import os
import time
from collections import deque
from typing import Any, Literal, Self
from urllib.parse import parse_qs, unquote, urlparse

logger = logging.getLogger(__name__)

from batuta.backlog.github_sync import (
    GitHubIssueSync,
    verify_forgejo_signature,
    verify_github_signature,
    verify_gitlab_token,
)
from batuta.dashboard import load_static_asset
from batuta.gateway.http_limits import (
    DEFAULT_HEADER_TIMEOUT_SECONDS,
    DEFAULT_MAX_BODY_BYTES,
    HttpRequestLimitError,
    read_bounded_http_request,
)
from batuta.governance.auth import ReviewerClaims, ReviewerTokenManager
from batuta.mcp_server.protocol import McpJsonRpcHandler
from batuta.mcp_server.service import BatutaControlService

_ROLE_RANK: dict[str, int] = {
    "operator": 1,
    "reviewer": 2,
    "admin": 3,
}


def _check_role_permission(
    claims: ReviewerClaims | None,
    required: Literal["operator", "reviewer", "admin"],
) -> bool:
    if claims is None:
        return True
    return _ROLE_RANK.get(claims.role, 0) >= _ROLE_RANK[required]


class _AuthRateLimiter:
    """Bounded in-memory per-IP sliding-window rate limiter for failed authentication attempts."""

    def __init__(
        self,
        max_failures: int = 20,
        window_seconds: float = 60.0,
        max_tracked_ips: int = 4096,
    ) -> None:
        self.max_failures = max(1, int(max_failures))
        self.window_seconds = max(1.0, float(window_seconds))
        self.max_tracked_ips = max(16, int(max_tracked_ips))
        self._failures: dict[str, deque[float]] = {}

    def _prune(self, ip: str, now: float) -> deque[float]:
        q = self._failures.get(ip)
        if q is None:
            return deque()
        cutoff = now - self.window_seconds
        while q and q[0] <= cutoff:
            q.popleft()
        if not q:
            self._failures.pop(ip, None)
        return q

    def _sweep_expired(self, now: float) -> None:
        cutoff = now - self.window_seconds
        stale = [ip for ip, q in self._failures.items() if not q or q[-1] <= cutoff]
        for ip in stale:
            self._failures.pop(ip, None)
        if len(self._failures) >= self.max_tracked_ips:
            # Evict oldest-activity IPs to keep memory strictly bounded
            ordered = sorted(
                self._failures.items(),
                key=lambda item: item[1][-1] if item[1] else 0.0,
            )
            excess = len(self._failures) - self.max_tracked_ips + 1
            for ip, _ in ordered[:excess]:
                self._failures.pop(ip, None)

    def retry_after_seconds(self, ip: str, now: float | None = None) -> int | None:
        ts = time.monotonic() if now is None else now
        q = self._prune(ip, ts)
        if len(q) >= self.max_failures:
            return max(1, int((q[0] + self.window_seconds) - ts) + 1)
        return None

    def record_failure(self, ip: str, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        if ip not in self._failures and len(self._failures) >= self.max_tracked_ips:
            self._sweep_expired(ts)
        q = self._failures.get(ip)
        if q is None:
            q = deque()
            self._failures[ip] = q
        cutoff = ts - self.window_seconds
        while q and q[0] <= cutoff:
            q.popleft()
        q.append(ts)

    def reset(self, ip: str) -> None:
        self._failures.pop(ip, None)


class BatutaControlHttpServer:
    """Authenticated async HTTP/1.1 + SSE server hosting MCP, REST APIs, webhooks & Mobile PWA."""

    def __init__(
        self,
        service: BatutaControlService,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        auth_token: str | None = None,
        github_sync: GitHubIssueSync | None = None,
        github_webhook_secret: str | None = None,
        gitlab_webhook_secret: str | None = None,
        forgejo_webhook_secret: str | None = None,
        require_signed_reviewer_tokens: bool = False,
        previous_auth_tokens: list[str] | None = None,
        header_timeout_seconds: float = DEFAULT_HEADER_TIMEOUT_SECONDS,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        max_auth_failures: int = 20,
        auth_window_seconds: float = 60.0,
        trust_proxy_headers: bool = False,
        max_concurrent_connections: int = 256,
        max_sse_subscribers: int = 64,
    ) -> None:
        self.service = service
        self.rpc_handler = McpJsonRpcHandler(service)
        self.host = host
        self.port = port
        self.auth_token = auth_token or os.environ.get("BATUTA_CONTROL_TOKEN") or ""
        env_prev = os.environ.get("BATUTA_CONTROL_PREVIOUS_TOKEN", "")
        self.previous_auth_tokens: list[str] = (
            list(previous_auth_tokens)
            if previous_auth_tokens is not None
            else [t.strip() for t in env_prev.split(",") if t.strip()]
        )
        self.github_sync = github_sync
        self.github_webhook_secret = github_webhook_secret or os.environ.get(
            "BATUTA_GITHUB_WEBHOOK_SECRET", ""
        )
        self.gitlab_webhook_secret = gitlab_webhook_secret or os.environ.get(
            "BATUTA_GITLAB_WEBHOOK_SECRET", ""
        )
        self.forgejo_webhook_secret = forgejo_webhook_secret or os.environ.get(
            "BATUTA_FORGEJO_WEBHOOK_SECRET", ""
        )
        self.require_signed_reviewer_tokens = require_signed_reviewer_tokens
        self.trust_proxy_headers = trust_proxy_headers
        self.header_timeout_seconds = header_timeout_seconds
        self.max_body_bytes = max_body_bytes
        self.max_concurrent_connections = max(1, int(max_concurrent_connections))
        self.max_sse_subscribers = max(1, int(max_sse_subscribers))
        self._auth_rate_limiter = _AuthRateLimiter(
            max_failures=max_auth_failures,
            window_seconds=auth_window_seconds,
        )
        self._token_manager: ReviewerTokenManager | None = (
            ReviewerTokenManager(self.auth_token, previous_secrets=self.previous_auth_tokens)
            if self.auth_token
            else None
        )
        self._token_manager_key: tuple[str, tuple[str, ...]] = (
            self.auth_token,
            tuple(self.previous_auth_tokens),
        )
        self._server: asyncio.AbstractServer | None = None
        self._shutdown_event: asyncio.Event = asyncio.Event()
        self._active_client_tasks: set[asyncio.Task[Any]] = set()
        self._active_sse_tasks: set[asyncio.Task[Any]] = set()
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self.bound_port: int | None = None

    async def start(self) -> None:
        self._shutdown_event = asyncio.Event()
        self._server = await asyncio.start_server(
            self._handle_client, host=self.host, port=self.port
        )
        sockets = list(self._server.sockets or ())
        if sockets:
            self.bound_port = int(sockets[0].getsockname()[1])

    async def stop(self) -> None:
        self._shutdown_event.set()
        for task in list(self._active_sse_tasks):
            task.cancel()
        if self._server is not None:
            self._server.close()
            close_clients = getattr(self._server, "close_clients", None)
            if callable(close_clients):
                close_clients()
            if self._active_sse_tasks:
                await asyncio.gather(*list(self._active_sse_tasks), return_exceptions=True)
            for task in list(self._active_client_tasks):
                if not task.done():
                    task.cancel()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=5.0)
            except TimeoutError:
                pass
            self._server = None
            self.bound_port = None
        if self._background_tasks:
            for bg in list(self._background_tasks):
                bg.cancel()
            await asyncio.gather(*list(self._background_tasks), return_exceptions=True)

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.stop()

    @staticmethod
    def _extract_session_cookie(headers: dict[str, str]) -> str:
        cookie_hdr = headers.get("cookie", "")
        for part in cookie_hdr.split(";"):
            k, _, v = part.strip().partition("=")
            if k.strip() == "batuta_session":
                return v.strip()
        return ""

    def _get_token_manager(self) -> ReviewerTokenManager:
        key = (self.auth_token, tuple(self.previous_auth_tokens))
        if self._token_manager is None or self._token_manager_key != key:
            self._token_manager = ReviewerTokenManager(
                self.auth_token, previous_secrets=self.previous_auth_tokens
            )
            self._token_manager_key = key
        return self._token_manager

    def _verify_supplied_token(self, supplied: str) -> tuple[bool, ReviewerClaims | None]:
        if not self.auth_token or not supplied:
            return False, None
        if supplied.startswith(ReviewerTokenManager.PREFIX):
            try:
                claims = self._get_token_manager().verify_token(
                    supplied, revoked_check=self.service.audit_log.is_token_revoked
                )
                return True, claims
            except PermissionError:
                return False, None
        if not self.require_signed_reviewer_tokens:
            for candidate in (self.auth_token, *self.previous_auth_tokens):
                if hmac.compare_digest(supplied, candidate):
                    return True, None
        return False, None

    @staticmethod
    def _is_same_origin_request(headers: dict[str, str]) -> bool:
        """Validates exact Origin / Referer / Sec-Fetch-Site host match for cookie mutations."""
        host = headers.get("host", "").strip().lower()
        origin = headers.get("origin", "").strip()
        if origin:
            if not host:
                return False
            parsed = urlparse(origin)
            return bool(parsed.scheme in ("http", "https") and parsed.netloc.lower() == host)
        sec_fetch_site = headers.get("sec-fetch-site", "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            return False
        referer = headers.get("referer", "").strip()
        if referer and host:
            parsed_ref = urlparse(referer)
            return bool(
                parsed_ref.scheme in ("http", "https") and parsed_ref.netloc.lower() == host
            )
        return True

    def _resolve_client_ip(self, headers: dict[str, str], writer: asyncio.StreamWriter) -> str:
        if self.trust_proxy_headers:
            xff = headers.get("x-forwarded-for", "").strip()
            if xff:
                # Use the rightmost entry appended by our trusted reverse proxy (not spoofable leftmost)
                last_hop = xff.split(",")[-1].strip()
                if last_hop:
                    return last_hop
        peer = writer.get_extra_info("peername")
        return str(peer[0]) if isinstance(peer, (tuple, list)) and peer else "unknown"

    @staticmethod
    def _parse_json_object(body_bytes: bytes) -> dict[str, Any]:
        try:
            parsed = json.loads(body_bytes.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid JSON body: {exc}") from exc
        if not isinstance(parsed, dict):
            raise TypeError("JSON request body must be an object")
        return parsed

    @staticmethod
    def _extract_path_segment(path: str, prefix: str, suffix: str) -> str | None:
        if not (path.startswith(prefix) and path.endswith(suffix)):
            return None
        if len(path) <= len(prefix) + len(suffix):
            return None
        inner = path[len(prefix) : len(path) - len(suffix)]
        if not inner or "/" in inner:
            return None
        decoded = unquote(inner)
        if not decoded or "/" in decoded or "\\" in decoded or "\x00" in decoded:
            return None
        return decoded

    def _authenticate_request(
        self, headers: dict[str, str], method: str = "GET"
    ) -> tuple[bool, ReviewerClaims | None]:
        if not self.auth_token:
            return False, None
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            return self._verify_supplied_token(auth[7:].strip())
        cookie_tok = self._extract_session_cookie(headers)
        if cookie_tok:
            # Guard cookie-authenticated mutations against cross-site request forgery
            if method != "GET" and not self._is_same_origin_request(headers):
                return False, None
            return self._verify_supplied_token(cookie_tok)
        return False, None

    def _build_session_cookie_header(
        self, headers: dict[str, str], token: str = "", *, clear: bool = False
    ) -> str:
        is_https = headers.get("x-forwarded-proto", "").split(",")[-1].strip().lower() == "https"
        secure_attr = "; Secure" if is_https else ""
        if clear:
            return f"batuta_session=; Max-Age=0; HttpOnly; SameSite=Strict; Path=/{secure_attr}"
        return f"batuta_session={token}; HttpOnly; SameSite=Strict; Path=/{secure_attr}"

    async def _parse_json_or_400(
        self, writer: asyncio.StreamWriter, body_bytes: bytes
    ) -> dict[str, Any] | None:
        try:
            return self._parse_json_object(body_bytes)
        except (ValueError, TypeError) as exc:
            await self._send_json(writer, 400, {"error": str(exc)})
            return None

    async def _handle_webhook(
        self,
        writer: asyncio.StreamWriter,
        provider: Literal["github", "gitlab", "forgejo"],
        headers: dict[str, str],
        body_bytes: bytes,
        client_ip: str = "unknown",
    ) -> None:
        retry_after = self._auth_rate_limiter.retry_after_seconds(client_ip)
        if retry_after is not None:
            await self._send_json(
                writer,
                429,
                {"error": "Too many failed webhook attempts"},
                extra_headers={"Retry-After": str(retry_after)},
            )
            return
        if provider == "github":
            sig_ok = verify_github_signature(
                body_bytes, headers.get("x-hub-signature-256"), self.github_webhook_secret
            )
            err_msg = "Invalid GitHub signature"
            unavail_msg = "GitHub sync not configured"
            event_type = headers.get("x-github-event", "issues")
        elif provider == "gitlab":
            sig_ok = verify_gitlab_token(headers.get("x-gitlab-token"), self.gitlab_webhook_secret)
            err_msg = "Invalid GitLab token"
            unavail_msg = "VCS sync not configured"
            event_type = headers.get("x-gitlab-event", "Issue Hook")
        else:
            fj_sig = headers.get("x-forgejo-signature") or headers.get("x-gitea-signature")
            sig_ok = verify_forgejo_signature(body_bytes, fj_sig, self.forgejo_webhook_secret)
            err_msg = "Invalid Forgejo signature"
            unavail_msg = "VCS sync not configured"
            event_type = headers.get("x-forgejo-event") or headers.get("x-gitea-event") or "issues"

        if not sig_ok:
            self._auth_rate_limiter.record_failure(client_ip)
            await self._send_json(writer, 401, {"error": err_msg})
            return
        self._auth_rate_limiter.reset(client_ip)
        if self.github_sync is None:
            await self._send_json(writer, 503, {"error": unavail_msg})
            return
        payload = await self._parse_json_or_400(writer, body_bytes)
        if payload is None:
            return
        dispatch = {
            "github": self.github_sync.handle_webhook_event,
            "gitlab": self.github_sync.handle_gitlab_webhook_event,
            "forgejo": self.github_sync.handle_forgejo_webhook_event,
        }[provider]
        res = await asyncio.to_thread(dispatch, event_type, payload)
        await self._send_json(writer, 200, res)

    def _is_authorized(self, headers: dict[str, str]) -> bool:
        ok, _ = self._authenticate_request(headers)
        return ok

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        current_task = asyncio.current_task()
        if len(self._active_client_tasks) >= self.max_concurrent_connections:
            try:
                await self._send_json(writer, 503, {"error": "Too many concurrent connections"})
            except Exception:
                pass
            finally:
                try:
                    writer.close()
                    await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
                except Exception:
                    pass
            return
        if current_task is not None:
            self._active_client_tasks.add(current_task)
        try:
            try:
                parsed_req = await read_bounded_http_request(
                    reader,
                    header_timeout_seconds=self.header_timeout_seconds,
                    max_body_bytes=self.max_body_bytes,
                )
            except HttpRequestLimitError as exc:
                await self._send_json(writer, exc.status_code, {"error": exc.message})
                return
            if parsed_req is None:
                return
            method, raw_target, headers, body_bytes = parsed_req
            path, _, query_str = raw_target.partition("?")
            query_params = parse_qs(query_str)
            client_ip = self._resolve_client_ip(headers, writer)

            # Public PWA shell, favicon & health routes
            static_assets = {
                "/": "index.html",
                "/manifest.webmanifest": "manifest.webmanifest",
                "/sw.js": "sw.js",
                "/icon.svg": "icon.svg",
            }
            if method == "GET" and path in static_assets:
                data, ctype = load_static_asset(static_assets[path])
                extra_hdrs = {"Cache-Control": "no-cache"} if path in ("/", "/sw.js") else None
                await self._send_bytes(writer, 200, data, ctype, extra_headers=extra_hdrs)
                return
            if method == "GET" and path == "/favicon.ico":
                await self._send_bytes(writer, 204, b"", "image/x-icon")
                return
            if method == "GET" and path == "/healthz":
                await self._send_json(writer, 200, {"status": "ok", "service": "batuta-control"})
                return

            if method == "POST" and path == "/api/v1/auth/session":
                retry_after = self._auth_rate_limiter.retry_after_seconds(client_ip)
                if retry_after is not None:
                    await self._send_json(
                        writer,
                        429,
                        {"error": "Too many failed authentication attempts"},
                        extra_headers={"Retry-After": str(retry_after)},
                    )
                    return
                body = await self._parse_json_or_400(writer, body_bytes)
                if body is None:
                    return
                supplied_tok = str(body.get("token") or "").strip()
                ok, session_claims = await asyncio.to_thread(
                    self._verify_supplied_token, supplied_tok
                )
                if not ok:
                    self._auth_rate_limiter.record_failure(client_ip)
                    await self._send_json(writer, 401, {"error": "Invalid credentials"})
                    return
                self._auth_rate_limiter.reset(client_ip)
                await self._send_json(
                    writer,
                    200,
                    {
                        "authenticated": True,
                        "sub": session_claims.sub if session_claims else "master",
                        "role": session_claims.role if session_claims else "admin",
                    },
                    extra_headers={
                        "Set-Cookie": self._build_session_cookie_header(headers, supplied_tok)
                    },
                )
                return

            if method == "POST" and path == "/api/v1/auth/logout":
                if self._extract_session_cookie(headers) and not self._is_same_origin_request(
                    headers
                ):
                    await self._send_json(writer, 403, {"error": "Cross-site logout rejected"})
                    return
                await self._send_json(
                    writer,
                    200,
                    {"authenticated": False},
                    extra_headers={
                        "Set-Cookie": self._build_session_cookie_header(headers, clear=True)
                    },
                )
                return

            webhook_providers: dict[str, Literal["github", "gitlab", "forgejo"]] = {
                "/webhooks/github": "github",
                "/webhooks/gitlab": "gitlab",
                "/webhooks/forgejo": "forgejo",
            }
            if method == "POST" and path in webhook_providers:
                await self._handle_webhook(
                    writer, webhook_providers[path], headers, body_bytes, client_ip=client_ip
                )
                return

            # All MCP, SSE, and /api/v1/* routes require Bearer token or HttpOnly session cookie
            retry_after = self._auth_rate_limiter.retry_after_seconds(client_ip)
            if retry_after is not None:
                await self._send_json(
                    writer,
                    429,
                    {"error": "Too many failed authentication attempts"},
                    extra_headers={"Retry-After": str(retry_after)},
                )
                return
            authorized, claims = await asyncio.to_thread(
                self._authenticate_request, headers, method
            )
            if not authorized:
                has_supplied_creds = bool(
                    headers.get("authorization", "").strip()
                    or self._extract_session_cookie(headers)
                )
                if has_supplied_creds:
                    self._auth_rate_limiter.record_failure(client_ip)
                await self._send_json(writer, 401, {"error": "Unauthorized"})
                return
            self._auth_rate_limiter.reset(client_ip)

            if method == "GET" and path == "/api/v1/auth/session":
                await self._send_json(
                    writer,
                    200,
                    {
                        "authenticated": True,
                        "auth_mode": "signed_token" if claims is not None else "master",
                        "reviewer_identity": claims.sub if claims is not None else "",
                        "role": claims.role if claims is not None else "admin",
                    },
                )
                return

            if method == "POST" and path == "/mcp":
                try:
                    req_json = self._parse_json_object(body_bytes)
                except (ValueError, TypeError) as exc:
                    await self._send_json(
                        writer,
                        400,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32700, "message": str(exc)},
                        },
                    )
                    return
                if claims is not None and req_json.get("method") == "tools/call":
                    raw_params = req_json.get("params")
                    if raw_params is not None and not isinstance(raw_params, dict):
                        await self._send_json(
                            writer,
                            200,
                            {
                                "jsonrpc": "2.0",
                                "id": req_json.get("id"),
                                "error": {"code": -32602, "message": "params must be an object"},
                            },
                        )
                        return
                    params = dict(raw_params or {})
                    raw_args = params.get("arguments")
                    if raw_args is not None and not isinstance(raw_args, dict):
                        await self._send_json(
                            writer,
                            200,
                            {
                                "jsonrpc": "2.0",
                                "id": req_json.get("id"),
                                "error": {
                                    "code": -32602,
                                    "message": "params.arguments must be an object",
                                },
                            },
                        )
                        return
                    tool_name = str(params.get("name") or "")
                    args = dict(raw_args or {})
                    if tool_name == "submit_human_decision" and not _check_role_permission(
                        claims, "reviewer"
                    ):
                        await self._send_json(
                            writer,
                            200,
                            {
                                "jsonrpc": "2.0",
                                "id": req_json.get("id"),
                                "error": {
                                    "code": -32003,
                                    "message": "Insufficient token role: reviewer or admin required",
                                },
                            },
                        )
                        return
                    if tool_name == "review_knowledge_entry":
                        req_role: Literal["reviewer", "admin"] = (
                            "admin" if str(args.get("action") or "") == "PRUNE" else "reviewer"
                        )
                        if not _check_role_permission(claims, req_role):
                            await self._send_json(
                                writer,
                                200,
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_json.get("id"),
                                    "error": {
                                        "code": -32003,
                                        "message": f"Insufficient token role: {req_role} required",
                                    },
                                },
                            )
                            return
                    if tool_name in ("submit_human_decision", "review_knowledge_entry"):
                        args["reviewer_identity"] = claims.sub
                        params["arguments"] = args
                        req_json["params"] = params
                resp_json = await self.rpc_handler.ahandle_message(req_json)
                if resp_json is None:
                    await self._send_bytes(writer, 202, b"", "application/json")
                else:
                    await self._send_json(writer, 200, resp_json)
                return

            if method == "GET" and path == "/sse":
                snapshot_only = (
                    query_params.get("once", ["0"])[0] == "1"
                    or headers.get("x-sse-mode", "").lower() == "snapshot"
                )
                if snapshot_only:
                    pending = await self.service.acall_tool("list_pending_approvals", {})
                    initial_events = (
                        "event: endpoint\ndata: /mcp\n\n"
                        f"event: hitl_interrupt\ndata: {json.dumps(pending)}\n\n"
                    ).encode()
                    head = (
                        "HTTP/1.1 200 OK\r\n"
                        "Content-Type: text/event-stream\r\n"
                        "Cache-Control: no-cache\r\n"
                        "X-Accel-Buffering: no\r\n"
                        "X-Content-Type-Options: nosniff\r\n"
                        f"Content-Length: {len(initial_events)}\r\n"
                        "Connection: close\r\n\r\n"
                    ).encode("latin-1")
                    writer.write(head + initial_events)
                    await asyncio.wait_for(writer.drain(), timeout=10.0)
                    return

                if len(self._active_sse_tasks) >= self.max_sse_subscribers:
                    await self._send_json(writer, 503, {"error": "Too many active SSE streams"})
                    return

                # Subscribe BEFORE fetching initial snapshot to eliminate TOCTOU dropped events
                queue = self.service.subscribe_events()
                if current_task is not None:
                    self._active_sse_tasks.add(current_task)
                try:
                    pending = await self.service.acall_tool("list_pending_approvals", {})
                    initial_events = (
                        "event: endpoint\ndata: /mcp\n\n"
                        f"event: hitl_interrupt\ndata: {json.dumps(pending)}\n\n"
                    ).encode()
                    head = (
                        "HTTP/1.1 200 OK\r\n"
                        "Content-Type: text/event-stream\r\n"
                        "Cache-Control: no-cache\r\n"
                        "X-Accel-Buffering: no\r\n"
                        "X-Content-Type-Options: nosniff\r\n"
                        "Connection: keep-alive\r\n\r\n"
                    ).encode("latin-1")
                    writer.write(head + initial_events)
                    await asyncio.wait_for(writer.drain(), timeout=10.0)

                    while not self._shutdown_event.is_set():
                        # Re-check reviewer token expiration & revocation on live SSE streams
                        if claims is not None:
                            if time.time() >= claims.exp:
                                break
                            if claims.jti:
                                revoked = await asyncio.to_thread(
                                    self.service.audit_log.is_token_revoked, claims.jti
                                )
                                if revoked:
                                    break
                        try:
                            evt = await asyncio.wait_for(queue.get(), timeout=15.0)
                            safe_evt = (
                                str(evt.get("event") or "message")
                                .replace("\r", "")
                                .replace("\n", "")
                            )
                            try:
                                serialized = json.dumps(evt.get("data"), default=str)
                            except Exception:
                                serialized = "{}"
                            frame = f"event: {safe_evt}\ndata: {serialized}\n\n".encode()
                            writer.write(frame)
                        except TimeoutError:
                            writer.write(b": keepalive\n\n")
                        await asyncio.wait_for(writer.drain(), timeout=10.0)
                except (ConnectionError, OSError, TimeoutError, asyncio.CancelledError):
                    pass
                finally:
                    if current_task is not None:
                        self._active_sse_tasks.discard(current_task)
                    self.service.unsubscribe_events(queue)
                return

            if method == "GET" and path == "/api/v1/tickets":
                raw_limit = query_params.get("limit", ["100"])[0]
                raw_status = (query_params.get("status", [""])[0] or "").strip() or None
                try:
                    limit_val = max(1, min(int(raw_limit), 200))
                except ValueError:
                    limit_val = 100
                await self._send_json(
                    writer,
                    200,
                    await self.service.alist_tickets(status=raw_status, limit=limit_val),
                )
                return

            audit_ticket_id = (
                self._extract_path_segment(path, "/api/v1/tickets/", "/audit-bundle")
                if method == "GET"
                else None
            )
            if audit_ticket_id is not None:
                bundle = await self.service.aread_resource(
                    f"workflow://tickets/{audit_ticket_id}/audit-bundle"
                )
                await self._send_json(writer, 200, bundle)
                return

            if method == "GET" and path == "/api/v1/overview":
                await self._send_json(writer, 200, await self.service.aget_overview())
                return

            if method == "GET" and path == "/api/v1/decisions":
                raw_limit = query_params.get("limit", ["50"])[0]
                try:
                    limit_val = max(1, min(int(raw_limit), 200))
                except ValueError:
                    limit_val = 50
                await self._send_json(
                    writer, 200, await self.service.aget_decisions(limit=limit_val)
                )
                return

            if method == "GET" and path == "/api/v1/activity":
                await self._send_json(writer, 200, self.service.get_activity_snapshot())
                return

            if method == "GET" and path == "/api/v1/executions":
                raw_limit = query_params.get("limit", ["30"])[0]
                try:
                    limit_val = max(1, min(int(raw_limit), 100))
                except ValueError:
                    limit_val = 30
                await self._send_json(
                    writer, 200, await self.service.alist_executions(limit=limit_val)
                )
                return

            exec_diff_tid = (
                self._extract_path_segment(path, "/api/v1/executions/", "/diff")
                if method == "GET"
                else None
            )
            if exec_diff_tid is not None:
                await self._send_json(
                    writer, 200, await self.service.aget_live_workspace_diff(exec_diff_tid)
                )
                return

            if method == "GET" and path.startswith("/api/v1/executions/"):
                exec_tid = unquote(path.removeprefix("/api/v1/executions/"))
                if exec_tid and "/" not in exec_tid:
                    raw_since = query_params.get("since_seq", ["0"])[0]
                    try:
                        since_val = max(0, int(raw_since))
                    except ValueError:
                        since_val = 0
                    await self._send_json(
                        writer,
                        200,
                        await self.service.aget_execution_detail(exec_tid, since_seq=since_val),
                    )
                    return

            if method == "GET" and path == "/api/v1/approvals":
                await self._send_json(
                    writer, 200, await self.service.acall_tool("list_pending_approvals", {})
                )
                return

            if method == "GET" and path.startswith("/api/v1/interrupts/"):
                thread_id = self._extract_path_segment(path, "/api/v1/interrupts/", "")
                if not thread_id:
                    await self._send_json(writer, 404, {"error": f"Not found: {method} {path}"})
                    return
                try:
                    ctx = await self.service.acall_tool(
                        "get_interrupt_context", {"thread_id": thread_id, "modality": "mobile"}
                    )
                    await self._send_json(writer, 200, ctx)
                except KeyError as exc:
                    await self._send_json(writer, 404, {"error": str(exc)})
                return

            decide_thread_id = (
                self._extract_path_segment(path, "/api/v1/approvals/", "/decide")
                if method == "POST"
                else None
            )
            if decide_thread_id is not None:
                if not _check_role_permission(claims, "reviewer"):
                    await self._send_json(
                        writer,
                        403,
                        {"error": "Insufficient token role: reviewer or admin required"},
                    )
                    return
                body = await self._parse_json_or_400(writer, body_bytes)
                if body is None:
                    return
                body["thread_id"] = decide_thread_id
                if claims is not None:
                    body["reviewer_identity"] = claims.sub
                async_mode = query_params.get("async", ["0"])[0] in ("1", "true", "yes")
                if async_mode:
                    if decide_thread_id in self.service._resuming_threads:
                        await self._send_json(
                            writer,
                            409,
                            {
                                "error": f"Decision resume already in progress for {decide_thread_id}"
                            },
                        )
                        return
                    try:
                        # Validate payload synchronously before accepting
                        self.service._validate_and_build_decision(body)
                    except ValueError as exc:
                        await self._send_json(writer, 400, {"error": str(exc)})
                        return

                    async def _bg_resume(payload: dict[str, Any]) -> None:
                        try:
                            await self.service.acall_tool("submit_human_decision", payload)
                        except Exception as bg_exc:
                            logger.warning("Background HITL resume failed: %s", bg_exc)

                    task = asyncio.create_task(_bg_resume(dict(body)))
                    self._background_tasks.add(task)
                    task.add_done_callback(self._background_tasks.discard)
                    await self._send_json(
                        writer,
                        202,
                        {"accepted": True, "thread_id": decide_thread_id},
                    )
                    return
                try:
                    res = await self.service.acall_tool("submit_human_decision", body)
                    await self._send_json(writer, 200, res)
                except RuntimeError as exc:
                    if "already in progress" in str(exc):
                        await self._send_json(writer, 409, {"error": str(exc)})
                    else:
                        raise
                except ValueError as exc:
                    await self._send_json(writer, 400, {"error": str(exc)})
                return

            if method == "POST" and path in ("/api/v1/features", "/api/v1/workers/preempt"):
                tool_name = (
                    "inject_priority_feature"
                    if path == "/api/v1/features"
                    else "pause_or_preempt_worker"
                )
                body = await self._parse_json_or_400(writer, body_bytes)
                if body is None:
                    return
                try:
                    res = await self.service.acall_tool(tool_name, body)
                    await self._send_json(writer, 200, res)
                except (ValueError, TypeError) as exc:
                    await self._send_json(writer, 400, {"error": str(exc)})
                return

            if method == "GET" and path in ("/api/v1/backlog", "/api/v1/knowledge/status"):
                res_uri = (
                    "workflow://backlog/queue"
                    if path == "/api/v1/backlog"
                    else "knowledge://store/status"
                )
                await self._send_json(writer, 200, await self.service.aread_resource(res_uri))
                return

            review_entry_id = (
                self._extract_path_segment(path, "/api/v1/knowledge/", "/review")
                if method == "POST"
                else None
            )
            if review_entry_id is not None:
                body = await self._parse_json_or_400(writer, body_bytes)
                if body is None:
                    return
                req_k_role: Literal["reviewer", "admin"] = (
                    "admin" if str(body.get("action") or "") == "PRUNE" else "reviewer"
                )
                if not _check_role_permission(claims, req_k_role):
                    await self._send_json(
                        writer,
                        403,
                        {"error": f"Insufficient token role: {req_k_role} required"},
                    )
                    return
                body["entry_id"] = review_entry_id
                if claims is not None:
                    body["reviewer_identity"] = claims.sub
                try:
                    res = await self.service.acall_tool("review_knowledge_entry", body)
                    await self._send_json(writer, 200, res)
                except KeyError as exc:
                    await self._send_json(writer, 404, {"error": str(exc)})
                except ValueError as exc:
                    await self._send_json(writer, 400, {"error": str(exc)})
                return

            if method == "GET" and path == "/api/v1/telemetry/summary":
                metrics_obj = await asyncio.to_thread(
                    self.service.telemetry_store.get_dashboard_metrics
                )
                await self._send_json(writer, 200, metrics_obj.model_dump())
                return

            await self._send_json(writer, 404, {"error": f"Not found: {method} {path}"})
        except Exception:
            logger.exception("Unhandled error in BatutaControlHttpServer")
            try:
                await self._send_json(writer, 500, {"error": "Internal server error"})
            except Exception:
                pass
        finally:
            if current_task is not None:
                self._active_client_tasks.discard(current_task)
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=5.0)
            except Exception:
                transport = getattr(writer, "transport", None)
                if transport is not None:
                    transport.abort()

    @staticmethod
    async def _send_bytes(
        writer: asyncio.StreamWriter,
        status_code: int,
        body: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        reasons = {
            200: "OK",
            202: "Accepted",
            204: "No Content",
            400: "Bad Request",
            401: "Unauthorized",
            403: "Forbidden",
            404: "Not Found",
            408: "Request Timeout",
            409: "Conflict",
            413: "Payload Too Large",
            414: "URI Too Long",
            429: "Too Many Requests",
            431: "Request Header Fields Too Large",
            500: "Internal Server Error",
            501: "Not Implemented",
            503: "Service Unavailable",
        }
        reason = reasons.get(status_code, "Unknown")
        header_lines = [
            f"HTTP/1.1 {status_code} {reason}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
            "X-Content-Type-Options: nosniff",
            "X-Frame-Options: DENY",
            "Referrer-Policy: no-referrer",
        ]
        if content_type.startswith("text/html"):
            header_lines.append(
                "Content-Security-Policy: default-src 'self'; "
                "script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'"
            )
        if extra_headers:
            for k, v in extra_headers.items():
                header_lines.append(f"{k}: {v}")
        header_lines.append("Connection: close")
        head = ("\r\n".join(header_lines) + "\r\n\r\n").encode("latin-1")
        writer.write(head + body)
        await asyncio.wait_for(writer.drain(), timeout=10.0)

    @classmethod
    async def _send_json(
        cls,
        writer: asyncio.StreamWriter,
        status_code: int,
        body: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        encoded = json.dumps(body).encode("utf-8")
        await cls._send_bytes(
            writer, status_code, encoded, "application/json", extra_headers=extra_headers
        )
