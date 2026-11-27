from pathlib import Path
from typing import Any, Self

import psycopg

from batuta.backlog.store import BacklogStore
from batuta.governance.audit_log import GovernanceAuditLog
from batuta.storage import (
    PostgresBacklogStore,
    PostgresGovernanceAuditLog,
    PostgresTelemetryStore,
    create_audit_log,
    create_backlog_store,
    create_telemetry_store,
)
from batuta.telemetry.store import TelemetryStore


def test_storage_factories_select_sqlite_by_default_and_postgres_when_dsn_set(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("BATUTA_POSTGRES_DSN", raising=False)
    b_local = create_backlog_store(tmp_path / "b.db")
    t_local = create_telemetry_store(tmp_path / "t.db")
    a_local = create_audit_log(tmp_path / "a.db")
    assert type(b_local) is BacklogStore
    assert type(t_local) is TelemetryStore
    assert type(a_local) is GovernanceAuditLog

    class _DummyConn:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def execute(self, sql: str, params: Any = None) -> Self:
            return self

        def commit(self) -> None:
            return None

    monkeypatch.setattr(psycopg, "connect", lambda dsn, **kw: _DummyConn())

    dsn = "postgresql://batuta:pass@db.internal:5432/batuta"
    assert isinstance(
        create_backlog_store(tmp_path / "b.db", postgres_dsn=dsn), PostgresBacklogStore
    )
    assert isinstance(
        create_telemetry_store(tmp_path / "t.db", postgres_dsn=dsn), PostgresTelemetryStore
    )
    assert isinstance(
        create_audit_log(tmp_path / "a.db", postgres_dsn=dsn), PostgresGovernanceAuditLog
    )


def test_postgres_backlog_claim_uses_for_update_skip_locked_and_maps_ticket(monkeypatch) -> None:
    executed_sql: list[str] = []

    fake_row: dict[str, Any] = {
        "ticket_id": "PG-1",
        "track": "TRACK_A_FEATURE",
        "priority_score": 95,
        "status": "IN_PROGRESS",
        "prior_status": "QUEUED",
        "title": "Cluster feature",
        "description": "Claimed safely across workers",
        "repo_url": ".",
        "base_branch": "main",
        "target_files_json": ["src/app.py"],
        "assigned_rank": 2,
        "requires_hitl_gate": False,
        "duplicate_of_id": None,
        "github_issue_number": None,
        "thread_id": "batuta-PG-1",
        "pr_url": None,
        "preempted_count": 0,
        "embedding_json": [0.1, 0.2],
        "created_at": "2026-11-22T00:00:00+00:00",
        "updated_at": "2026-11-22T00:00:01+00:00",
    }

    class _FakeCursor:
        def fetchone(self) -> dict[str, Any]:
            return fake_row

    class _FakeConn:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def execute(self, sql: str, params: Any = None) -> _FakeCursor:
            executed_sql.append(sql)
            return _FakeCursor()

        def commit(self) -> None:
            return None

    monkeypatch.setattr(psycopg, "connect", lambda dsn, **kw: _FakeConn())
    store = PostgresBacklogStore("postgresql://batuta:pass@localhost:5432/batuta", auto_init=False)
    claimed = store.claim_next_runnable()
    assert claimed is not None
    ticket, prior_status = claimed
    assert ticket.ticket_id == "PG-1"
    assert ticket.track == "TRACK_A_FEATURE"
    assert ticket.priority_score == 95
    assert prior_status == "QUEUED"
    assert any("FOR UPDATE SKIP LOCKED" in sql for sql in executed_sql)


def test_postgres_stores_share_connection_pool_and_close_cleanly(monkeypatch) -> None:
    from batuta.storage import postgres_backends as pg_mod

    created_pools: list[Any] = []
    conn_acquisitions = 0

    class _FakePooledConn:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def execute(self, sql: str, params: Any = None) -> Self:
            return self

        def fetchone(self) -> dict[str, Any] | None:
            return None

        def fetchall(self) -> list[dict[str, Any]]:
            return []

        def commit(self) -> None:
            return None

    class _FakePool:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.closed = False
            created_pools.append(self)

        def connection(self) -> _FakePooledConn:
            nonlocal conn_acquisitions
            conn_acquisitions += 1
            return _FakePooledConn()

        def close(self) -> None:
            self.closed = True

    pg_mod.close_all_pg_pools()
    monkeypatch.setattr(pg_mod, "ConnectionPool", _FakePool)

    dsn = "postgresql://batuta:pass@pooled-host:5432/batuta"
    b = PostgresBacklogStore(dsn, auto_init=False)
    t = PostgresTelemetryStore(dsn, auto_init=False)
    a = PostgresGovernanceAuditLog(dsn, auto_init=False)

    b.get_ticket("X-1")
    t.get_daily_cost_usd()
    a.list_events()

    # All 3 stores share exactly 1 ConnectionPool per DSN
    assert len(created_pools) == 1
    assert conn_acquisitions == 3
    assert created_pools[0].kwargs["min_size"] == 1
    assert created_pools[0].kwargs["max_size"] == 10

    pg_mod.close_all_pg_pools()
    assert created_pools[0].closed is True
