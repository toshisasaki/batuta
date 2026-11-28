import asyncio
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import MemorySaver

from batuta.backlog.scheduler import DualTrackScheduler
from batuta.backlog.store import BacklogStore
from batuta.gateway.model_registry import ModelRegistry
from batuta.gateway.proxy import ModelGatewayProxy
from batuta.governance.audit_log import GovernanceAuditLog
from batuta.graph.workflow import WorkflowDependencies, build_workflow_graph
from batuta.knowledge.store import KnowledgeStore
from batuta.mcp_server.http_server import BatutaControlHttpServer
from batuta.mcp_server.service import BatutaControlService
from batuta.sandbox.manager import SandboxManager
from batuta.telemetry.store import TelemetryStore
from batuta.triage.router import TriageRouterAgent
from batuta.vcs.pr_publisher import DraftPRPublisher
from batuta.verification.gate_runner import VerificationGateRunner
from batuta.workers.coding_harness import HeadlessCodingHarness


def _build_control_service(tmp_path: Path) -> BatutaControlService:
    registry = ModelRegistry("config/models.yaml")
    backlog = BacklogStore(tmp_path / "b.db")
    telemetry = TelemetryStore(tmp_path / "t.db")
    audit = GovernanceAuditLog(tmp_path / "a.db")
    kstore = KnowledgeStore(tmp_path / "k")
    scheduler = DualTrackScheduler(backlog, TriageRouterAgent(registry, dry_run=True))
    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=kstore,
        sandbox_manager=SandboxManager("config/sandbox.yaml", dry_run=True),
        coding_harness=HeadlessCodingHarness(),
        gate_runner=VerificationGateRunner(max_configured_rank=registry.max_rank),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        telemetry_store=telemetry,
        audit_log=audit,
    )
    graph = build_workflow_graph(deps, checkpointer=MemorySaver())
    return BatutaControlService(
        graph=graph,
        backlog_store=backlog,
        scheduler=scheduler,
        knowledge_store=kstore,
        telemetry_store=telemetry,
        audit_log=audit,
    )


async def _raw_http(port: int, payload: bytes) -> str:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        if payload:
            writer.write(payload)
            await writer.drain()
        data = await asyncio.wait_for(reader.read(4096), timeout=3.0)
        return data.decode("latin-1", errors="replace")
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
async def test_http_server_and_proxy_enforce_body_header_and_timeout_limits(tmp_path: Path) -> None:
    service = _build_control_service(tmp_path)
    async with BatutaControlHttpServer(
        service,
        host="127.0.0.1",
        port=0,
        auth_token="secret-token",
        header_timeout_seconds=0.2,
        max_body_bytes=1024,
    ) as server:
        assert server.bound_port is not None

        # 1. Oversized Content-Length rejected with 413 pre-auth without reading body
        resp_413 = await _raw_http(
            server.bound_port,
            b"POST /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Length: 99999999\r\n\r\n",
        )
        assert "413 Payload Too Large" in resp_413

        # 2. Header count flood (>64) rejected with 431
        flood_headers = "".join(f"X-H-{i}: val\r\n" for i in range(70)).encode()
        resp_431 = await _raw_http(
            server.bound_port,
            b"GET /healthz HTTP/1.1\r\n" + flood_headers + b"\r\n",
        )
        assert "431 Request Header Fields Too Large" in resp_431

        # 3. Slowloris partial header times out with 408
        resp_408 = await _raw_http(server.bound_port, b"GET /healthz HTTP/1.1\r\n")
        assert "408 Request Timeout" in resp_408

    # 4. Sandbox ModelGatewayProxy enforces identical 413 bound
    registry = ModelRegistry("config/models.yaml")
    async with ModelGatewayProxy(
        registry, socket_dir=None, tcp_port=0, max_body_bytes=512
    ) as proxy:
        assert proxy.bound_tcp_port is not None
        proxy_413 = await _raw_http(
            proxy.bound_tcp_port,
            b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: 4096\r\n\r\n",
        )
        assert "413 Payload Too Large" in proxy_413


