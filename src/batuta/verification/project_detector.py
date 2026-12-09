import json
import shlex
from pathlib import Path
from typing import Literal

_ToolchainKind = Literal["python", "rust", "go", "node"]

_EXT_TO_TOOLCHAIN: dict[str, _ToolchainKind] = {
    ".py": "python",
    ".rs": "rust",
    ".go": "go",
    ".ts": "node",
    ".tsx": "node",
    ".js": "node",
    ".jsx": "node",
    ".mjs": "node",
    ".cjs": "node",
}


def _has_manifest_for_kind(directory: Path, kind: _ToolchainKind) -> bool:
    if kind == "rust":
        return (directory / "Cargo.toml").exists()
    if kind == "go":
        return (directory / "go.mod").exists()
    if kind == "node":
        return (directory / "package.json").exists()
    return (
        (directory / "pyproject.toml").exists()
        or (directory / "setup.py").exists()
        or (directory / "requirements.txt").exists()
    )


def _detect_manifest_kind(
    directory: Path, preferred_kind: _ToolchainKind | None = None
) -> _ToolchainKind | None:
    if preferred_kind is not None and _has_manifest_for_kind(directory, preferred_kind):
        return preferred_kind
    for kind in ("rust", "go", "node", "python"):
        if _has_manifest_for_kind(directory, kind):  # type: ignore[arg-type]
            return kind  # type: ignore[return-value]
    return None


def _package_json_has_script(pkg_dir: Path, script_name: str) -> bool:
    pkg_json = pkg_dir / "package.json"
    if not pkg_json.is_file():
        return False
    try:
        data = json.loads(pkg_json.read_text(encoding="utf-8"))
        scripts = data.get("scripts")
        if isinstance(scripts, dict):
            return script_name in scripts
        return False
    except Exception:
        return True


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
    quoted_rel = shlex.quote(rel_path)

    if kind == "python":
        target = "." if is_root else quoted_rel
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
        manifest = shlex.quote(f"{rel_path}/Cargo.toml")
        return {
            "build_commands": [f"cargo check --quiet --manifest-path {manifest}"],
            "lint_commands": [f"cargo clippy --manifest-path {manifest} -- -D warnings"],
            "test_commands": [f"cargo test --quiet --manifest-path {manifest}"],
        }

    if kind == "go":
        if is_root:
            return {
                "build_commands": ["go build ./..."],
                "lint_commands": ["go vet ./..."],
                "test_commands": ["go test ./..."],
            }
        return {
            "build_commands": [f"go -C {quoted_rel} build ./..."],
            "lint_commands": [f"go -C {quoted_rel} vet ./..."],
            "test_commands": [f"go -C {quoted_rel} test ./..."],
        }

    # Node / TypeScript
    pm = _detect_node_package_manager(pkg_dir, root)
    has_ts = (pkg_dir / "tsconfig.json").exists()
    tsconfig_arg = shlex.quote(f"{rel_path}/tsconfig.json")
    build_cmds: list[str] = []
    if has_ts:
        if pm == "pnpm":
            build_cmds = (
                ["pnpm exec tsc --noEmit"]
                if is_root
                else [f"pnpm --dir {quoted_rel} exec tsc --noEmit"]
            )
        elif pm == "bun":
            build_cmds = (
                ["bunx tsc --noEmit"] if is_root else [f"bunx tsc --noEmit -p {tsconfig_arg}"]
            )
        else:
            build_cmds = (
                ["npx --no-install tsc --noEmit"]
                if is_root
                else [f"npx --no-install tsc --noEmit -p {tsconfig_arg}"]
            )

    if pm == "pnpm":
        prefix = "pnpm" if is_root else f"pnpm --dir {quoted_rel}"
        return {
            "build_commands": build_cmds,
            "lint_commands": [f"{prefix} run --if-present lint"],
            "test_commands": [f"{prefix} run --if-present test"],
        }
    if pm == "yarn":
        prefix = "yarn" if is_root else f"yarn --cwd {quoted_rel}"
        lint_cmds = [f"{prefix} run lint"] if _package_json_has_script(pkg_dir, "lint") else []
        return {
            "build_commands": build_cmds,
            "lint_commands": lint_cmds,
            "test_commands": [f"{prefix} test"],
        }
    if pm == "bun":
        prefix = "bun" if is_root else f"bun --cwd {quoted_rel}"
        lint_cmds = [f"{prefix} run lint"] if _package_json_has_script(pkg_dir, "lint") else []
        return {
            "build_commands": build_cmds,
            "lint_commands": lint_cmds,
            "test_commands": [f"{prefix} test"],
        }

    prefix = "npm" if is_root else f"npm --prefix {quoted_rel}"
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
    preferred_kind = _EXT_TO_TOOLCHAIN.get(Path(clean).suffix.lower())
    cur = candidate if candidate.is_dir() else candidate.parent
    while True:
        kind = _detect_manifest_kind(cur, preferred_kind=preferred_kind)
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
