import json
from pathlib import Path

from batuta.cli_diagnostics import run_init
from batuta.dashboard import load_static_asset
from batuta.graph.sqlite_checkpointer import SqliteCheckpointSaver
from batuta.graph.state import Phase1TaskInput
from batuta.knowledge.store import KnowledgeStore
from batuta.verification.gate_runner import VerificationGateRunner


def test_v11_a_init_writes_valid_knowledge_store_json_schemas(tmp_path: Path) -> None:
    run_init(tmp_path)
    kdir = tmp_path / ".batuta" / "knowledge"

    arch = json.loads((kdir / "architecture_map.json").read_text(encoding="utf-8"))
    lessons = json.loads((kdir / "failure_lessons.json").read_text(encoding="utf-8"))
    quarantine = json.loads((kdir / "quarantine.json").read_text(encoding="utf-8"))

    assert arch == {"entries": []}
    assert lessons == {"entries": []}
    assert quarantine == {"quarantined_entries": []}

    # KnowledgeStore loads the scaffolded files cleanly with zero errors
    store = KnowledgeStore(kdir)
    assert store.entries == {}
    assert store.quarantined == {}


def test_v11_b_polyglot_toolchain_not_bypassed_by_default_task_commands(tmp_path: Path) -> None:
    rust_repo = tmp_path / "rust_app"
    rust_repo.mkdir()
    (rust_repo / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")

    task = Phase1TaskInput(
        ticket_id="RS-1",
        repo_url=str(rust_repo),
        title="Fix borrow error",
        description="Fix lifetime annotation",
    )
    assert task.lint_commands == []
    assert task.test_commands == []

    task_dict = task.model_dump()
    assert VerificationGateRunner.resolve_gate_commands("BUILD", task_dict) == [
        ["cargo", "check", "--quiet"]
    ]
    assert VerificationGateRunner.resolve_gate_commands("LINTER", task_dict) == [
        ["cargo", "clippy", "--", "-D", "warnings"]
    ]
    assert VerificationGateRunner.resolve_gate_commands("UNIT_TESTS", task_dict) == [
        ["cargo", "test", "--quiet"]
    ]

    # Bundled semgrep-rules.yaml resolves for arapuca_process even outside Batuta repo
    semgrep_cmds = VerificationGateRunner.resolve_gate_commands(
        "SEMGREP_SAST", task_dict, driver="arapuca_process"
    )
    assert semgrep_cmds[0][0] == "semgrep"
    assert semgrep_cmds[0][3].endswith("semgrep-rules.yaml")


def test_v11_c_pwa_subscribes_to_live_sse_stream_and_v11_d_lazy_checkpointer(
    tmp_path: Path,
) -> None:
    html_bytes, _ = load_static_asset("index.html")
    html_text = html_bytes.decode("utf-8")
    assert "async function connectLiveSse()" in html_text
    assert 'fetch("/sse"' in html_text
    assert "event: hitl_interrupt" in html_text

    # Lazy checkpointer startup does not eagerly load all threads into memory
    saver = SqliteCheckpointSaver(tmp_path / "lazy.db")
    assert len(saver.storage) == 0