@pytest.mark.asyncio
async def test_security_headers_cookie_session_key_rotation_and_token_revocation(
    tmp_path: Path,
) -> None:
    import httpx

    from batuta.governance.auth import ReviewerTokenManager

    service = _build_control_service(tmp_path)
    old_secret = "old-signing-secret"
    new_secret = "new-signing-secret"

    old_mgr = ReviewerTokenManager(old_secret, key_id="k1")
    old_tok = old_mgr.issue_token("alice@corp", role="reviewer", ttl_seconds=3600)
    old_claims = old_mgr.verify_token(old_tok)
    assert old_claims.jti.startswith("jti-")
    assert old_claims.kid == "k1"

    async with BatutaControlHttpServer(
        service,
        host="127.0.0.1",
        port=0,
        auth_token=new_secret,
        previous_auth_tokens=[old_secret],
        require_signed_reviewer_tokens=True,
    ) as server:
        assert server.bound_port is not None
        base = f"http://127.0.0.1:{server.bound_port}"
        async with httpx.AsyncClient(base_url=base) as client:
            # 1. PWA shell emits CSP, X-Frame-Options, X-Content-Type-Options
            r_home = await client.get("/")
            assert r_home.status_code == 200
            assert r_home.headers.get("x-frame-options") == "DENY"
            assert r_home.headers.get("x-content-type-options") == "nosniff"
            assert "default-src 'self'" in (r_home.headers.get("content-security-policy") or "")

            # 2. Key rotation accepts token signed with previous secret via HttpOnly session cookie
            r_login = await client.post("/api/v1/auth/session", json={"token": old_tok})
            assert r_login.status_code == 200
            set_cookie = r_login.headers.get("set-cookie", "")
            assert "HttpOnly" in set_cookie
            assert "SameSite=Strict" in set_cookie

            r_approvals = await client.get("/api/v1/approvals")
            assert r_approvals.status_code == 200

            # 3. Revoking token by jti immediately rejects further requests
            service.audit_log.revoke_token(old_claims.jti, revoked_by="sec-admin", reason="test")
            r_after_revoke = await client.get(
                "/api/v1/approvals", headers={"Authorization": f"Bearer {old_tok}"}
            )
            assert r_after_revoke.status_code == 401


