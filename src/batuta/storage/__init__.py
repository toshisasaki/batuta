import os
from pathlib import Path

from batuta.backlog.store import BacklogStore
from batuta.governance.audit_log import GovernanceAuditLog
from batuta.knowledge.store import KnowledgeStore
from batuta.storage.postgres_backends import (
    PostgresBacklogStore,
    PostgresGovernanceAuditLog,
    PostgresKnowledgeStore,
    PostgresTelemetryStore,
    close_all_pg_pools,
    get_pg_pool,
)
from batuta.telemetry.exporters import SpanExporter
from batuta.telemetry.store import TelemetryStore


def create_backlog_store(
    db_path: str | Path = ".batuta/backlog.db",
    postgres_dsn: str | None = None,
) -> BacklogStore:
    dsn = postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
    if dsn:
        return PostgresBacklogStore(dsn)
    return BacklogStore(db_path)


def create_telemetry_store(
    db_path: str | Path = ".batuta/telemetry.db",
    postgres_dsn: str | None = None,
    exporters: list[SpanExporter] | None = None,
) -> TelemetryStore:
    dsn = postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
    if dsn:
        return PostgresTelemetryStore(dsn, exporters=exporters)
    return TelemetryStore(db_path, exporters=exporters)


def create_audit_log(
    db_path: str | Path = ".batuta/governance_audit.db",
    postgres_dsn: str | None = None,
) -> GovernanceAuditLog:
    dsn = postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
    if dsn:
        return PostgresGovernanceAuditLog(dsn)
    return GovernanceAuditLog(db_path)


def create_knowledge_store(
    knowledge_dir: str | Path = ".batuta/knowledge",
    postgres_dsn: str | None = None,
) -> KnowledgeStore:
    dsn = postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
    if dsn:
        return PostgresKnowledgeStore(dsn, knowledge_dir=knowledge_dir)
    return KnowledgeStore(knowledge_dir)


__all__ = [
    "PostgresBacklogStore",
    "PostgresGovernanceAuditLog",
    "PostgresKnowledgeStore",
    "PostgresTelemetryStore",
    "close_all_pg_pools",
    "create_audit_log",
    "create_backlog_store",
    "create_knowledge_store",
    "create_telemetry_store",
    "get_pg_pool",
]
