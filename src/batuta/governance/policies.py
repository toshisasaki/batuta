import re

from batuta.governance.config import HitlPoliciesConfig

_SQL_DDL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ALTER TABLE", re.compile(r"\bALTER\s+TABLE\b", re.IGNORECASE)),
    ("DROP TABLE", re.compile(r"\bDROP\s+TABLE\b", re.IGNORECASE)),
    ("DROP COLUMN", re.compile(r"\bDROP\s+COLUMN\b", re.IGNORECASE)),
    ("TRUNCATE TABLE", re.compile(r"\bTRUNCATE\s+TABLE\b", re.IGNORECASE)),
    ("DROP INDEX", re.compile(r"\bDROP\s+INDEX\b", re.IGNORECASE)),
    (
        "CREATE INDEX CONCURRENTLY",
        re.compile(r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY\b", re.IGNORECASE),
    ),
    ("op.drop_table", re.compile(r"\bop\.drop_table\s*\(")),
    ("op.drop_column", re.compile(r"\bop\.drop_column\s*\(")),
    ("op.alter_column", re.compile(r"\bop\.alter_column\s*\(")),
)


class GovernancePolicyEngine:
    """Detects high-impact schema migrations, dependency upgrades, and security module changes."""

    def __init__(self, config: HitlPoliciesConfig | None = None) -> None:
        self.config = config or HitlPoliciesConfig()

    def _matches_migration(self, path_norm: str) -> bool:
        return any(pat.lower() in path_norm for pat in self.config.schema_migration_patterns)

    def _matches_dependency(self, path_norm: str) -> bool:
        basename = path_norm.rsplit("/", 1)[-1]
        for manifest in self.config.dependency_manifest_files:
            m_low = manifest.lower()
            if path_norm == m_low or path_norm.endswith(f"/{m_low}") or basename == m_low:
                return True
            if "dockerfile" in m_low and basename.startswith("dockerfile"):
                return True
        return False

    def _matches_security(self, path_norm: str) -> bool:
        for pat in self.config.security_module_patterns:
            p_low = pat.lower()
            if "/" in p_low or "." in p_low:
                if p_low in path_norm:
                    return True
            elif re.search(rf"(?:^|[/_.-]){re.escape(p_low)}(?:$|[/_.-])", path_norm):
                return True
        return False

    def evaluate_pre_flight_targets(self, target_files: list[str]) -> list[str]:
        triggers: list[str] = []
        for raw in target_files:
            norm = raw.replace("\\", "/").lower()
            if self.config.require_approval_on_schema_migration and self._matches_migration(norm):
                triggers.append(f"Schema migration path targeted: {raw}")
            if self.config.require_approval_on_dependency_change and self._matches_dependency(norm):
                triggers.append(f"Dependency manifest targeted: {raw}")
            if self.config.require_approval_on_security_module_change and self._matches_security(
                norm
            ):
                triggers.append(f"Security-sensitive module targeted: {raw}")
        return list(dict.fromkeys(triggers))

    def evaluate_post_patch_diff(self, modified_files: list[str], git_diff: str) -> list[str]:
        triggers = self.evaluate_pre_flight_targets(modified_files)

        if self.config.require_approval_on_schema_migration and git_diff:
            added_lines: list[str] = []
            for line in git_diff.splitlines():
                if not line.startswith("+") or line.startswith("+++"):
                    continue
                added_lines.append(line[1:])
            added_block = "\n".join(added_lines)
            for label, pattern in _SQL_DDL_PATTERNS:
                if pattern.search(added_block):
                    triggers.append(f"High-impact SQL/schema DDL detected in diff: {label}")

        return list(dict.fromkeys(triggers))