@pytest.mark.asyncio
async def test_inbound_gitlab_and_forgejo_webhooks(tmp_path: Path) -> None:
    import hashlib
    import hmac
    import json

    import httpx

    from batuta.backlog.github_sync import GitHubIssueSync

    service = _build_control_service(tmp_path)
    sync = GitHubIssueSync(scheduler=service.scheduler, repo_path=tmp_path)

    async with BatutaControlHttpServer(
        service,
        host="127.0.0.1",
        port=0,
        auth_token="master",
        github_sync=sync,
        gitlab_webhook_secret="gl-secret",
        forgejo_webhook_secret="fj-secret",
    ) as server:
        assert server.bound_port is not None
        base = f"http://127.0.0.1:{server.bound_port}"
        async with httpx.AsyncClient(base_url=base) as client:
            # 1. GitLab invalid token -> 401
            bad_gl = await client.post(
                "/webhooks/gitlab",
                headers={"X-Gitlab-Token": "wrong"},
                json={"object_kind": "issue"},
            )
            assert bad_gl.status_code == 401

            # 2. GitLab Issue Hook -> enqueues GL-12 on Track A
            gl_issue = await client.post(
                "/webhooks/gitlab",
                headers={"X-Gitlab-Token": "gl-secret", "X-Gitlab-Event": "Issue Hook"},
                json={
                    "object_kind": "issue",
                    "object_attributes": {
                        "iid": 12,
                        "action": "open",
                        "title": "Add OAuth PKCE",
                        "description": "Target files: `src/auth.py`",
                    },
                    "labels": [{"title": "type:feature"}],
                },
            )
            assert gl_issue.status_code == 200
            gl_data = gl_issue.json()
            assert gl_data["handled"] is True
            assert gl_data["provider"] == "gitlab"
            assert gl_data["ticket_id"] == "GL-12"

            # 3. GitLab Merge Request Hook -> marks GL-12 MERGED
            gl_mr = await client.post(
                "/webhooks/gitlab",
                headers={"X-Gitlab-Token": "gl-secret", "X-Gitlab-Event": "Merge Request Hook"},
                json={
                    "object_kind": "merge_request",
                    "object_attributes": {
                        "iid": 5,
                        "action": "merge",
                        "state": "merged",
                        "title": "[GL-12] Add OAuth PKCE",
                        "source_branch": "batuta/GL-12",
                        "merge_commit_sha": "abc123",
                    },
                },
            )
            assert gl_mr.status_code == 200
            assert gl_mr.json()["event"] == "merge_request_merged"
            t_gl = service.backlog_store.get_ticket("GL-12")
            assert t_gl is not None and t_gl.status == "MERGED"

            # 4. Forgejo signed issue webhook -> 200; bad sig -> 401
            fj_body = json.dumps(
                {
                    "action": "opened",
                    "issue": {
                        "number": 77,
                        "title": "Fix nil pointer",
                        "body": "Target files: `cmd/main.go`",
                        "labels": [{"name": "type:bug"}, {"name": "agent:queued"}],
                    },
                }
            ).encode()
            fj_sig = hmac.new(b"fj-secret", fj_body, hashlib.sha256).hexdigest()

            bad_fj = await client.post(
                "/webhooks/forgejo",
                headers={"X-Forgejo-Signature": "deadbeef", "X-Forgejo-Event": "issues"},
                content=fj_body,
            )
            assert bad_fj.status_code == 401

            ok_fj = await client.post(
                "/webhooks/forgejo",
                headers={"X-Forgejo-Signature": fj_sig, "X-Forgejo-Event": "issues"},
                content=fj_body,
            )
            assert ok_fj.status_code == 200
            assert ok_fj.json()["handled"] is True
            assert ok_fj.json()["provider"] == "forgejo"


@pytest.mark.asyncio
async def test_auth_rate_limiter_throttles_brute_force_with_429_and_retry_after(
    tmp_path: Path,
) -> None:
    import httpx

    service = _build_control_service(tmp_path)
    async with BatutaControlHttpServer(
        service,
        host="127.0.0.1",
        port=0,
        auth_token="valid-secret",
        max_auth_failures=3,
        auth_window_seconds=60.0,
    ) as server:
        assert server.bound_port is not None
        base = f"http://127.0.0.1:{server.bound_port}"
        async with httpx.AsyncClient(base_url=base) as client:
            # 2 failures + 1 success resets the counter before lockout
            assert (
                await client.post("/api/v1/auth/session", json={"token": "bad1"})
            ).status_code == 401
            assert (
                await client.post("/api/v1/auth/session", json={"token": "bad2"})
            ).status_code == 401
            assert (
                await client.post("/api/v1/auth/session", json={"token": "valid-secret"})
            ).status_code == 200

            # 3 consecutive failures trigger 429 Too Many Requests with Retry-After
            for idx in range(3):
                r = await client.post("/api/v1/auth/session", json={"token": f"wrong-{idx}"})
                assert r.status_code == 401

            r_limited = await client.post("/api/v1/auth/session", json={"token": "valid-secret"})
            assert r_limited.status_code == 429
            assert int(r_limited.headers.get("retry-after", "0")) >= 1

            # Bearer API endpoints are also throttled for the locked-out client IP
            r_api_limited = await client.get(
                "/api/v1/approvals", headers={"Authorization": "Bearer valid-secret"}
            )
            assert r_api_limited.status_code == 429
            assert int(r_api_limited.headers.get("retry-after", "0")) >= 1


