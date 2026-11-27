import json
import subprocess
from pathlib import Path

from batuta.gateway.model_registry import ModelBindingMetadata, ModelRegistry
from batuta.sandbox.manager import CommandResult, SandboxManager
from batuta.workers.adapters import (
    AiderWorkerAdapter,
    GenericCliWorkerAdapter,
    NativePatchWorkerAdapter,
    WorkerExecutionContext,
    WorkerRunOutcome,
    register_worker_adapter,
    resolve_coding_worker_adapter,
)
from batuta.workers.coding_harness import HeadlessCodingHarness


def test_auto_coding_worker_selects_aider_or_falls_back_to_native_patch(monkeypatch) -> None:
    # Docker always prefers aider in auto mode
    assert isinstance(
        resolve_coding_worker_adapter("auto", driver="docker", dry_run=False), AiderWorkerAdapter
    )

    # arapuca_process without aider on PATH automatically falls back to native_patch
    monkeypatch.setattr("shutil.which", lambda bin_name: None)
    assert isinstance(
        resolve_coding_worker_adapter("auto", driver="arapuca_process", dry_run=False),
        NativePatchWorkerAdapter,
    )

    # arapuca_process with aider on PATH selects aider
    monkeypatch.setattr("shutil.which", lambda bin_name: "/usr/bin/aider")
    assert isinstance(
        resolve_coding_worker_adapter("auto", driver="arapuca_process", dry_run=False),
        AiderWorkerAdapter,
    )


def test_native_patch_worker_applies_edits_and_blocks_path_traversal(
    tmp_path: Path, monkeypatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ws), "config", "user.email", "t@e.com"], check=True)
    subprocess.run(["git", "-C", str(ws), "config", "user.name", "T"], check=True)
    (ws / "app.py").write_text("def greet():\n    return 'old'\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(ws), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(ws), "commit", "-m", "init"], check=True)

    registry = ModelRegistry("config/models.yaml")
    mgr = SandboxManager("config/sandbox.yaml", dry_run=False)
    session = mgr.provision("NP-1", str(ws), "batuta/NP-1", driver="arapuca_process")

    routing = ModelBindingMetadata(
        requested_rank=2,
        resolved_rank=2,
        max_configured_rank=4,
        resolved_provider="google",
        resolved_model="gemini-2.5-flash",
    )

    def fake_chat(**kwargs):
        del kwargs
        payload = {
            "operations": [
                {
                    "action": "PATCH",
                    "file_path": "app.py",
                    "search": "return 'old'",
                    "replace": "return 'new'",
                },
                {
                    "action": "CREATE",
                    "file_path": "tests/test_app.py",
                    "content": "def test_greet():\n    assert True\n",
                },
            ]
        }
        return {"choices": [{"message": {"content": json.dumps(payload)}}]}, routing

    monkeypatch.setattr(registry, "chat_completion", fake_chat)

    harness = HeadlessCodingHarness(worker_mode="native_patch")
    result = harness.execute_patch(
        ticket_id="NP-1",
        title="Update greeting",
        description="Return new",
        target_files=["app.py"],
        current_rank=2,
        attempt_number=1,
        sandbox_manager=mgr,
        session_id=session.sandbox_id,
        model_registry=registry,
    )
    assert result.ready_for_verification is True
    assert result.worker_adapter == "native_patch"
    assert "return 'new'" in (ws / "app.py").read_text(encoding="utf-8")
    assert "app.py" in result.modified_files
    assert "tests/test_app.py" in result.added_test_files

    # Verify path traversal & .git writes are blocked
    for bad in ("../escape.py", ".git/config"):
        try:
            NativePatchWorkerAdapter._safe_resolve(ws, bad)
            raise AssertionError(f"Expected ValueError for {bad}")
        except ValueError:
            pass


def test_generic_cli_adapter_and_custom_plugin_registration(tmp_path: Path, monkeypatch) -> None:
    registry = ModelRegistry("config/models.yaml")
    mgr = SandboxManager("config/sandbox.yaml", dry_run=True)
    session = mgr.provision("CLI-1", str(tmp_path), "batuta/CLI-1", driver="docker")

    captured: list[list[str]] = []

    def spy_exec(session_id: str, cmd: list[str], env=None, timeout_seconds=None):
        del session_id, env, timeout_seconds
        captured.append(cmd)
        return CommandResult(command=cmd, exit_code=0, stdout="ok", stderr="")

    monkeypatch.setattr(mgr, "exec_in_sandbox", spy_exec)

    adapter = GenericCliWorkerAdapter(
        ["opencode", "run", "--model", "openai/{model}", "{prompt}", "{files}"],
        adapter_name="opencode",
    )
    ctx = WorkerExecutionContext(
        ticket_id="CLI-1",
        session_id=session.sandbox_id,
        workspace_path=str(tmp_path),
        driver="docker",
        target_files=["src/a.py", "src/b.py"],
        prompt="Fix bug",
        current_rank=2,
        escalated_from_rank=None,
        primary_model=registry.get_candidates(2)[0],
        model_registry=registry,
        sandbox_manager=mgr,
    )
    out = adapter.run(ctx)
    assert out.adapter_name == "opencode"
    assert out.exit_code == 0
    assert captured[0][0:2] == ["opencode", "run"]
    assert captured[0][-2:] == ["src/a.py", "src/b.py"]

    class _DummyPlugin:
        name = "my_future_agent"

        def run(self, c: WorkerExecutionContext) -> WorkerRunOutcome:
            del c
            return WorkerRunOutcome(adapter_name=self.name, exit_code=0, stdout="plugin-ok")

    register_worker_adapter("my_future_agent", _DummyPlugin)
    resolved = resolve_coding_worker_adapter("my_future_agent")
    assert resolved.name == "my_future_agent"
