import asyncio
import builtins
import threading
from collections import OrderedDict, defaultdict
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
)
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.base import SerializerProtocol

from batuta.sqlite_utils import init_sqlite_wal, sqlite_connection


def _encode_version(version: str | float) -> tuple[str, str]:
    if isinstance(version, int) and not isinstance(version, bool):
        return ("int", str(version))
    if isinstance(version, float):
        return ("float", repr(version))
    return ("str", str(version))


def _decode_version(version_type: str, version_str: str) -> str | int | float:
    if version_type == "int":
        return int(version_str)
    if version_type == "float":
        return float(version_str)
    return version_str


class SqliteCheckpointSaver(InMemorySaver):
    """Zero-setup, WAL-mode, thread-safe SQLite-backed LangGraph checkpointer."""

    def __init__(
        self,
        db_path: str | Path = ".batuta/checkpoints.db",
        *,
        serde: SerializerProtocol | None = None,
        max_cached_threads: int = 64,
    ) -> None:
        super().__init__(serde=serde)
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.max_cached_threads = max(1, int(max_cached_threads))
        self._cached_thread_order: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self, *, immediate: bool = False) -> AbstractContextManager[Any]:
        return sqlite_connection(self.db_path, row_factory=None, immediate=immediate)

    def _init_db(self) -> None:
        init_sqlite_wal(self.db_path)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS lg_checkpoints (
                    thread_id TEXT NOT NULL,
                    checkpoint_ns TEXT NOT NULL,
                    checkpoint_id TEXT NOT NULL,
                    cp_type TEXT NOT NULL,
                    cp_bytes BLOB NOT NULL,
                    meta_type TEXT NOT NULL,
                    meta_bytes BLOB NOT NULL,
                    parent_checkpoint_id TEXT,
                    created_at TEXT,
                    created_seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    UNIQUE(thread_id, checkpoint_ns, checkpoint_id)
                )
                """
            )
            existing_cols = {
                str(r[1]) for r in conn.execute("PRAGMA table_info(lg_checkpoints)").fetchall()
            }
            if "created_at" not in existing_cols:
                conn.execute("ALTER TABLE lg_checkpoints ADD COLUMN created_at TEXT")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS lg_writes (
                    thread_id TEXT NOT NULL,
                    checkpoint_ns TEXT NOT NULL,
                    checkpoint_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    write_idx INTEGER NOT NULL,
                    channel TEXT NOT NULL,
                    val_type TEXT NOT NULL,
                    val_bytes BLOB NOT NULL,
                    task_path TEXT NOT NULL,
                    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, write_idx)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS lg_blobs (
                    thread_id TEXT NOT NULL,
                    checkpoint_ns TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    version_type TEXT NOT NULL,
                    version_str TEXT NOT NULL,
                    blob_type TEXT NOT NULL,
                    blob_bytes BLOB NOT NULL,
                    PRIMARY KEY (thread_id, checkpoint_ns, channel, version_type, version_str)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_lg_cp_thread_seq
                ON lg_checkpoints (thread_id, checkpoint_ns, created_seq DESC)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_lg_cp_created_at
                ON lg_checkpoints (created_at)
                """
            )

    def _evict_thread_from_memory(self, thread_id: str) -> None:
        self.storage.pop(thread_id, None)
        for wk in [wk for wk in self.writes if wk[0] == thread_id]:
            del self.writes[wk]
        for bk in [bk for bk in self.blobs if bk[0] == thread_id]:
            del self.blobs[bk]
        self._cached_thread_order.pop(thread_id, None)

    def _touch_cached_thread(self, thread_id: str) -> None:
        if thread_id in self._cached_thread_order:
            self._cached_thread_order.move_to_end(thread_id)
        else:
            self._cached_thread_order[thread_id] = None
        self._enforce_cache_bound(keep_thread_id=thread_id)

    def _enforce_cache_bound(self, *, keep_thread_id: str | None = None) -> None:
        while len(self._cached_thread_order) > self.max_cached_threads:
            oldest_tid, _ = self._cached_thread_order.popitem(last=False)
            if oldest_tid != keep_thread_id:
                self._evict_thread_from_memory(oldest_tid)

    def _reload_thread(self, thread_id: str | None = None) -> None:
        with self._lock:
            with self._connect() as conn:
                if thread_id is None:
                    self.storage.clear()
                    self.writes.clear()
                    self.blobs.clear()
                    self._cached_thread_order.clear()
                    cp_rows = conn.execute(
                        """
                        SELECT thread_id, checkpoint_ns, checkpoint_id,
                               cp_type, cp_bytes, meta_type, meta_bytes, parent_checkpoint_id
                        FROM lg_checkpoints
                        ORDER BY created_seq ASC
                        """
                    ).fetchall()
                    wr_rows = conn.execute(
                        """
                        SELECT thread_id, checkpoint_ns, checkpoint_id,
                               task_id, write_idx, channel, val_type, val_bytes, task_path
                        FROM lg_writes
                        """
                    ).fetchall()
                    bl_rows = conn.execute(
                        """
                        SELECT thread_id, checkpoint_ns, channel,
                               version_type, version_str, blob_type, blob_bytes
                        FROM lg_blobs
                        """
                    ).fetchall()
                else:
                    self.storage.pop(thread_id, None)
                    for wk in [wk for wk in self.writes if wk[0] == thread_id]:
                        del self.writes[wk]
                    for bk in [bk for bk in self.blobs if bk[0] == thread_id]:
                        del self.blobs[bk]

                    cp_rows = conn.execute(
                        """
                        SELECT thread_id, checkpoint_ns, checkpoint_id,
                               cp_type, cp_bytes, meta_type, meta_bytes, parent_checkpoint_id
                        FROM lg_checkpoints
                        WHERE thread_id = ?
                        ORDER BY created_seq ASC
                        """,
                        (thread_id,),
                    ).fetchall()
                    wr_rows = conn.execute(
                        """
                        SELECT thread_id, checkpoint_ns, checkpoint_id,
                               task_id, write_idx, channel, val_type, val_bytes, task_path
                        FROM lg_writes
                        WHERE thread_id = ?
                        """,
                        (thread_id,),
                    ).fetchall()
                    bl_rows = conn.execute(
                        """
                        SELECT thread_id, checkpoint_ns, channel,
                               version_type, version_str, blob_type, blob_bytes
                        FROM lg_blobs
                        WHERE thread_id = ?
                        """,
                        (thread_id,),
                    ).fetchall()

            for tid, ns, cid, cp_t, cp_b, meta_t, meta_b, parent_id in cp_rows:
                if tid not in self.storage:
                    self.storage[tid] = defaultdict(dict)
                self.storage[tid][ns][cid] = (
                    (cp_t, bytes(cp_b)),
                    (meta_t, bytes(meta_b)),
                    parent_id,
                )
                if thread_id is None:
                    self._cached_thread_order[tid] = None
                    self._cached_thread_order.move_to_end(tid)

            for tid, ns, cid, task_id, write_idx, channel, val_t, val_b, task_path in wr_rows:
                self.writes[(tid, ns, cid)][(task_id, int(write_idx))] = (
                    task_id,
                    channel,
                    (val_t, bytes(val_b)),
                    task_path,
                )

            for tid, ns, channel, ver_t, ver_s, blob_t, blob_b in bl_rows:
                ver = _decode_version(ver_t, ver_s)
                self.blobs[(tid, ns, channel, ver)] = (blob_t, bytes(blob_b))

            if thread_id is not None and thread_id in self.storage:
                self._touch_cached_thread(thread_id)

    def list_thread_ids(self) -> builtins.list[str]:
        """Returns all known thread IDs ordered by most recently checkpointed first."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT thread_id
                FROM lg_checkpoints
                GROUP BY thread_id
                ORDER BY MAX(created_seq) DESC
                """
            ).fetchall()
        return [str(r[0]) for r in rows]

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        thread_id = config["configurable"]["thread_id"]
        with self._lock:
            self._reload_thread(thread_id)
            return super().get_tuple(config)

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        return await asyncio.to_thread(self.get_tuple, config)

    def get_delta_channel_history(
        self, *, config: RunnableConfig, channels: Sequence[str]
    ) -> Mapping[str, Any]:
        thread_id = config["configurable"]["thread_id"]
        with self._lock:
            self._reload_thread(thread_id)
            return super().get_delta_channel_history(config=config, channels=channels)

    def list(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> Iterator[CheckpointTuple]:
        thread_id = config["configurable"].get("thread_id") if config else None
        with self._lock:
            self._reload_thread(thread_id)
            items = builtins.list(super().list(config, filter=filter, before=before, limit=limit))
            if thread_id is None:
                self._enforce_cache_bound()
        return iter(items)

    async def alist(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[CheckpointTuple]:
        items = await asyncio.to_thread(
            lambda: builtins.list(self.list(config, filter=filter, before=before, limit=limit))
        )
        for item in items:
            yield item

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        thread_id = config["configurable"]["thread_id"]
        checkpoint_ns = config["configurable"].get("checkpoint_ns", "")
        checkpoint_id = checkpoint["id"]

        with self._lock:
            out = super().put(config, checkpoint, metadata, new_versions)
            cp_entry = self.storage[thread_id][checkpoint_ns][checkpoint_id]
            (cp_t, cp_b), (meta_t, meta_b), parent_id = cp_entry

            blob_rows: list[tuple[str, str, str, str, str, str, bytes]] = []
            for channel, version in new_versions.items():
                key = (thread_id, checkpoint_ns, channel, version)
                if key in self.blobs:
                    blob_t, blob_b = self.blobs[key]
                    ver_t, ver_s = _encode_version(version)
                    blob_rows.append(
                        (thread_id, checkpoint_ns, channel, ver_t, ver_s, blob_t, bytes(blob_b))
                    )

            with self._connect(immediate=True) as conn:
                if blob_rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO lg_blobs
                        (thread_id, checkpoint_ns, channel, version_type, version_str, blob_type, blob_bytes)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        blob_rows,
                    )
                now_iso = datetime.now(UTC).isoformat()
                conn.execute(
                    """
                    INSERT INTO lg_checkpoints
                    (thread_id, checkpoint_ns, checkpoint_id, cp_type, cp_bytes,
                     meta_type, meta_bytes, parent_checkpoint_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(thread_id, checkpoint_ns, checkpoint_id) DO UPDATE SET
                        cp_type = excluded.cp_type,
                        cp_bytes = excluded.cp_bytes,
                        meta_type = excluded.meta_type,
                        meta_bytes = excluded.meta_bytes,
                        parent_checkpoint_id = excluded.parent_checkpoint_id,
                        created_at = excluded.created_at
                    """,
                    (
                        thread_id,
                        checkpoint_ns,
                        checkpoint_id,
                        cp_t,
                        bytes(cp_b),
                        meta_t,
                        bytes(meta_b),
                        parent_id,
                        now_iso,
                    ),
                )
            self._touch_cached_thread(thread_id)
            return out

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        return await asyncio.to_thread(self.put, config, checkpoint, metadata, new_versions)

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        thread_id = config["configurable"]["thread_id"]
        checkpoint_ns = config["configurable"].get("checkpoint_ns", "")
        checkpoint_id = config["configurable"]["checkpoint_id"]
        outer_key = (thread_id, checkpoint_ns, checkpoint_id)

        with self._lock:
            super().put_writes(config, writes, task_id, task_path=task_path)
            stored = self.writes.get(outer_key, {})

            ignore_rows: list[tuple[str, str, str, str, int, str, str, bytes, str]] = []
            replace_rows: list[tuple[str, str, str, str, int, str, str, bytes, str]] = []
            for idx, (channel, _) in enumerate(writes):
                w_idx = WRITES_IDX_MAP.get(channel, idx)
                entry = stored.get((task_id, w_idx))
                if entry is None:
                    continue
                _, ch_name, (val_t, val_b), t_path = entry
                row = (
                    thread_id,
                    checkpoint_ns,
                    checkpoint_id,
                    task_id,
                    int(w_idx),
                    ch_name,
                    val_t,
                    bytes(val_b),
                    t_path,
                )
                if w_idx >= 0:
                    ignore_rows.append(row)
                else:
                    replace_rows.append(row)

            if ignore_rows or replace_rows:
                with self._connect(immediate=True) as conn:
                    if ignore_rows:
                        conn.executemany(
                            """
                            INSERT OR IGNORE INTO lg_writes
                            (thread_id, checkpoint_ns, checkpoint_id, task_id, write_idx,
                             channel, val_type, val_bytes, task_path)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            ignore_rows,
                        )
                    if replace_rows:
                        conn.executemany(
                            """
                            INSERT OR REPLACE INTO lg_writes
                            (thread_id, checkpoint_ns, checkpoint_id, task_id, write_idx,
                             channel, val_type, val_bytes, task_path)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            replace_rows,
                        )
            self._touch_cached_thread(thread_id)

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        await asyncio.to_thread(self.put_writes, config, writes, task_id, task_path)

    def delete_thread(self, thread_id: str) -> None:
        with self._lock:
            super().delete_thread(thread_id)
            self._cached_thread_order.pop(thread_id, None)
            with self._connect(immediate=True) as conn:
                conn.execute("DELETE FROM lg_checkpoints WHERE thread_id = ?", (thread_id,))
                conn.execute("DELETE FROM lg_writes WHERE thread_id = ?", (thread_id,))
                conn.execute("DELETE FROM lg_blobs WHERE thread_id = ?", (thread_id,))

    async def adelete_thread(self, thread_id: str) -> None:
        await asyncio.to_thread(self.delete_thread, thread_id)

    def _has_pending_interrupt(self, thread_id: str) -> bool:
        """Checks SQL lg_writes across all namespaces for an active __interrupt__ on latest checkpoints."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1
                FROM lg_writes w
                JOIN (
                    SELECT checkpoint_ns, checkpoint_id
                    FROM lg_checkpoints c1
                    WHERE c1.thread_id = ?
                      AND c1.created_seq = (
                          SELECT MAX(c2.created_seq)
                          FROM lg_checkpoints c2
                          WHERE c2.thread_id = c1.thread_id
                            AND c2.checkpoint_ns = c1.checkpoint_ns
                      )
                ) latest
                  ON w.checkpoint_ns = latest.checkpoint_ns
                 AND w.checkpoint_id = latest.checkpoint_id
                WHERE w.thread_id = ?
                  AND w.channel = '__interrupt__'
                LIMIT 1
                """,
                (thread_id, thread_id),
            ).fetchone()
            return row is not None

    def prune_older_than(
        self,
        days: int,
        *,
        active_thread_ids: set[str] | None = None,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> builtins.list[str]:
        """Prunes completed checkpoint threads older than `days`, preserving active/interrupted ones."""
        ref_time = (now or datetime.now(UTC)).astimezone(UTC)
        cutoff = (ref_time - timedelta(days=max(0, int(days)))).isoformat()
        protected = set(active_thread_ids or ())

        # Perform eligibility selection + interrupt exclusion + deletion atomically under _lock
        with self._lock:
            with self._connect(immediate=not dry_run) as conn:
                rows = conn.execute(
                    """
                    SELECT c.thread_id
                    FROM lg_checkpoints c
                    GROUP BY c.thread_id
                    HAVING MAX(c.created_at) < ?
                       AND NOT EXISTS (
                           SELECT 1
                           FROM lg_writes w
                           JOIN (
                               SELECT c1.checkpoint_ns, c1.checkpoint_id
                               FROM lg_checkpoints c1
                               WHERE c1.thread_id = c.thread_id
                                 AND c1.created_seq = (
                                     SELECT MAX(c2.created_seq)
                                     FROM lg_checkpoints c2
                                     WHERE c2.thread_id = c1.thread_id
                                       AND c2.checkpoint_ns = c1.checkpoint_ns
                                 )
                           ) latest
                             ON w.checkpoint_ns = latest.checkpoint_ns
                            AND w.checkpoint_id = latest.checkpoint_id
                           WHERE w.thread_id = c.thread_id
                             AND w.channel = '__interrupt__'
                       )
                    ORDER BY c.thread_id ASC
                    """,
                    (cutoff,),
                ).fetchall()
                eligible = [str(r[0]) for r in rows if str(r[0]) not in protected]

                if not dry_run and eligible:
                    chunk_size = 500
                    for idx in range(0, len(eligible), chunk_size):
                        chunk = eligible[idx : idx + chunk_size]
                        placeholders = ",".join("?" for _ in chunk)
                        conn.execute(
                            f"DELETE FROM lg_checkpoints WHERE thread_id IN ({placeholders})",
                            chunk,
                        )
                        conn.execute(
                            f"DELETE FROM lg_writes WHERE thread_id IN ({placeholders})",
                            chunk,
                        )
                        conn.execute(
                            f"DELETE FROM lg_blobs WHERE thread_id IN ({placeholders})",
                            chunk,
                        )
            if not dry_run and eligible:
                for tid in eligible:
                    self._evict_thread_from_memory(tid)
                with self._connect() as conn:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return eligible
