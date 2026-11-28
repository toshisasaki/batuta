import os
import subprocess
from pathlib import Path

import yaml

from batuta.cli_diagnostics import run_interactive_init
from batuta.env_loader import load_dotenv_files, parse_dotenv_text, write_dotenv_file
from batuta.gateway.model_registry import ModelRegistry


def test_dotenv_parser_precedence_and_opt_out(tmp_path: Path, monkeypatch) -> None:
    parsed = parse_dotenv_text(
        """
        # Comment line
        export GEMINI_API_KEY="gem-secret-123"
        OPENAI_API_KEY='oa-key # not a comment'
        BATUTA_LOG_LEVEL=INFO # inline comment
        QUOTED_NL="line1\\nline2"
        """
    )
    assert parsed["GEMINI_API_KEY"] == "gem-secret-123"
    assert parsed["OPENAI_API_KEY"] == "oa-key # not a comment"
    assert parsed["BATUTA_LOG_LEVEL"] == "INFO"
    assert parsed["QUOTED_NL"] == "line1\nline2"

    # Precedence: existing shell env > .batuta/.env > .env
    (tmp_path / ".env").write_text(
        "TEST_BATUTA_A=from_root\nTEST_BATUTA_B=from_root\nTEST_BATUTA_C=from_root\n",
        encoding="utf-8",
    )
    (tmp_path / ".batuta").mkdir()
    (tmp_path / ".batuta" / ".env").write_text(
        "TEST_BATUTA_A=from_batuta\nTEST_BATUTA_B=from_batuta\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TEST_BATUTA_A", "from_shell")
    monkeypatch.delenv("TEST_BATUTA_B", raising=False)
    monkeypatch.delenv("TEST_BATUTA_C", raising=False)
    monkeypatch.delenv("BATUTA_NO_DOTENV", raising=False)

    loaded = load_dotenv_files(tmp_path)
    assert len(loaded) == 2
    assert os.environ["TEST_BATUTA_A"] == "from_shell"
    assert os.environ["TEST_BATUTA_B"] == "from_batuta"
    assert os.environ["TEST_BATUTA_C"] == "from_root"

    # Opt-out via BATUTA_NO_DOTENV=1
    monkeypatch.delenv("TEST_BATUTA_C", raising=False)
    monkeypatch.setenv("BATUTA_NO_DOTENV", "1")
    assert load_dotenv_files(tmp_path) == []
    assert "TEST_BATUTA_C" not in os.environ

    # write_dotenv_file merges and preserves quotes cleanly
    out_env = write_dotenv_file(tmp_path / ".batuta" / ".env", {"NEW_SECRET": "abc 123 # hash"})
    re_parsed = parse_dotenv_text(out_env.read_text(encoding="utf-8"))
    assert re_parsed["TEST_BATUTA_B"] == "from_batuta"
    assert re_parsed["NEW_SECRET"] == "abc 123 # hash"


def test_interactive_init_wizard_writes_valid_preset_sandbox_and_dotenv(
    tmp_path: Path, monkeypatch
) -> None:
    subprocess.run(["git", "-C", str(tmp_path), "init", "-b", "main"], check=True)
    (tmp_path / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("BATUTA_CONTROL_TOKEN", raising=False)

    # Simulated answers: preset=gemini, profile=node, api_key=gem-xyz, generate token=Y, doctor=n
    answers = iter(["gemini", "node", "gem-xyz", "y", "n"])
    logs: list[str] = []
    report = run_interactive_init(
        tmp_path,
        input_fn=lambda _prompt: next(answers),
        output_fn=logs.append,
    )
    assert report["interactive"] is True
    assert report["preset"] == "gemini"
    assert report["sandbox_profile"] == "node"
    assert report["dotenv_path"] is not None

    # Generated models.yaml is valid for ModelRegistry
    registry = ModelRegistry(tmp_path / ".batuta" / "config" / "models.yaml")
    assert registry.max_rank == 3
    assert registry.get_candidates(1)[0].provider == "google"

    # Generated sandbox.yaml updated profile & image
    sb_cfg = yaml.safe_load((tmp_path / ".batuta" / "config" / "sandbox.yaml").read_text("utf-8"))
    assert sb_cfg["drivers"]["docker"]["profile"] == "node"
    assert sb_cfg["drivers"]["docker"]["image"] == "batuta-sandbox:node"

    # .batuta/.env contains API key + generated control token and is gitignored
    dotenv_map = parse_dotenv_text((tmp_path / ".batuta" / ".env").read_text("utf-8"))
    assert dotenv_map["GEMINI_API_KEY"] == "gem-xyz"
    assert len(dotenv_map["BATUTA_CONTROL_TOKEN"]) >= 20
    assert ".batuta/.env" in (tmp_path / ".gitignore").read_text("utf-8")


def test_serve_localhost_auto_token_and_non_loopback_guard(monkeypatch, capsys) -> None:
    import pytest

    from batuta.cli import _resolve_serve_auth_token, build_parser
    from batuta.cli import main as cli_main

    monkeypatch.delenv("BATUTA_CONTROL_TOKEN", raising=False)
    monkeypatch.setenv("BATUTA_NO_DOTENV", "1")

    # 1. Loopback generates a strong ephemeral token automatically
    tok, auto = _resolve_serve_auth_token("127.0.0.1", None)
    assert auto is True
    assert len(tok) >= 24

    tok_explicit, auto_explicit = _resolve_serve_auth_token("0.0.0.0", "my-prod-secret")
    assert auto_explicit is False
    assert tok_explicit == "my-prod-secret"

    # 2. Non-loopback without token fails closed with exit code 2
    with pytest.raises(ValueError, match="non-loopback"):
        _resolve_serve_auth_token("0.0.0.0", None)

    rc = cli_main(["serve", "--host", "0.0.0.0"])
    assert rc == 2
    assert "BATUTA_CONTROL_TOKEN" in capsys.readouterr().err

    # 3. --open flag accepted by serve parser
    parsed = build_parser().parse_args(["serve", "--open", "--with-worker"])
    assert parsed.open is True
    assert parsed.with_worker is True
