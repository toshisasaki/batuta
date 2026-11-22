from pathlib import Path


def detect_project_toolchain(repo_path: str | Path) -> dict[str, list[str]]:
    """Auto-detects build, lint, and test commands from root project manifest files."""
    root = Path(repo_path)

    if (root / "pyproject.toml").exists():
        return {
            "build_commands": ["python -m compileall -q ."],
            "lint_commands": ["ruff check ."],
            "test_commands": ["pytest -q"],
        }

    if (root / "Cargo.toml").exists():
        return {
            "build_commands": ["cargo check --quiet"],
            "lint_commands": ["cargo clippy -- -D warnings"],
            "test_commands": ["cargo test --quiet"],
        }

    if (root / "go.mod").exists():
        return {
            "build_commands": ["go build ./..."],
            "lint_commands": ["go vet ./..."],
            "test_commands": ["go test ./..."],
        }

    if (root / "package.json").exists():
        build_cmds = ["npx --no-install tsc --noEmit"] if (root / "tsconfig.json").exists() else []
        return {
            "build_commands": build_cmds,
            "lint_commands": ["npm run lint --if-present"],
            "test_commands": ["npm test --if-present"],
        }

    return {
        "build_commands": ["python -m compileall -q ."],
        "lint_commands": ["ruff check ."],
        "test_commands": ["pytest -q"],
    }
