import subprocess
from pathlib import Path

from batuta.knowledge.curator_agent import RetrospectiveCuratorAgent
from batuta.knowledge.schemas import KnowledgeEntry
from batuta.knowledge.store import KnowledgeStore


def _git_commit(repo_dir: Path, message: str) -> str:
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo_dir),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            message,
        ],
        check=True,
        capture_output=True,
    )
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def test_ast_symbol_hash_ignores_comments_but_flags_signature_changes(tmp_path):
    subprocess.run(["git", "init", "-b", "main", str(tmp_path)], check=True, capture_output=True)
    (tmp_path / "src").mkdir()
    svc = tmp_path / "src" / "service.py"
    svc.write_text("def process(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    _git_commit(tmp_path, "v1")

    blobs_v1 = KnowledgeStore.compute_git_blob_shas(tmp_path, ["src/service.py"])
    asts_v1 = KnowledgeStore.compute_ast_symbol_hashes(tmp_path, ["src/service.py"])

    store = KnowledgeStore(tmp_path / ".batuta" / "knowledge")
    store.entries["INV-SVC"] = KnowledgeEntry(
        entry_id="INV-SVC",
        category="INVARIANT",
        target_files=["src/service.py"],
        git_blob_sha=blobs_v1["src/service.py"],
        ast_symbol_hash=asts_v1["src/service.py"],
        content="process() must stay pure",
        state="ACTIVE",
    )

    # Comment-only edit: blob SHA changes, AST symbol hash stays identical -> stays ACTIVE
    svc.write_text(
        "# added comment\ndef process(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
    )
    _git_commit(tmp_path, "comment only")
    blobs_v2 = KnowledgeStore.compute_git_blob_shas(tmp_path, ["src/service.py"])
    asts_v2 = KnowledgeStore.compute_ast_symbol_hashes(tmp_path, ["src/service.py"])
    assert blobs_v2["src/service.py"] != blobs_v1["src/service.py"]
    assert asts_v2["src/service.py"] == asts_v1["src/service.py"]

    hyd_v2 = store.hydrate_for_files(
        ["src/service.py"], current_blob_shas=blobs_v2, current_ast_hashes=asts_v2
    )
    assert len(hyd_v2["active"]) == 1
    assert len(hyd_v2["suspect"]) == 0
    assert store.entries["INV-SVC"].state == "ACTIVE"

    # Signature change: AST symbol hash changes -> transitions to SUSPECT
    svc.write_text(
        "def process(x: int, y: int) -> int:\n    return x + y\n",
        encoding="utf-8",
    )
    _git_commit(tmp_path, "sig change")
    blobs_v3 = KnowledgeStore.compute_git_blob_shas(tmp_path, ["src/service.py"])
    asts_v3 = KnowledgeStore.compute_ast_symbol_hashes(tmp_path, ["src/service.py"])
    assert asts_v3["src/service.py"] != asts_v1["src/service.py"]

    hyd_v3 = store.hydrate_for_files(
        ["src/service.py"], current_blob_shas=blobs_v3, current_ast_hashes=asts_v3
    )
    assert len(hyd_v3["active"]) == 0
    assert len(hyd_v3["suspect"]) == 1
    assert store.entries["INV-SVC"].state == "SUSPECT"


def test_post_merge_curator_updates_arch_map_and_deprecates_deleted_files(tmp_path):
    subprocess.run(["git", "init", "-b", "main", str(tmp_path)], check=True, capture_output=True)
    (tmp_path / "src").mkdir()
    legacy = tmp_path / "src" / "legacy.py"
    legacy.write_text("def old_fn():\n    return 0\n", encoding="utf-8")
    _git_commit(tmp_path, "initial")

    kdir = tmp_path / ".batuta" / "knowledge"
    store = KnowledgeStore(kdir)
    store.entries["INV-LEG"] = KnowledgeEntry(
        entry_id="INV-LEG",
        category="INVARIANT",
        target_files=["src/legacy.py"],
        content="Legacy invariant",
        state="ACTIVE",
    )
    store.save()

    # Delete src/legacy.py and add src/new_engine.py
    legacy.unlink()
    (tmp_path / "src" / "new_engine.py").write_text(
        "class Engine:\n    def execute(self) -> bool:\n        return True\n",
        encoding="utf-8",
    )
    merge_sha = _git_commit(tmp_path, "replace legacy with new_engine")

    curator = RetrospectiveCuratorAgent(store, dry_run=True)
    report = curator.sync_merged_pr(
        ticket_id="T-MERGE-1",
        repo_path=tmp_path,
        merge_commit_sha=merge_sha,
        persist=True,
    )

    assert store.entries["INV-LEG"].state == "SUSPECT"
    assert any(
        e.category == "COMPONENT_BOUNDARY" and "src/new_engine.py" in e.target_files
        for e in store.entries.values()
    )
    assert any(a.action_type == "CREATE" for a in report.actions_taken)

    # Second invalidation transitions SUSPECT -> QUARANTINED (quarantine.json)
    curator.sync_merged_pr(
        ticket_id="T-MERGE-1",
        repo_path=tmp_path,
        merge_commit_sha=merge_sha,
        persist=True,
    )
    assert "INV-LEG" in store.quarantined
    assert "INV-LEG" not in store.entries

    reloaded = KnowledgeStore(kdir)
    assert "INV-LEG" in reloaded.quarantined
    assert any(
        e.category == "COMPONENT_BOUNDARY" and "src/new_engine.py" in e.target_files
        for e in reloaded.entries.values()
    )


def test_post_merge_curator_indexes_polyglot_ts_go_rust_modules_and_skips_tests(tmp_path):
    subprocess.run(["git", "init", "-b", "main", str(tmp_path)], check=True, capture_output=True)
    (tmp_path / "README.md").write_text("# polyglot\n", encoding="utf-8")
    _git_commit(tmp_path, "initial")

    (tmp_path / "pkg" / "billing").mkdir(parents=True)
    (tmp_path / "pkg" / "billing" / "checkout.go").write_text(
        "package billing\n\nfunc ChargeOrder(id string) error { return nil }\n",
        encoding="utf-8",
    )
    (tmp_path / "app" / "web").mkdir(parents=True)
    (tmp_path / "app" / "web" / "auth.ts").write_text(
        "export async function verifySession(token: string): Promise<boolean> { return true; }\n",
        encoding="utf-8",
    )
    (tmp_path / "app" / "web" / "auth.test.ts").write_text(
        "export function testSession() {}\n",
        encoding="utf-8",
    )
    (tmp_path / "lib" / "core").mkdir(parents=True)
    (tmp_path / "lib" / "core" / "engine.rs").write_text(
        "pub fn run_engine(jobs: usize) -> bool { jobs > 0 }\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "tests").mkdir(parents=True)
    (tmp_path / "src" / "tests" / "test_skip.py").write_text(
        "def test_nothing():\n    assert True\n",
        encoding="utf-8",
    )
    merge_sha = _git_commit(tmp_path, "add polyglot modules")

    store = KnowledgeStore(tmp_path / ".batuta" / "knowledge")
    curator = RetrospectiveCuratorAgent(store, dry_run=True)
    curator.sync_merged_pr(
        ticket_id="T-POLY-MERGE",
        repo_path=tmp_path,
        merge_commit_sha=merge_sha,
        persist=True,
    )

    by_target = {
        e.target_files[0]: e
        for e in store.entries.values()
        if e.category == "COMPONENT_BOUNDARY" and e.target_files
    }
    assert "pkg/billing/checkout.go" in by_target
    assert "ChargeOrder" in by_target["pkg/billing/checkout.go"].content
    assert by_target["pkg/billing/checkout.go"].ast_symbol_hash is not None

    assert "app/web/auth.ts" in by_target
    assert "verifySession" in by_target["app/web/auth.ts"].content

    assert "lib/core/engine.rs" in by_target
    assert "run_engine" in by_target["lib/core/engine.rs"].content

    assert "app/web/auth.test.ts" not in by_target
    assert "src/tests/test_skip.py" not in by_target


def test_post_merge_curator_handles_real_two_parent_merge_commit_and_non_ast_files(tmp_path):
    subprocess.run(["git", "init", "-b", "main", str(tmp_path)], check=True, capture_output=True)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "config.yaml").write_text("mode: v1\n", encoding="utf-8")
    _git_commit(tmp_path, "base")

    # Create a real feature branch and merge with --no-ff (2-parent merge commit)
    subprocess.run(
        ["git", "-C", str(tmp_path), "checkout", "-b", "feat/merge-test"],
        check=True,
        capture_output=True,
    )
    (tmp_path / "src" / "config.yaml").write_text("mode: v2\n", encoding="utf-8")
    (tmp_path / "src" / "merged_mod.py").write_text(
        "def merged_handler() -> str:\n    return 'ok'\n", encoding="utf-8"
    )
    _git_commit(tmp_path, "feature work")

    subprocess.run(
        ["git", "-C", str(tmp_path), "checkout", "main"], check=True, capture_output=True
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "merge",
            "--no-ff",
            "feat/merge-test",
            "-m",
            "Merge feature branch",
        ],
        check=True,
        capture_output=True,
    )
    merge_sha = subprocess.run(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    store = KnowledgeStore(tmp_path / ".batuta" / "knowledge")
    # Non-AST file with non-empty ast_symbol_hash must NOT falsely validate via vacuous all([])
    store.entries["INV-YAML"] = KnowledgeEntry(
        entry_id="INV-YAML",
        category="INVARIANT",
        target_files=["src/config.yaml"],
        ast_symbol_hash="deadbeef12345678",
        content="YAML schema invariant",
        state="ACTIVE",
    )
    store.save()

    curator = RetrospectiveCuratorAgent(store, dry_run=True)
    curator.sync_merged_pr(
        ticket_id="T-REAL-MERGE",
        repo_path=tmp_path,
        merge_commit_sha=merge_sha,
        persist=True,
    )

    assert store.entries["INV-YAML"].state == "SUSPECT"
    assert any(
        e.category == "COMPONENT_BOUNDARY" and "src/merged_mod.py" in e.target_files
        for e in store.entries.values()
    )
