from __future__ import annotations

import importlib
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from batuta.backlog.store import BacklogStore
    from batuta.governance.audit_log import GovernanceAuditLog
    from batuta.knowledge.store import KnowledgeStore
    from batuta.telemetry.exporters import SpanExporter
    from batuta.telemetry.store import TelemetryStore

_POSTGRES_EXTRA_HINT = (
    'PostgreSQL backend requires the optional extra: pip install "batuta[postgres]"'
)

_PG_EXPORTS = frozenset(
    {
        "PostgresBacklogStore",
        "PostgresGovernanceAuditLog",
        "PostgresKnowledgeStore",
        "PostgresTelemetryStore",
        "close_all_pg_pools",
        "get_pg_pool",
    }
)


def _import_pg_attr(name: str) -> Any:
    try:
        mod = importlib.import_module("batuta.storage.postgres_backends")
    except ModuleNotFoundError as exc:
        missing = (exc.name or "").split(".")[0]
        msg = str(exc)
        if missing in {"psycopg", "psycopg_pool", "langgraph"} or any(
            pkg in msg for pkg in ("psycopg", "langgraph")
        ):
            raise RuntimeError(_POSTGRES_EXTRA_HINT) from exc
        raise
    return getattr(mod, name)


def __getattr__(name: str) -> Any:
    if name in _PG_EXPORTS:
        return _import_pg_attr(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def create_backlog_store(
    db_path: str | Path = ".batuta/backlog.db",
    postgres_dsn: str | None = None,
) -> BacklogStore:
    dsn = postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
    if dsn:
        cls = _import_pg_attr("PostgresBacklogStore")
        return cls(dsn)
    from batuta.backlog.store import BacklogStore

    return BacklogStore(db_path)


def create_telemetry_store(
    db_path: str | Path = ".batuta/telemetry.db",
    postgres_dsn: str | None = None,
    exporters: list[SpanExporter] | None = None,
) -> TelemetryStore:
    dsn = postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
    if dsn:
        cls = _import_pg_attr("PostgresTelemetryStore")
        return cls(dsn, exporters=exporters)
    from batuta.telemetry.store import TelemetryStore

    return TelemetryStore(db_path, exporters=exporters)


def create_audit_log(
    db_path: str | Path = ".batuta/governance_audit.db",
    postgres_dsn: str | None = None,
) -> GovernanceAuditLog:
    dsn = postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
    if dsn:
        cls = _import_pg_attr("PostgresGovernanceAuditLog")
        return cls(dsn)
    from batuta.governance.audit_log import GovernanceAuditLog

    return GovernanceAuditLog(db_path)


def create_knowledge_store(
    knowledge_dir: str | Path = ".batuta/knowledge",
    postgres_dsn: str | None = None,
) -> KnowledgeStore:
    dsn = postgres_dsn or os.environ.get("BATUTA_POSTGRES_DSN")
    if dsn:
        cls = _import_pg_attr("PostgresKnowledgeStore")
        return cls(dsn, knowledge_dir=knowledge_dir)
    from batuta.knowledge.store import KnowledgeStore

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
