from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from batuta.defaults import resolve_config_path


class CircuitBreakerConfig(BaseModel):
    max_tokens_per_ticket: int = Field(default=120000, ge=1)
    max_cost_usd_per_ticket: float = Field(default=2.50, gt=0.0)
    max_wall_time_seconds_per_ticket: float = Field(default=1800.0, gt=0.0)
    max_daily_cost_usd: float = Field(default=50.00, gt=0.0)


class HitlPoliciesConfig(BaseModel):
    require_approval_on_schema_migration: bool = True
    require_approval_on_dependency_change: bool = True
    require_approval_on_security_module_change: bool = True
    schema_migration_patterns: list[str] = Field(
        default_factory=lambda: ["migrations/", "alembic/", "schema.sql"]
    )
    dependency_manifest_files: list[str] = Field(
        default_factory=lambda: [
            "pyproject.toml",
            "requirements.txt",
            "poetry.lock",
            "uv.lock",
            "package.json",
            "package-lock.json",
            "pnpm-lock.yaml",
            "yarn.lock",
            "go.mod",
            "go.sum",
            "Cargo.toml",
            "Cargo.lock",
            "Dockerfile",
            "docker/Dockerfile.sandbox",
        ]
    )
    security_module_patterns: list[str] = Field(
        default_factory=lambda: [
            "auth",
            "crypto",
            "rbac",
            "jwt",
            "oauth",
            "secrets",
            ".github/workflows/",
        ]
    )


class NotificationsConfig(BaseModel):
    enabled: bool = True
    webhook_urls: list[str] = Field(default_factory=list)
    ntfy_topic_url: str | None = None
    timeout_seconds: int = 5
    webhook_secret_env: str | None = "BATUTA_WEBHOOK_SECRET"


class ControlServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8765
    auth_token_env: str = "BATUTA_CONTROL_TOKEN"
    require_signed_reviewer_tokens: bool = False
    trust_proxy_headers: bool = False


class TelemetryExportConfig(BaseModel):
    jsonl_path: str | None = None
    otlp_endpoint: str | None = None
    otlp_headers_env: str | None = "OTEL_EXPORTER_OTLP_HEADERS"
    langfuse_host: str | None = None
    langfuse_public_key_env: str = "LANGFUSE_PUBLIC_KEY"
    langfuse_secret_key_env: str = "LANGFUSE_SECRET_KEY"
    batch_size: int = Field(default=32, ge=1)
    flush_interval_seconds: float = Field(default=2.0, gt=0.0)
    timeout_seconds: float = Field(default=3.0, gt=0.0)


class GovernanceConfig(BaseModel):
    circuit_breakers: CircuitBreakerConfig = Field(default_factory=CircuitBreakerConfig)
    hitl_policies: HitlPoliciesConfig = Field(default_factory=HitlPoliciesConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    control_server: ControlServerConfig = Field(default_factory=ControlServerConfig)
    telemetry: TelemetryExportConfig = Field(default_factory=TelemetryExportConfig)


def load_governance_config(config_path: str | Path = "config/governance.yaml") -> GovernanceConfig:
    path = resolve_config_path(config_path, "governance.yaml")
    if not path.exists():
        return GovernanceConfig()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return GovernanceConfig(**raw)
