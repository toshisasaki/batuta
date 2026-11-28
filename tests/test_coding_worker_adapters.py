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


def test_native_patch_fuzzy_matching_ambiguity_rejection_and_self_repair(
    tmp_path: Path, monkeypatch
) -> None:
    import pytest

    # 1. CRLF file patched with LF search block preserves CRLF line endings
    crlf_src = "def greet():\r\n    return 'old'\r\n"
    patched_crlf = NativePatchWorkerAdapter._apply_patch_operation(
        crlf_src, "def greet():\n    return 'old'", "def greet():\n    return 'new'", "app.py"
    )
    assert patched_crlf == "def greet():\r\n    return 'new'\r\n"

    # 2. Whitespace/indentation-drifted unique line block succeeds via fuzzy matching
    indented_src = "class Svc:\n    def run(self):\n        x = 1\n        return x\n"
    patched_fuzzy = NativePatchWorkerAdapter._apply_patch_operation(
        indented_src,
        "  x = 1  \n  return x",
        "  x = 2\n  return x * 10",
        "svc.py",
    )
    assert "        x = 2\n        return x * 10\n" in patched_fuzzy

    # 3. Ambiguous repeated search blocks are rejected rather than silently mis-patched
    dup_src = "def a():\n    return 1\n\ndef b():\n    return 1\n"
    with pytest.raises(ValueError, match="Ambiguous"):
        NativePatchWorkerAdapter._apply_patch_operation(dup_src, "return 1", "return 2", "dup.py")

    # 4. Two-attempt inline self-repair feeds anchor/JSON error back to the LLM and succeeds
    ws = tmp_path / "repair_ws"
    ws.mkdir()
    (ws / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

    registry = ModelRegistry("config/models.yaml")
    mgr = SandboxManager("config/sandbox.yaml", dry_run=False)
    routing = ModelBindingMetadata(
        requested_rank=2,
        resolved_rank=2,
        max_configured_rank=4,
        resolved_provider="google",
        resolved_model="gemini-2.5-flash",
    )
    call_count = 0

    def fake_chat_with_repair(**kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # First attempt uses a missing SEARCH anchor
            bad = {
                "operations": [
                    {
                        "action": "PATCH",
                        "file_path": "calc.py",
                        "search": "return a * b",
                        "replace": "return a + b",
                    }
                ]
            }
            return {"choices": [{"message": {"content": json.dumps(bad)}}]}, routing
        # Second attempt receives the error message and returns the corrected anchor
        last_user_msg = kwargs["messages"][-1]["content"]
        assert "SEARCH block not found" in last_user_msg
        good = {
            "operations": [
                {
                    "action": "PATCH",
                    "file_path": "calc.py",
                    "search": "return a - b",
                    "replace": "return a + b",
                }
            ]
        }
        return {"choices": [{"message": {"content": json.dumps(good)}}]}, routing

    monkeypatch.setattr(registry, "chat_completion", fake_chat_with_repair)
    adapter = NativePatchWorkerAdapter()
    ctx = WorkerExecutionContext(
        ticket_id="REP-1",
        session_id="sess-rep",
        workspace_path=str(ws),
        driver="arapuca_process",
        target_files=["calc.py"],
        prompt="Fix add() to sum a and b",
        current_rank=2,
        escalated_from_rank=None,
        primary_model=registry.get_candidates(2)[0],
        model_registry=registry,
        sandbox_manager=mgr,
    )
    outcome = adapter.run(ctx)
    assert outcome.exit_code == 0
    assert call_count == 2
    assert "return a + b" in (ws / "calc.py").read_text(encoding="utf-8")


def test_native_patch_nested_indent_deletion_crlf_on_disk_and_empty_ops(
    tmp_path: Path, monkeypatch
) -> None:
    # 1. Unindented search matching indented nested block preserves relative inner indentation
    src = "class Svc:\n    def run(self, ok):\n        if ok:\n            return 1\n"
    patched = NativePatchWorkerAdapter._apply_patch_operation(
        src,
        "if ok:\n    return 1",
        "if ok:\n    return 2\nreturn 0",
        "svc.py",
    )
    assert "        if ok:\n            return 2\n        return 0\n" in patched

    # 2. Empty replace on fuzzy line-block match deletes matched lines without stray blank line
    deleted = NativePatchWorkerAdapter._apply_patch_operation(
        "def f():\n    dead_a = 1\n    dead_b = 2\n    return 2\n",
        "dead_a = 1\ndead_b = 2",
        "",
        "f.py",
    )
    assert deleted == "def f():\n    return 2\n"

    # 3. Disk read with newline="" preserves CRLF end-to-end through NativePatchWorkerAdapter.run
    ws = tmp_path / "crlf_ws"
    ws.mkdir()
    target_file = ws / "win.py"
    with target_file.open("w", encoding="utf-8", newline="") as handle:
        handle.write("a = 1\r\nb = 2\r\n")

    registry = ModelRegistry("config/models.yaml")
    mgr = SandboxManager("config/sandbox.yaml", dry_run=False)
    routing = ModelBindingMetadata(
        requested_rank=1,
        resolved_rank=1,
        max_configured_rank=4,
        resolved_provider="google",
        resolved_model="gemini-2.5-flash",
    )

    monkeypatch.setattr(
        registry,
        "chat_completion",
        lambda **kw: (
            {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "operations": [
                                        {
                                            "action": "PATCH",
                                            "file_path": "win.py",
                                            "search": "a = 1\nb = 2",
                                            "replace": "a = 10\nb = 2",
                                        }
                                    ]
                                }
                            )
                        }
                    }
                ]
            },
            routing,
        ),
    )
    adapter = NativePatchWorkerAdapter()
    ctx = WorkerExecutionContext(
        ticket_id="CRLF-1",
        session_id="sess-crlf",
        workspace_path=str(ws),
        driver="arapuca_process",
        target_files=["win.py"],
        prompt="Update a",
        current_rank=1,
        escalated_from_rank=None,
        primary_model=registry.get_candidates(1)[0],
        model_registry=registry,
        sandbox_manager=mgr,
    )
    out = adapter.run(ctx)
    assert out.exit_code == 0
    assert target_file.read_bytes() == b"a = 10\r\nb = 2\r\n"

    # 4. Empty operations list is rejected instead of returning exit_code=0
    monkeypatch.setattr(
        registry,
        "chat_completion",
        lambda **kw: ({"choices": [{"message": {"content": '{"operations": []}'}}]}, routing),
    )
    empty_out = adapter.run(ctx)
    assert empty_out.exit_code == 1

    # 5. validate_diff_scope does not misclassify src/contest_manager.py as a test file
    assert HeadlessCodingHarness.validate_diff_scope(
        ["src/contest_manager.py", "tests/test_app.py"], ["src/app.py"]
    ) == ["src/contest_manager.py"]


