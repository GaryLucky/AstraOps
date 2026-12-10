"""Durable SQLite-backed LangGraph Checkpointer with zero extra dependencies."""
from __future__ import annotations

from collections.abc import Generator, Sequence
from contextlib import closing
from pathlib import Path
import sqlite3
import threading
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
)
from langgraph.checkpoint.memory import InMemorySaver

from backend.app.infra.checkpoint_serde import checkpoint_serializer


class DurableSqliteSaver(InMemorySaver):
    """Persists LangGraph checkpoints, pending writes, and channel blobs in SQLite.

    Inherits all LangGraph 1.x sync/async query & interrupt semantics from InMemorySaver
    while atomically flushing mutations to a WAL-mode SQLite database so sessions,
    active interrupts, and workflow subgraph runs survive process restarts.
    """

    def __init__(self, db_path: str | Path, *, read_only: bool = False) -> None:
        super().__init__(serde=checkpoint_serializer())
        self.db_path = Path(db_path).resolve()
        self._db_lock = threading.RLock()
        if read_only:
            self._conn = sqlite3.connect(f"{self.db_path.as_uri()}?mode=ro", uri=True, check_same_thread=False)
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        try:
            if read_only:
                # Keep the IDs, checkpoints and pending writes on the same SQLite snapshot.
                self._conn.execute("BEGIN")
            else:
                self._conn.execute("PRAGMA journal_mode=WAL;")
                self._conn.execute("PRAGMA synchronous=NORMAL;")
                self._init_schema()
            self._load_from_disk()
        except Exception:
            self.close()
            raise

    def _init_schema(self) -> None:
        with self._db_lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS lg_checkpoints (
                    thread_id TEXT NOT NULL,
                    checkpoint_ns TEXT NOT NULL,
                    checkpoint_id TEXT NOT NULL,
                    cp_type TEXT NOT NULL,
                    cp_bytes BLOB NOT NULL,
                    meta_type TEXT NOT NULL,
                    meta_bytes BLOB NOT NULL,
                    parent_id TEXT,
                    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
                );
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
                );
                CREATE TABLE IF NOT EXISTS lg_blobs (
                    thread_id TEXT NOT NULL,
                    checkpoint_ns TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    version_type TEXT NOT NULL,
                    version_str TEXT NOT NULL,
                    blob_type TEXT NOT NULL,
                    blob_bytes BLOB NOT NULL,
                    PRIMARY KEY (thread_id, checkpoint_ns, channel, version_type, version_str)
                );
                """
            )

    @staticmethod
    def _encode_version(v: str | int | float) -> tuple[str, str]:
        if isinstance(v, int):
            return ("int", str(v))
        if isinstance(v, float):
            return ("float", repr(v))
        return ("str", str(v))

    @staticmethod
    def _decode_version(v_type: str, v_str: str) -> str | int | float:
        if v_type == "int":
            return int(v_str)
        if v_type == "float":
            return float(v_str)
        return v_str

    def _load_from_disk(self) -> None:
        with self._db_lock:
            for row in self._conn.execute(
                "SELECT thread_id, checkpoint_ns, checkpoint_id, cp_type, cp_bytes, meta_type, meta_bytes, parent_id FROM lg_checkpoints"
            ):
                tid, ns, cid, cp_t, cp_b, m_t, m_b, pid = row
                self.storage[tid][ns][cid] = ((cp_t, bytes(cp_b)), (m_t, bytes(m_b)), pid)

            for row in self._conn.execute(
                "SELECT thread_id, checkpoint_ns, checkpoint_id, task_id, write_idx, channel, val_type, val_bytes, task_path FROM lg_writes"
            ):
                tid, ns, cid, task_id, w_idx, channel, v_t, v_b, task_path = row
                self.writes[(tid, ns, cid)][(task_id, int(w_idx))] = (
                    task_id,
                    channel,
                    (v_t, bytes(v_b)),
                    task_path,
                )

            for row in self._conn.execute(
                "SELECT thread_id, checkpoint_ns, channel, version_type, version_str, blob_type, blob_bytes FROM lg_blobs"
            ):
                tid, ns, channel, vt, vs, bt, bb = row
                ver = self._decode_version(vt, vs)
                self.blobs[(tid, ns, channel, ver)] = (bt, bytes(bb))

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        with self._db_lock:
            next_cfg = super().put(config, checkpoint, metadata, new_versions)
            tid = str(config["configurable"]["thread_id"])
            ns = str(config["configurable"].get("checkpoint_ns", ""))
            cid = checkpoint["id"]
            cp_tuple, meta_tuple, parent_id = self.storage[tid][ns][cid]
            with self._conn:
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO lg_checkpoints
                    (thread_id, checkpoint_ns, checkpoint_id, cp_type, cp_bytes, meta_type, meta_bytes, parent_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (tid, ns, cid, cp_tuple[0], cp_tuple[1], meta_tuple[0], meta_tuple[1], parent_id),
                )
                for channel, ver in new_versions.items():
                    key = (tid, ns, channel, ver)
                    if key in self.blobs:
                        bt, bb = self.blobs[key]
                        vt, vs = self._encode_version(ver)
                        self._conn.execute(
                            """
                            INSERT OR REPLACE INTO lg_blobs
                            (thread_id, checkpoint_ns, channel, version_type, version_str, blob_type, blob_bytes)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (tid, ns, channel, vt, vs, bt, bb),
                        )
            return next_cfg

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        with self._db_lock:
            super().put_writes(config, writes, task_id, task_path)
            tid = str(config["configurable"]["thread_id"])
            ns = str(config["configurable"].get("checkpoint_ns", ""))
            cid = str(config["configurable"]["checkpoint_id"])
            bucket = self.writes.get((tid, ns, cid), {})
            with self._conn:
                for (t_id, w_idx), (_, channel, val_tuple, t_path) in bucket.items():
                    if t_id == task_id:
                        self._conn.execute(
                            """
                            INSERT OR REPLACE INTO lg_writes
                            (thread_id, checkpoint_ns, checkpoint_id, task_id, write_idx, channel, val_type, val_bytes, task_path)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (tid, ns, cid, t_id, int(w_idx), channel, val_tuple[0], val_tuple[1], t_path),
                        )

    def delete_thread(self, thread_id: str) -> None:
        with self._db_lock:
            super().delete_thread(thread_id)
            with self._conn:
                self._conn.execute("DELETE FROM lg_checkpoints WHERE thread_id = ?", (thread_id,))
                self._conn.execute("DELETE FROM lg_writes WHERE thread_id = ?", (thread_id,))
                self._conn.execute("DELETE FROM lg_blobs WHERE thread_id = ?", (thread_id,))

    def list_thread_ids(self) -> list[str]:
        """Return all persisted thread IDs stored in SQLite."""
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT thread_id FROM lg_checkpoints WHERE checkpoint_ns = '' "
                "GROUP BY thread_id ORDER BY MAX(rowid) DESC"
            ).fetchall()
        return [str(r[0]) for r in rows]

    @classmethod
    def iter_latest_session_states(
        cls, db_path: Path, *, channels: Sequence[str]
    ) -> Generator[tuple[str, dict[str, Any], bool], None, None]:
        """Read just the requested fields of each latest root checkpoint."""
        codec = checkpoint_serializer()
        with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            conn.execute("BEGIN")
            checkpoints = conn.execute(
                """
                WITH latest AS (
                    SELECT thread_id, MAX(checkpoint_id) AS checkpoint_id, MAX(rowid) AS recency
                    FROM lg_checkpoints WHERE checkpoint_ns = '' GROUP BY thread_id
                )
                SELECT c.thread_id, c.cp_type, c.cp_bytes, EXISTS (
                    SELECT 1 FROM lg_writes w
                    WHERE w.thread_id = c.thread_id AND w.checkpoint_ns = ''
                      AND w.checkpoint_id = c.checkpoint_id AND w.channel = '__interrupt__'
                )
                FROM latest JOIN lg_checkpoints c USING (thread_id, checkpoint_id)
                WHERE c.checkpoint_ns = '' ORDER BY latest.recency DESC
                """
            )
            for thread_id, cp_type, cp_bytes, interrupted in checkpoints:
                checkpoint = codec.loads_typed((cp_type, cp_bytes))
                versions = checkpoint["channel_versions"]
                values = {}
                for channel in channels:
                    if channel not in versions:
                        continue
                    version_type, version = cls._encode_version(versions[channel])
                    blob = conn.execute(
                        """
                        SELECT blob_type, blob_bytes FROM lg_blobs
                        WHERE thread_id = ? AND checkpoint_ns = '' AND channel = ?
                          AND version_type = ? AND version_str = ?
                        """,
                        (thread_id, channel, version_type, version),
                    ).fetchone()
                    if blob is not None and blob[0] != "empty":
                        values[channel] = codec.loads_typed(blob)
                yield thread_id, values, bool(interrupted)

    def close(self) -> None:
        with self._db_lock:
            self._conn.close()
