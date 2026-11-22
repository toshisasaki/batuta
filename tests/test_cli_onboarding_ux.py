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
