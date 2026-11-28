import builtins
import sqlite3
from collections import OrderedDict, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
)
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.base import SerializerProtocol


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
    """Zero-setup, WAL-mode SQLite-backed LangGraph checkpointer for cross-process durability."""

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
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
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
            conn.commit()

    def _evict_thread_from_memory(self, thread_id: str) -> None:
        self.storage.pop(thread_id, None)
        for k in [k for k in self.writes if k[0] == thread_id]:
            del self.writes[k]
        for k in [k for k in self.blobs if k[0] == thread_id]:
            del self.blobs[k]
        self._cached_thread_order.pop(thread_id, None)

    def _touch_cached_thread(self, thread_id: str) -> None:
        if thread_id in self._cached_thread_order:
            self._cached_thread_order.move_to_end(thread_id)
        else:
            self._cached_thread_order[thread_id] = None
        while len(self._cached_thread_order) > self.max_cached_threads:
            oldest_tid, _ = self._cached_thread_order.popitem(last=False)
            if oldest_tid != thread_id:
                self._evict_thread_from_memory(oldest_tid)

    def _reload_thread(self, thread_id: str | None = None) -> None:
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
                for k in [k for k in self.writes if k[0] == thread_id]:
                    del self.writes[k]
                for k in [k for k in self.blobs if k[0] == thread_id]:
                    del self.blobs[k]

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
            self.storage[tid][ns][cid] = ((cp_t, bytes(cp_b)), (meta_t, bytes(meta_b)), parent_id)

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

    def list_thread_ids(self) -> list[str]:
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
        self._reload_thread(thread_id)
        return super().get_tuple(config)

    def get_delta_channel_history(
        self, *, config: RunnableConfig, channels: Sequence[str]
    ) -> Mapping[str, Any]:
        thread_id = config["configurable"]["thread_id"]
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
        self._reload_thread(thread_id)
        yield from super().list(config, filter=filter, before=before, limit=limit)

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

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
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
                INSERT OR REPLACE INTO lg_checkpoints
                (thread_id, checkpoint_ns, checkpoint_id, cp_type, cp_bytes,
                 meta_type, meta_bytes, parent_checkpoint_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        self._touch_cached_thread(thread_id)
        return out

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        super().put_writes(config, writes, task_id, task_path=task_path)

        thread_id = config["configurable"]["thread_id"]
        checkpoint_ns = config["configurable"].get("checkpoint_ns", "")
        checkpoint_id = config["configurable"]["checkpoint_id"]
        outer_key = (thread_id, checkpoint_ns, checkpoint_id)
        stored = self.writes.get(outer_key, {})

        rows = [
            (
                thread_id,
                checkpoint_ns,
                checkpoint_id,
                t_id,
                int(w_idx),
                channel,
                val_t,
                bytes(val_b),
                t_path,
            )
            for (t_id, w_idx), (_, channel, (val_t, val_b), t_path) in stored.items()
        ]
        if not rows:
            return

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(
                """
                INSERT OR REPLACE INTO lg_writes
                (thread_id, checkpoint_ns, checkpoint_id, task_id, write_idx,
                 channel, val_type, val_bytes, task_path)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        self._touch_cached_thread(thread_id)

    def delete_thread(self, thread_id: str) -> None:
        super().delete_thread(thread_id)
        self._cached_thread_order.pop(thread_id, None)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM lg_checkpoints WHERE thread_id = ?", (thread_id,))
            conn.execute("DELETE FROM lg_writes WHERE thread_id = ?", (thread_id,))
            conn.execute("DELETE FROM lg_blobs WHERE thread_id = ?", (thread_id,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _has_pending_interrupt(self, thread_id: str) -> bool:
        tup = self.get_tuple({"configurable": {"thread_id": thread_id}})
        if tup is None:
            return False
        writes = getattr(tup, "pending_writes", None) or []
        return any(channel == "__interrupt__" and val for _, channel, val in writes)

    def prune_older_than(
        self,
        days: int,
        *,
        active_thread_ids: set[str] | None = None,
        dry_run: bool = False,
        now: datetime | None = None,
    ) -> builtins.list[str]:
        """Prunes completed checkpoint threads older than `days`, preserving active/interrupted ones."""
        ref_time = now or datetime.now(UTC)
        cutoff = (ref_time - timedelta(days=max(0, int(days)))).isoformat()
        protected = set(active_thread_ids or ())

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT thread_id, MAX(created_at) AS latest_at
                FROM lg_checkpoints
                GROUP BY thread_id
                """
            ).fetchall()

        eligible: list[str] = []
        for tid_raw, latest_at in rows:
            tid = str(tid_raw)
            if tid in protected or not latest_at or str(latest_at) >= cutoff:
                continue
            if self._has_pending_interrupt(tid):
                continue
            eligible.append(tid)

        eligible.sort()
        if not dry_run and eligible:
            for tid in eligible:
                self.delete_thread(tid)
            with self._connect() as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return eligible