def test_aider_command_disables_git_and_network_for_readonly_sandbox() -> None:
    cmd = AiderWorkerAdapter.build_command(["src/app.py"], "Fix bug", model_name="gpt-4o")
    for flag in (
        "--yes-always",
        "--no-git",
        "--no-auto-commits",
        "--no-check-update",
        "--analytics-disable",
        "--no-show-release-notes",
        "--no-show-model-warnings",
        "--chat-history-file",
        "/home/batuta/.aider.chat.history.md",
        "--input-history-file",
        "/home/batuta/.aider.input.history",
    ):
        assert flag in cmd


def test_auto_mode_falls_back_to_native_patch_when_aider_crashes(
    tmp_path: Path, monkeypatch
) -> None:
    ws = tmp_path / "fallback_ws"
    ws.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.dev"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=ws, check=True)
    (ws / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=ws, check=True, capture_output=True)

    registry = ModelRegistry("src/batuta/defaults/models.yaml")
    mgr = SandboxManager("config/sandbox.yaml", dry_run=False)
    mgr.config["coding_worker"] = "auto"
    session = mgr.provision("AUTO-FB-1", str(ws), "batuta/AUTO-FB-1", driver="docker")

    # Simulate aider crashing with exit code 1 without modifying any files
    from batuta.sandbox.manager import CommandResult

    monkeypatch.setattr(
        mgr,
        "exec_in_sandbox",
        lambda sid, cmd, env=None: CommandResult(
            command=cmd, exit_code=1, stdout="", stderr="aider crash"
        ),
    )

    routing = ModelBindingMetadata(
        requested_rank=2,
        resolved_rank=2,
        max_configured_rank=4,
        resolved_provider="google",
        resolved_model="gemini-2.5-flash",
    )
    patch_payload = {
        "operations": [
            {
                "action": "PATCH",
                "file_path": "calc.py",
                "search": "return a - b",
                "replace": "return a + b",
            }
        ]
    }
    monkeypatch.setattr(
        registry,
        "chat_completion",
        lambda **kwargs: (
            {"choices": [{"message": {"content": json.dumps(patch_payload)}}]},
            routing,
        ),
    )

    harness = HeadlessCodingHarness()
    result = harness.execute_patch(
        ticket_id="AUTO-FB-1",
        title="Fix add",
        description="Return sum",
        target_files=["calc.py"],
        current_rank=2,
        attempt_number=1,
        sandbox_manager=mgr,
        session_id=session.sandbox_id,
        model_registry=registry,
        proxy=None,
    )
    assert result.worker_adapter == "native_patch"
    assert result.ready_for_verification is True
    assert "calc.py" in result.modified_files
    assert "return a + b" in (ws / "calc.py").read_text(encoding="utf-8")