@pytest.mark.asyncio
async def test_csrf_strict_origin_non_ascii_token_http_framing_and_trust_proxy_headers(
    tmp_path: Path,
) -> None:
    import httpx

    service = _build_control_service(tmp_path)
    async with BatutaControlHttpServer(
        service,
        host="127.0.0.1",
        port=0,
        auth_token="valid-secret",
        max_auth_failures=2,
        trust_proxy_headers=True,
    ) as server:
        assert server.bound_port is not None
        base = f"http://127.0.0.1:{server.bound_port}"

        # 1. Duplicate Content-Length -> 400; Transfer-Encoding: chunked -> 501; >64KiB line -> 414
        r_dup_cl = await _raw_http(
            server.bound_port,
            b"POST /api/v1/auth/session HTTP/1.1\r\nHost: localhost\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\n{}",
        )
        assert "400 Bad Request" in r_dup_cl

        r_chunked = await _raw_http(
            server.bound_port,
            b"POST /api/v1/auth/session HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
        )
        assert "501 Not Implemented" in r_chunked

        r_huge_line = await _raw_http(
            server.bound_port,
            b"GET /" + (b"a" * 70000) + b" HTTP/1.1\r\nHost: localhost\r\n\r\n",
        )
        assert "414 URI Too Long" in r_huge_line

        async with httpx.AsyncClient(base_url=base) as client:
            # 2. Non-ASCII btk. token returns 401 (never 500) and counts against rate limiter
            r_non_ascii = await client.post(
                "/api/v1/auth/session",
                headers={"X-Forwarded-For": "10.0.0.5"},
                json={"token": "btk.é.sig"},
            )
            assert r_non_ascii.status_code == 401

            # 3. Malformed JSON returns 400 (never 500); /favicon.ico returns 204
            assert (await client.get("/favicon.ico")).status_code == 204
            r_bad_json = await client.post(
                "/api/v1/auth/session",
                content=b"{not-json",
                headers={"Content-Type": "application/json"},
            )
            assert r_bad_json.status_code == 400

            # 4. Cookie login + strict CSRF Origin check blocks substring spoof host.evil.com
            r_login = await client.post(
                "/api/v1/auth/session",
                headers={"X-Forwarded-For": "10.0.0.9"},
                json={"token": "valid-secret"},
            )
            assert r_login.status_code == 200
            spoof_origin = f"http://127.0.0.1:{server.bound_port}.evil.com"
            r_csrf = await client.post(
                "/api/v1/workers/preempt",
                headers={"Origin": spoof_origin},
                json={},
            )
            assert r_csrf.status_code == 401

            r_logout_csrf = await client.post(
                "/api/v1/auth/logout",
                headers={"Origin": spoof_origin},
            )
            assert r_logout_csrf.status_code == 403

            # 5. Route prefix/suffix overlap (/api/v1/tickets/audit-bundle) returns 404
            r_overlap = await client.get(
                "/api/v1/tickets/audit-bundle",
                headers={"Authorization": "Bearer valid-secret"},
            )
            assert r_overlap.status_code == 404

            # 6. trust_proxy_headers isolates X-Forwarded-For rate-limit buckets per client IP
            for _ in range(2):
                assert (
                    await client.post(
                        "/api/v1/auth/session",
                        headers={"X-Forwarded-For": "203.0.113.1"},
                        json={"token": "bad"},
                    )
                ).status_code == 401
            assert (
                await client.post(
                    "/api/v1/auth/session",
                    headers={"X-Forwarded-For": "203.0.113.1"},
                    json={"token": "valid-secret"},
                )
            ).status_code == 429
            assert (
                await client.post(
                    "/api/v1/auth/session",
                    headers={"X-Forwarded-For": "203.0.113.2"},
                    json={"token": "valid-secret"},
                )
            ).status_code == 200
