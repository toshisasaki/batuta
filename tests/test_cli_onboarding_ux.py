import json
import subprocess
from pathlib import Path

from batuta.cli import main as cli_main
from batuta.triage.file_finder import discover_relevant_files


def test_bundled_config_fallback_runs_outside_batuta_repo(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    # Create a brand-new external git repository with NO config/ folder
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "greeting.py").write_text(
        'def greet(name: str) -> str:\n    return f"Hello {name}"\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(tmp_path), "init", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "init",
        ],
        check=True,
    )

    monkeypatch.chdir(tmp_path)

    # 1. File discovery finds src/greeting.py automatically
    discovered = discover_relevant_files(tmp_path, "Update greeting message in greet function")
    assert "src/greeting.py" in discovered

    # 2. batuta init
    assert cli_main(["init", "--format", "json"]) == 0
    init_out = json.loads(capsys.readouterr().out)
    assert init_out["event"] == "init_complete"
    assert (tmp_path / ".batuta" / "config" / "models.yaml").exists()
    assert (tmp_path / ".batuta" / "knowledge" / "architecture_map.json").exists()

    # 3. batuta doctor --format json
    assert cli_main(["doctor", "--format", "json"]) == 0
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["event"] == "doctor_report"
    assert doc_out["overall_status"] in ("PASS", "WARN")

    # 4. batuta fix --dry-run (no task.json, no explicit --files)
    assert cli_main(["fix", "Update greeting", "--dry-run", "--format", "json"]) == 0
    fix_raw = capsys.readouterr().out
    assert '"event": "workflow_complete"' in fix_raw
    assert "src/greeting.py" in fix_raw

    # 5. batuta status --format json
    assert cli_main(["status", "--format", "json"]) == 0
    st_out = json.loads(capsys.readouterr().out)
    assert st_out["event"] == "status_report"
    assert st_out["telemetry"]["total_tickets_tracked"] >= 1


def test_logging_config_cli_progress_streaming_and_notifier_warning(
    tmp_path: Path, monkeypatch, capsys, caplog
) -> None:
    import logging

    import httpx

    from batuta.governance.config import NotificationsConfig
    from batuta.governance.notifications import InterruptNotifier
    from batuta.logging_config import configure_logging

    # 1. Centralized logging level precedence
    assert configure_logging(verbose=True) == logging.DEBUG
    assert configure_logging(quiet=True) == logging.ERROR
    monkeypatch.setenv("BATUTA_LOG_LEVEL", "INFO")
    assert configure_logging() == logging.INFO

    # 2. Text-mode batuta fix streams live progress to stderr while keeping stdout concise
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "helper.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "init", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "init",
        ],
        check=True,
    )
    monkeypatch.chdir(tmp_path)

    assert cli_main(["fix", "Improve helper", "--dry-run", "--format", "text"]) == 0
    captured = capsys.readouterr()
    assert "[batuta] ingest_task" in captured.err
    assert "Batuta fix complete" in captured.out

    # --quiet suppresses stderr step progress lines
    assert cli_main(["--quiet", "fix", "Improve helper", "--dry-run", "--format", "text"]) == 0
    quiet_cap = capsys.readouterr()
    assert "[batuta] ingest_task" not in quiet_cap.err
    assert "Batuta fix complete" in quiet_cap.out

    # 3. InterruptNotifier emits warning logs on webhook delivery failures instead of silent pass
    def _boom(*args, **kwargs):
        del args, kwargs
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx.Client, "post", _boom)
    notifier = InterruptNotifier(
        NotificationsConfig(enabled=True, webhook_urls=["http://127.0.0.1:9/hook"])
    )
    with caplog.at_level(logging.WARNING, logger="batuta.governance.notifications"):
        notifier.notify_interrupt(
            {
                "thread_id": "batuta-WARN-1",
                "ticket_id": "WARN-1",
                "risk_level": "HIGH",
                "trigger_reason": "Policy triggered",
            }
        )
    assert any("HITL webhook delivery failed" in rec.message for rec in caplog.records)
