from pathlib import Path
from typing import Literal

_ToolchainKind = Literal["python", "rust", "go", "node"]


def _detect_manifest_kind(directory: Path) -> _ToolchainKind | None:
    if (directory / "Cargo.toml").exists():
        return "rust"
    if (directory / "go.mod").exists():
        return "go"
    if (directory / "package.json").exists():
        return "node"
    if (
        (directory / "pyproject.toml").exists()
        or (directory / "setup.py").exists()
        or (directory / "requirements.txt").exists()
    ):
        return "python"
    return None


def _detect_node_package_manager(
    pkg_dir: Path, root: Path
) -> Literal["pnpm", "yarn", "bun", "npm"]:
    cur = pkg_dir
    while True:
        if (cur / "pnpm-lock.yaml").exists():
            return "pnpm"
        if (cur / "yarn.lock").exists():
            return "yarn"
        if (cur / "bun.lockb").exists() or (cur / "bun.lock").exists():
            return "bun"
        if cur == root or cur.parent == cur:
            break
        cur = cur.parent
    return "npm"


def _commands_for_package(pkg_dir: Path, root: Path, kind: _ToolchainKind) -> dict[str, list[str]]:
    rel_path = pkg_dir.relative_to(root).as_posix()
    is_root = rel_path in ("", ".")

    if kind == "python":
        target = "." if is_root else rel_path
        return {
            "build_commands": [f"python -m compileall -q {target}"],
            "lint_commands": [f"ruff check {target}"],
            "test_commands": ["pytest -q" if is_root else f"pytest -q {target}"],
        }

    if kind == "rust":
        if is_root:
            return {
                "build_commands": ["cargo check --quiet"],
                "lint_commands": ["cargo clippy -- -D warnings"],
                "test_commands": ["cargo test --quiet"],
            }
        manifest = f"{rel_path}/Cargo.toml"
        return {
            "build_commands": [f"cargo check --quiet --manifest-path {manifest}"],
            "lint_commands": [f"cargo clippy --manifest-path {manifest} -- -D warnings"],
            "test_commands": [f"cargo test --quiet --manifest-path {manifest}"],
        }

    if kind == "go":
        pkg_pattern = "./..." if is_root else f"./{rel_path}/..."
        return {
            "build_commands": [f"go build {pkg_pattern}"],
            "lint_commands": [f"go vet {pkg_pattern}"],
            "test_commands": [f"go test {pkg_pattern}"],
        }

    # Node / TypeScript
    pm = _detect_node_package_manager(pkg_dir, root)
    has_ts = (pkg_dir / "tsconfig.json").exists()
    build_cmds: list[str] = []
    if has_ts:
        if pm == "pnpm":
            build_cmds = (
                ["pnpm exec tsc --noEmit"]
                if is_root
                else [f"pnpm --dir {rel_path} exec tsc --noEmit"]
            )
        elif pm == "bun":
            build_cmds = (
                ["bunx tsc --noEmit"]
                if is_root
                else [f"bunx tsc --noEmit -p {rel_path}/tsconfig.json"]
            )
        else:
            build_cmds = (
                ["npx --no-install tsc --noEmit"]
                if is_root
                else [f"npx --no-install tsc --noEmit -p {rel_path}/tsconfig.json"]
            )

    if pm == "pnpm":
        prefix = "pnpm" if is_root else f"pnpm --dir {rel_path}"
        return {
            "build_commands": build_cmds,
            "lint_commands": [f"{prefix} run --if-present lint"],
            "test_commands": [f"{prefix} run --if-present test"],
        }
    if pm == "yarn":
        prefix = "yarn" if is_root else f"yarn --cwd {rel_path}"
        return {
            "build_commands": build_cmds,
            "lint_commands": [f"{prefix} run lint"],
            "test_commands": [f"{prefix} test"],
        }
    if pm == "bun":
        prefix = "bun" if is_root else f"bun --cwd {rel_path}"
        return {
            "build_commands": build_cmds,
            "lint_commands": [f"{prefix} run lint"],
            "test_commands": [f"{prefix} test"],
        }

    prefix = "npm" if is_root else f"npm --prefix {rel_path}"
    return {
        "build_commands": build_cmds,
        "lint_commands": [f"{prefix} run lint --if-present"],
        "test_commands": [f"{prefix} test --if-present"],
    }


def _find_nearest_package_for_target(
    root: Path, rel_target: str
) -> tuple[Path, _ToolchainKind] | None:
    clean = rel_target.strip().replace("\\", "/").lstrip("/")
    if not clean or ".." in Path(clean).parts:
        return None
    candidate = (root / clean).resolve()
    if root not in candidate.parents and candidate != root:
        return None
    cur = candidate if candidate.is_dir() else candidate.parent
    while True:
        kind = _detect_manifest_kind(cur)
        if kind is not None:
            return cur, kind
        if cur == root or cur.parent == cur:
            break
        cur = cur.parent
    return None


def detect_project_toolchain(
    repo_path: str | Path,
    target_files: list[str] | None = None,
) -> dict[str, list[str]]:
    """Auto-detects build, lint, and test commands (target-aware for monorepos + pnpm/yarn/bun)."""
    root = Path(repo_path).resolve()

    discovered: list[tuple[Path, _ToolchainKind]] = []
    seen_dirs: set[tuple[Path, _ToolchainKind]] = set()
    if target_files:
        for tf in target_files:
            found = _find_nearest_package_for_target(root, tf)
            if found is not None and found not in seen_dirs:
                seen_dirs.add(found)
                discovered.append(found)

    if discovered:
        build_all: list[str] = []
        lint_all: list[str] = []
        test_all: list[str] = []
        for pkg_dir, kind in discovered:
            cmds = _commands_for_package(pkg_dir, root, kind)
            build_all.extend(cmds["build_commands"])
            lint_all.extend(cmds["lint_commands"])
            test_all.extend(cmds["test_commands"])
        return {
            "build_commands": list(dict.fromkeys(build_all)),
            "lint_commands": list(dict.fromkeys(lint_all)),
            "test_commands": list(dict.fromkeys(test_all)),
        }

    # Fallback: root manifest detection (preserving root-level precedence: pyproject > Cargo > go > package)
    if (root / "pyproject.toml").exists():
        return _commands_for_package(root, root, "python")
    if (root / "Cargo.toml").exists():
        return _commands_for_package(root, root, "rust")
    if (root / "go.mod").exists():
        return _commands_for_package(root, root, "go")
    if (root / "package.json").exists():
        return _commands_for_package(root, root, "node")
    if (root / "setup.py").exists() or (root / "requirements.txt").exists():
        return _commands_for_package(root, root, "python")

    return {
        "build_commands": ["python -m compileall -q ."],
        "lint_commands": ["ruff check ."],
        "test_commands": ["pytest -q"],
    }
