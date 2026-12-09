import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any


def init_sqlite_wal(db_path: Path, *, timeout: float = 30.0) -> None:
    """Enables WAL journal mode once during database initialization."""
    with closing(sqlite3.connect(str(db_path), timeout=timeout)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.commit()


@contextmanager
def sqlite_connection(
    db_path: Path,
    *,
    row_factory: Any | None = sqlite3.Row,
    timeout: float = 30.0,
    immediate: bool = False,
) -> Iterator[sqlite3.Connection]:
    """Opens a SQLite connection, manages transaction commit/rollback, and always closes it."""
    conn = sqlite3.connect(
        str(db_path),
        timeout=timeout,
        isolation_level=None if immediate else "DEFERRED",
    )
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-16000")
    conn.execute(f"PRAGMA busy_timeout={int(max(1, timeout * 1000))}")
    if row_factory is not None:
        conn.row_factory = row_factory
    try:
        if immediate:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        if conn.in_transaction:
            conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()
