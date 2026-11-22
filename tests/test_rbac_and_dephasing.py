import re
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from langgraph.checkpoint.memory import MemorySaver

from batuta.backlog.scheduler import DualTrackScheduler
from batuta.backlog.store import BacklogStore
from batuta.gateway.model_registry import ModelRegistry
from batuta.governance.audit_log import GovernanceAuditLog
from batuta.governance.auth import ReviewerTokenManager
from batuta.graph.workflow import WorkflowDependencies, build_workflow_graph
from batuta.knowledge.schemas import KnowledgeEntry
from batuta.knowledge.store import KnowledgeStore
from batuta.mcp_server.http_server import BatutaControlHttpServer
from batuta.mcp_server.service import BatutaControlService
from batuta.sandbox.manager import SandboxManager
from batuta.sandbox.profiles import build_sandbox_image
from batuta.telemetry.store import TelemetryStore
from batuta.triage.router import TriageRouterAgent
from batuta.vcs.pr_publisher import DraftPRPublisher
from batuta.verification.gate_runner import VerificationGateRunner
from batuta.workers.coding_harness import HeadlessCodingHarness


def _build_control_env(tmp_path: Path, checkpointer: Any | None = None):
    registry = ModelRegistry("config/models.yaml")
    backlog = BacklogStore(tmp_path / "backlog.db")
    tel = TelemetryStore(tmp_path / "tel.db")
    audit = GovernanceAuditLog(tmp_path / "audit.db")
    kstore = KnowledgeStore(tmp_path / "knowledge")
    kstore.entries["SUS-RBAC-1"] = KnowledgeEntry(
        entry_id="SUS-RBAC-1",
        category="INVARIANT",
        target_files=["src/app.py"],
        content="Check RBAC enforcement",
        state="SUSPECT",
    )
    kstore.quarantined["QUAR-RBAC-1"] = KnowledgeEntry(
        entry_id="QUAR-RBAC-1",
        category="INVARIANT",
        target_files=["src/app.py"],
        content="Quarantined entry for admin prune test",
        state="QUARANTINED",
    )
    deps = WorkflowDependencies(
        model_registry=registry,
        knowledge_store=kstore,
        sandbox_manager=SandboxManager("config/sandbox.yaml", dry_run=True),
        coding_harness=HeadlessCodingHarness(),
        gate_runner=VerificationGateRunner(max_configured_rank=registry.max_rank),
        pr_publisher=DraftPRPublisher(),
        persist_knowledge=False,
        dry_run_vcs=True,
        telemetry_store=tel,
        audit_log=audit,
    )
    graph = build_workflow_graph(deps, checkpointer=checkpointer or MemorySaver())
    svc = BatutaControlService(
        graph=graph,
        backlog_store=backlog,
        scheduler=DualTrackScheduler(backlog, TriageRouterAgent(registry, dry_run=True)),
        knowledge_store=kstore,
        telemetry_store=tel,
        audit_log=audit,
    )
    return svc, kstore


