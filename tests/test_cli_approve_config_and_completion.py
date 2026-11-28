import json
import subprocess
from pathlib import Path

import pytest

from batuta.cli import _cmd_fix, _run_interactive_approve, build_parser, main
from batuta.cli_diagnostics import (
    collect_pending_interrupts_detailed,
    detect_default_reviewer,
    format_config_show_text,
    run_config_show,
)


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "reviewer@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Batuta Tester"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (repo / "auth.py").write_text("def verify(token: str) -> bool:\n    return bool(token)\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)


def test_config_show_text_and_json_reports_sources(tmp_path: Path, capsys) -> None:
    report = run_config_show(tmp_path)
    assert report["event"] == "config_show"
    assert report["models"]["max_rank"] >= 1
    assert report["models"]["tiers"]
    assert report["sandbox"]["coding_worker"]
    assert report["governance"]["max_daily_cost_usd"] > 0

    rendered = format_config_show_text(report)
    assert "Batuta Active Configuration" in rendered
    assert "Model Gateway" in rendered
    assert "Sandbox & Coding Worker" in rendered
    assert "Governance & Circuit Breakers" in rendered

    rc = main(["config", "show", "--repo", str(tmp_path), "--format", "json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["event"] == "config_show"
    assert set(payload["files"].keys()) == {"models", "sandbox", "governance", "benchmarks"}


def test_detect_default_reviewer_reads_git_email(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    assert detect_default_reviewer(tmp_path) == "reviewer@example.com"


def test_approve_reports_no_pending_interrupts(tmp_path: Path, capsys) -> None:
    rc = main(
        [
            "approve",
            "--repo",
            str(tmp_path),
            "--checkpoints-db",
            str(tmp_path / ".batuta" / "checkpoints.db"),
            "--dry-run",
        ]
    )
    assert rc == 0
    assert "No pending HITL approvals." in capsys.readouterr().out


@pytest.mark.asyncio
async def test_interactive_approve_displays_diff_and_resumes_abort(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    cp_db = tmp_path / ".batuta" / "checkpoints.db"
    tel_db = tmp_path / ".batuta" / "telemetry.db"
    audit_db = tmp_path / ".batuta" / "audit.db"
    knowledge_dir = tmp_path / ".batuta" / "knowledge"

    # Trigger an HITL interrupt by targeting security module auth.py in dry-run mode
    parser = build_parser()
    fix_args = parser.parse_args(
        [
            "fix",
            "Tighten bearer token verification",
            "--repo",
            str(tmp_path),
            "--files",
            "auth.py",
            "--ticket-id",
            "SEC-42",
            "--fast-path",
            "--dry-run",
            "--checkpoints-db",
            str(cp_db),
            "--telemetry-db",
            str(tel_db),
            "--audit-db",
            str(audit_db),
            "--knowledge-dir",
            str(knowledge_dir),
            "--format",
            "json",
        ]
    )
    rc_fix = await _cmd_fix(fix_args)
    assert rc_fix == 2

    pending = collect_pending_interrupts_detailed(
        tmp_path, checkpoints_db=str(cp_db), thread_id="batuta-SEC-42"
    )
    assert len(pending) == 1
    assert pending[0]["thread_id"] == "batuta-SEC-42"
    assert "latest_git_diff" in pending[0]

    # Simulate interactive diff inspection ('d') followed by abort ('x')
    args = parser.parse_args(
        [
            "approve",
            "--repo",
            str(tmp_path),
            "--thread-id",
            "batuta-SEC-42",
            "--fast-path",
            "--dry-run",
            "--checkpoints-db",
            str(cp_db),
            "--telemetry-db",
            str(tel_db),
            "--audit-db",
            str(audit_db),
            "--knowledge-dir",
            str(knowledge_dir),
        ]
    )
    answers = iter(["d", "x"])
    outputs: list[str] = []
    rc_approve = await _run_interactive_approve(
        args,
        input_fn=lambda _prompt: next(answers),
        output_fn=outputs.append,
    )
    assert rc_approve == 0
    combined = "\n".join(outputs)
    assert "batuta-SEC-42" in combined
    assert "ABORT submitted" in combined


def test_cli_style_respects_no_color_and_force_color(monkeypatch) -> None:
    from batuta.cli_style import colors_enabled, format_friendly_error, status_badge

    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    assert colors_enabled() is False
    assert status_badge("PASS") == "[PASS]"
    assert "\033[" not in format_friendly_error(FileNotFoundError("missing.yaml"))

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert colors_enabled() is True
    assert "\033[" in status_badge("PASS")
    assert "\033[" in status_badge("FAIL")


def test_format_text_parity_across_cli_commands(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    _init_git_repo(tmp_path)

    rc_tel = main(["telemetry", "--telemetry-db", str(tmp_path / "tel.db"), "--format", "text"])
    assert rc_tel == 0
    assert "Batuta Telemetry Summary" in capsys.readouterr().out

    rc_sb = main(["sandbox", "inspect", "--format", "text"])
    assert rc_sb == 0
    assert "Batuta Sandbox Configuration" in capsys.readouterr().out

    rc_bm = main(["benchmark", "--format", "text"])
    assert rc_bm == 0
    assert "Batuta Routing Benchmark Report" in capsys.readouterr().out

    rc_sc = main(
        [
            "scan",
            "--repo",
            str(tmp_path),
            "--backlog-db",
            str(tmp_path / "backlog.db"),
            "--telemetry-db",
            str(tmp_path / "tel.db"),
            "--knowledge-dir",
            str(tmp_path / "knowledge"),
            "--dry-run",
            "--format",
            "text",
        ]
    )
    assert rc_sc == 0
    assert "Batuta Scan" in capsys.readouterr().out


def test_friendly_error_panel_hides_traceback_unless_verbose(tmp_path: Path, capsys) -> None:
    missing_task = tmp_path / "does_not_exist.json"
    rc = main(["run", "--task-file", str(missing_task), "--dry-run"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "Error:" in err
    assert "Fix:" in err
    assert "Traceback" not in err

    with pytest.raises(FileNotFoundError):
        main(["-v", "run", "--task-file", str(missing_task), "--dry-run"])


@pytest.mark.parametrize("shell", ["bash", "zsh", "fish", "powershell"])
def test_shell_completion_generator_covers_subcommands_and_flags(shell: str, capsys) -> None:
    rc = main(["completion", shell])
    assert rc == 0
    script = capsys.readouterr().out
    flag_markers = (
        ("-l 'with-worker'", "-l 'open'", "-l 'format'")
        if shell == "fish"
        else ("--with-worker", "--open", "--format")
    )
    for expected in (
        "setup",
        "approve",
        "config",
        "completion",
        "serve",
        "doctor",
        "fix",
        "sandbox",
        "token",
        *flag_markers,
        "show",
        "build",
        "inspect",
        "issue",
        "revoke",
    ):
        assert expected in script, f"Expected {expected!r} in {shell} completion script"
