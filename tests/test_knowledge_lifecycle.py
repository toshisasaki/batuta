import subprocess
from datetime import UTC, datetime, timedelta

from batuta.knowledge.schemas import CandidateInsight, KnowledgeEntry
from batuta.knowledge.store import KnowledgeStore


def test_knowledge_store_atomic_save_and_reload(tmp_path):
    store = KnowledgeStore(tmp_path)
    store.entries["INV-100"] = KnowledgeEntry(
        entry_id="INV-100",
        category="INVARIANT",
        target_files=["src/app.py"],
        content="Must remain pure",
        state="ACTIVE",
    )
    store.add_insight(
        "LES-100",
        CandidateInsight(
            category="FAILURE_LESSON",
            target_files=["src/app.py"],
            summary="Use safe_load",
            evidence="Semgrep flagged yaml.load",
        ),
    )
    store.quarantined["OBS-1"] = KnowledgeEntry(
        entry_id="OBS-1",
        category="GOTCHA",
        target_files=["src/old.py"],
        content="Deprecated rule",
        state="QUARANTINED",
        quarantined_at=datetime.now(UTC).isoformat(),
    )
    store.save()

    reloaded = KnowledgeStore(tmp_path)
    assert "INV-100" in reloaded.entries
    assert "LES-100" in reloaded.entries
    assert "OBS-1" in reloaded.quarantined


def test_real_git_blob_sha_staleness_check(tmp_path):
    subprocess.run(["git", "init", "-b", "main", str(tmp_path)], check=True, capture_output=True)
    app_file = tmp_path / "app.py"
    app_file.write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "app.py"], check=True, capture_output=True)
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
        capture_output=True,
    )

    shas_v1 = KnowledgeStore.compute_git_blob_shas(tmp_path, ["app.py"])
    assert "app.py" in shas_v1

    kdir = tmp_path / ".batuta" / "knowledge"
    store = KnowledgeStore(kdir)
    store.entries["INV-APP"] = KnowledgeEntry(
        entry_id="INV-APP",
        category="INVARIANT",
        target_files=["app.py"],
        git_blob_sha=shas_v1["app.py"],
        content="v1 invariant",
        state="ACTIVE",
    )

    hydrated_v1 = store.hydrate_for_files(["app.py"], current_blob_shas=shas_v1)
    assert len(hydrated_v1["active"]) == 1
    assert len(hydrated_v1["suspect"]) == 0

    app_file.write_text("print('v2')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "app.py"], check=True, capture_output=True)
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
            "v2",
        ],
        check=True,
        capture_output=True,
    )
    shas_v2 = KnowledgeStore.compute_git_blob_shas(tmp_path, ["app.py"])
    assert shas_v2["app.py"] != shas_v1["app.py"]

    hydrated_v2 = store.hydrate_for_files(["app.py"], current_blob_shas=shas_v2)
    assert len(hydrated_v2["active"]) == 0
    assert len(hydrated_v2["suspect"]) == 1
    assert store.entries["INV-APP"].state == "SUSPECT"


def test_unreferenced_runs_and_30_day_quarantine_prune(tmp_path):
    store = KnowledgeStore(tmp_path)
    store.entries["INV-001"] = KnowledgeEntry(
        entry_id="INV-001",
        category="INVARIANT",
        target_files=["src/core.py"],
        content="Core invariant",
        state="ACTIVE",
    )

    for _ in range(4):
        actions = store.record_file_touch(["src/core.py"], referenced_entry_ids=[])
        assert actions == []
        assert store.entries["INV-001"].state == "ACTIVE"

    actions_5 = store.record_file_touch(["src/core.py"], referenced_entry_ids=[])
    assert len(actions_5) == 1
    assert actions_5[0].action_type == "MARK_SUSPECT"
    assert store.entries["INV-001"].state == "SUSPECT"

    q_action = store.transition_entry("INV-001", validated=False)
    assert q_action.action_type == "QUARANTINE"
    assert "INV-001" in store.quarantined
    assert store.quarantined["INV-001"].quarantined_at is not None

    future = datetime.now(UTC) + timedelta(days=31)
    pruned = store.prune_expired_quarantine(now=future)
    assert len(pruned) == 1
    assert pruned[0].action_type == "PRUNE"
    assert "INV-001" not in store.quarantined


def test_hydration_suspect_and_unreferenced_runs_persist_across_save_and_reload(tmp_path):
    kdir = tmp_path / "k"
    store = KnowledgeStore(kdir)
    store.entries["INV-PERSIST"] = KnowledgeEntry(
        entry_id="INV-PERSIST",
        category="INVARIANT",
        target_files=["src/core.py"],
        git_blob_sha="blob-v1",
        content="Must survive save",
        state="ACTIVE",
    )
    store.entries["INV-TOUCH"] = KnowledgeEntry(
        entry_id="INV-TOUCH",
        category="INVARIANT",
        target_files=["src/other.py"],
        content="Track unreferenced runs across saves",
        state="ACTIVE",
    )
    store.entries["INV-MULTI"] = KnowledgeEntry(
        entry_id="INV-MULTI",
        category="INVARIANT",
        target_files=["src/a.py", "src/b.py"],
        git_blob_sha="blob-a",
        content="Multi-file invariant should not false-suspect on b.py blob",
        state="ACTIVE",
    )
    store.save()

    # Reload from disk (now in _loaded_entry_ids), mutate via hydrate & record_file_touch, and save
    s2 = KnowledgeStore(kdir)
    s2.hydrate_for_files(
        ["src/core.py", "src/a.py", "src/b.py"],
        current_blob_shas={"src/core.py": "blob-v2", "src/a.py": "blob-a", "src/b.py": "blob-b"},
    )
    s2.record_file_touch(["src/other.py"], referenced_entry_ids=[])
    s2.save()

    s3 = KnowledgeStore(kdir)
    assert s3.entries["INV-PERSIST"].state == "SUSPECT"
    assert s3.entries["INV-TOUCH"].unreferenced_runs == 1
    assert s3.entries["INV-MULTI"].state == "ACTIVE"