@pytest.mark.asyncio
async def test_operator_role_token_blocked_from_hitl_approvals_and_knowledge_prune(
    tmp_path: Path,
) -> None:
    svc, _ = _build_control_env(tmp_path)
    secret = "rbac-test-secret"
    mgr = ReviewerTokenManager(secret)
    op_tok = mgr.issue_token("op@example.com", role="operator", ttl_seconds=3600)
    rev_tok = mgr.issue_token("rev@example.com", role="reviewer", ttl_seconds=3600)
    adm_tok = mgr.issue_token("adm@example.com", role="admin", ttl_seconds=3600)

    async with BatutaControlHttpServer(
        svc, port=0, auth_token=secret, require_signed_reviewer_tokens=True
    ) as srv:
        assert srv.bound_port is not None
        base = f"http://127.0.0.1:{srv.bound_port}"
        async with httpx.AsyncClient(base_url=base) as client:
            op_hdr = {"Authorization": f"Bearer {op_tok}"}
            rev_hdr = {"Authorization": f"Bearer {rev_tok}"}
            adm_hdr = {"Authorization": f"Bearer {adm_tok}"}

            # Operator CAN read approvals and inject features
            assert (await client.get("/api/v1/approvals", headers=op_hdr)).status_code == 200
            assert (
                await client.post(
                    "/api/v1/features",
                    headers=op_hdr,
                    json={"title": "Op feat", "spec": "Spec", "target_files": ["src/a.py"]},
                )
            ).status_code == 200

            # Operator is BLOCKED (403) from HITL decisions and knowledge review
            assert (
                await client.post(
                    "/api/v1/approvals/batuta-T1/decide",
                    headers=op_hdr,
                    json={"action": "APPROVE", "reviewer_identity": "op@example.com"},
                )
            ).status_code == 403
            assert (
                await client.post(
                    "/api/v1/knowledge/SUS-RBAC-1/review",
                    headers=op_hdr,
                    json={"action": "VALIDATE", "reviewer_identity": "op@example.com"},
                )
            ).status_code == 403

            # Reviewer CAN validate, but is BLOCKED (403) from permanent PRUNE
            assert (
                await client.post(
                    "/api/v1/knowledge/SUS-RBAC-1/review",
                    headers=rev_hdr,
                    json={"action": "VALIDATE", "reviewer_identity": "rev@example.com"},
                )
            ).status_code == 200
            assert (
                await client.post(
                    "/api/v1/knowledge/QUAR-RBAC-1/review",
                    headers=rev_hdr,
                    json={"action": "PRUNE", "reviewer_identity": "rev@example.com"},
                )
            ).status_code == 403

            # Admin CAN permanently PRUNE
            assert (
                await client.post(
                    "/api/v1/knowledge/QUAR-RBAC-1/review",
                    headers=adm_hdr,
                    json={"action": "PRUNE", "reviewer_identity": "adm@example.com"},
                )
            ).status_code == 200


def test_sandbox_build_uses_bundled_dockerfile_outside_batuta_repo(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    seen_files: list[str] = []

    def _fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        ctx_dir = Path(cmd[-1])
        seen_files.extend(sorted(p.name for p in ctx_dir.iterdir()))
        return subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    res = build_sandbox_image(profile="polyglot", dry_run=False)
    assert res.exit_code == 0
    assert "Dockerfile.sandbox" in seen_files
    assert "entrypoint.sh" in seen_files
    assert "semgrep-rules.yaml" in seen_files


@pytest.mark.asyncio
async def test_async_control_service_works_with_async_only_checkpointer_wrapper(
    tmp_path: Path,
) -> None:
    inner = MemorySaver()

    class _AsyncOnlyCheckpointer(MemorySaver):
        def get_tuple(self, config: Any) -> Any:
            raise NotImplementedError("Sync get_tuple unsupported on AsyncPostgresSaver")

        async def aget_tuple(self, config: Any) -> Any:
            return inner.get_tuple(config)

    svc, _ = _build_control_env(tmp_path, checkpointer=_AsyncOnlyCheckpointer())
    svc.register_thread("batuta-ASYNC-1")
    out = await svc.aread_resource("workflow://interrupts/pending")
    assert out["uri"] == "workflow://interrupts/pending"
    assert out["pending_interrupts"] == []


def test_zero_historical_phase_1_to_4_mentions_in_codebase_and_docs() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    pattern = re.compile(r"\bphase[\s_-]*[1234]\b|" + "--" + r"phase\b", re.IGNORECASE)
    allowed_exts = {".py", ".md", ".yaml", ".html", ".sh", ".1"}
    skip_dirs = {"__pycache__", ".git", ".venv", "batuta.egg-info", ".pytest_cache", ".mypy_cache"}

    targets = [
        repo_root / "README.md",
        repo_root / "bootstrap.sh",
        repo_root / "src",
        repo_root / "tests",
        repo_root / "docs",
        repo_root / "config",
        repo_root / "docker",
    ]
    violations: list[str] = []
    for target in targets:
        if target.is_file():
            files = [target]
        elif target.is_dir():
            files = [
                p
                for p in target.rglob("*")
                if p.is_file()
                and p.suffix.lower() in allowed_exts
                and not skip_dirs.intersection(p.parts)
            ]
        else:
            continue
        for fpath in files:
            text = fpath.read_text(encoding="utf-8", errors="ignore")
            for lineno, line in enumerate(text.splitlines(), start=1):
                if pattern.search(line):
                    rel = fpath.relative_to(repo_root).as_posix()
                    violations.append(f"{rel}:{lineno}: {line.strip()}")

    assert violations == [], "Historical phase mentions remain:\n" + "\n".join(violations)
