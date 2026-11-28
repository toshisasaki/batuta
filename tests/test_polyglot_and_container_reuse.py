from pathlib import Path

from batuta.deliberation.repo_context import RepoContextExtractor
from batuta.knowledge.store import KnowledgeStore
from batuta.verification.diff_validator import DiffSpecValidator
from batuta.verification.project_detector import detect_project_toolchain


def test_auto_detect_rust_go_and_typescript_toolchains(tmp_path: Path) -> None:
    # 1. Rust
    rust_dir = tmp_path / "rust_repo"
    rust_dir.mkdir()
    (rust_dir / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
    rust_tc = detect_project_toolchain(rust_dir)
    assert rust_tc["build_commands"] == ["cargo check --quiet"]
    assert rust_tc["lint_commands"] == ["cargo clippy -- -D warnings"]
    assert rust_tc["test_commands"] == ["cargo test --quiet"]

    # 2. Go
    go_dir = tmp_path / "go_repo"
    go_dir.mkdir()
    (go_dir / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
    go_tc = detect_project_toolchain(go_dir)
    assert go_tc["build_commands"] == ["go build ./..."]
    assert go_tc["lint_commands"] == ["go vet ./..."]
    assert go_tc["test_commands"] == ["go test ./..."]

    # 3. TypeScript / Node
    ts_dir = tmp_path / "ts_repo"
    ts_dir.mkdir()
    (ts_dir / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    (ts_dir / "tsconfig.json").write_text("{}\n", encoding="utf-8")
    ts_tc = detect_project_toolchain(ts_dir)
    assert ts_tc["build_commands"] == ["npx --no-install tsc --noEmit"]
    assert ts_tc["lint_commands"] == ["npm run lint --if-present"]
    assert ts_tc["test_commands"] == ["npm test --if-present"]

    # 4. Polyglot allowlist in DiffSpecValidator
    safe = DiffSpecValidator.sanitize_test_plan_commands(
        [
            "cargo test --quiet",
            "go test ./...",
            "npm test --if-present",
            "vitest run",
            "cargo test && rm -rf /",
        ]
    )
    assert safe == ["cargo test --quiet", "go test ./...", "npm test --if-present", "vitest run"]

    # 5. Comment-insensitive structural symbol hashing for .ts, .rs, .go
    poly = tmp_path / "poly"
    poly.mkdir()
    ts_file = poly / "api.ts"
    rs_file = poly / "lib.rs"
    go_file = poly / "main.go"

    ts_file.write_text("export function greet(name: string): string { return name; }\n")
    rs_file.write_text("pub fn add(a: i32, b: i32) -> i32 { a + b }\n")
    go_file.write_text("package main\nfunc Compute(x int) int { return x }\n")

    h1 = KnowledgeStore.compute_ast_symbol_hashes(poly, ["api.ts", "lib.rs", "main.go"])
    assert set(h1.keys()) == {"api.ts", "lib.rs", "main.go"}

    # Add comments only -> hashes MUST stay identical
    ts_file.write_text(
        "// comment\n/* block */\nexport function greet(name: string): string { return name; }\n"
    )
    rs_file.write_text("// rust doc\npub fn add(a: i32, b: i32) -> i32 { a + b }\n")
    go_file.write_text("package main\n// go comment\nfunc Compute(x int) int { return x }\n")
    h2 = KnowledgeStore.compute_ast_symbol_hashes(poly, ["api.ts", "lib.rs", "main.go"])
    assert h2 == h1

    # Change exported signatures -> hashes MUST change
    ts_file.write_text(
        "export function greet(name: string, loud: boolean): string { return name; }\n"
    )
    rs_file.write_text("pub fn add(a: i64, b: i64, c: i64) -> i64 { a + b + c }\n")
    go_file.write_text("package main\nfunc Compute(x int, y int) int { return x + y }\n")
    h3 = KnowledgeStore.compute_ast_symbol_hashes(poly, ["api.ts", "lib.rs", "main.go"])
    assert h3["api.ts"] != h1["api.ts"]
    assert h3["lib.rs"] != h1["lib.rs"]
    assert h3["main.go"] != h1["main.go"]

    # RepoContextExtractor summarizes polyglot symbols cleanly
    summary = RepoContextExtractor.summarize_polyglot_symbols(ts_file.read_text(), "api.ts")
    assert "export function greet" in summary


def test_monorepo_target_aware_detection_and_pnpm_yarn_bun_package_managers(
    tmp_path: Path,
) -> None:
    from batuta.verification.gate_runner import VerificationGateRunner

    mono = tmp_path / "monorepo"
    mono.mkdir()
    (mono / "pyproject.toml").write_text('[project]\nname = "root"\n', encoding="utf-8")

    # Nested pnpm TypeScript web package
    web = mono / "services" / "web"
    (web / "src").mkdir(parents=True)
    (web / "package.json").write_text('{"name":"web"}\n', encoding="utf-8")
    (web / "tsconfig.json").write_text("{}\n", encoding="utf-8")
    (web / "pnpm-lock.yaml").write_text("lockfileVersion: 9.0\n", encoding="utf-8")
    (web / "src" / "app.ts").write_text("export const x = 1;\n", encoding="utf-8")

    # Nested Rust crate
    crate = mono / "crates" / "core"
    (crate / "src").mkdir(parents=True)
    (crate / "Cargo.toml").write_text('[package]\nname = "core"\n', encoding="utf-8")
    (crate / "src" / "lib.rs").write_text("pub fn ok() -> bool { true }\n", encoding="utf-8")

    # Targeting services/web selects pnpm sub-package commands (not root Python)
    web_tc = detect_project_toolchain(mono, target_files=["services/web/src/app.ts"])
    assert web_tc["build_commands"] == ["pnpm --dir services/web exec tsc --noEmit"]
    assert web_tc["lint_commands"] == ["pnpm --dir services/web run --if-present lint"]
    assert web_tc["test_commands"] == ["pnpm --dir services/web run --if-present test"]

    # Targeting both web + rust crate merges both sub-packages cleanly
    multi_tc = detect_project_toolchain(
        mono, target_files=["services/web/src/app.ts", "crates/core/src/lib.rs"]
    )
    assert "pnpm --dir services/web run --if-present test" in multi_tc["test_commands"]
    assert "cargo test --quiet --manifest-path crates/core/Cargo.toml" in multi_tc["test_commands"]

    # VerificationGateRunner forwards task target_files to detect_project_toolchain
    unit_cmds = VerificationGateRunner.resolve_gate_commands(
        "UNIT_TESTS",
        {"repo_url": str(mono), "target_files": ["services/web/src/app.ts"]},
    )
    assert unit_cmds == [["pnpm", "--dir", "services/web", "run", "--if-present", "test"]]

    # Yarn and Bun root detection
    yarn_dir = tmp_path / "yarn_repo"
    yarn_dir.mkdir()
    (yarn_dir / "package.json").write_text('{"name":"y"}\n', encoding="utf-8")
    (yarn_dir / "yarn.lock").write_text("# yarn lockfile\n", encoding="utf-8")
    assert detect_project_toolchain(yarn_dir)["test_commands"] == ["yarn test"]

    bun_dir = tmp_path / "bun_repo"
    bun_dir.mkdir()
    (bun_dir / "package.json").write_text('{"name":"b"}\n', encoding="utf-8")
    (bun_dir / "bun.lock").write_text("{}\n", encoding="utf-8")
    assert detect_project_toolchain(bun_dir)["test_commands"] == ["bun test"]

    # Root with BOTH pyproject.toml and package.json respects target file extension (.py -> python)
    hybrid = tmp_path / "hybrid_repo"
    (hybrid / "src").mkdir(parents=True)
    (hybrid / "pyproject.toml").write_text('[project]\nname = "hybrid"\n', encoding="utf-8")
    (hybrid / "package.json").write_text('{"name":"hybrid"}\n', encoding="utf-8")
    (hybrid / "src" / "worker.py").write_text("x = 1\n", encoding="utf-8")
    py_tc = detect_project_toolchain(hybrid, target_files=["src/worker.py"])
    assert py_tc["test_commands"] == ["pytest -q"]

    # pnpm/yarn/bun commands pass DiffSpecValidator allowlist
    assert DiffSpecValidator.sanitize_test_plan_commands(
        ["pnpm test", "yarn test", "bun test", "bunx vitest"]
    ) == ["pnpm test", "yarn test", "bun test", "bunx vitest"]
