"""Verify both historical Agent package paths through the SQLite saver."""
from contextlib import closing
import sqlite3

from langchain_core.messages import HumanMessage
from langgraph.checkpoint.base import empty_checkpoint
import ormsgpack
import pytest

from backend.app.agent.graphs.state import ReplaceMessages, messages_reducer
from backend.app.infra.checkpoint_serde import checkpoint_serializer
from backend.app.infra.checkpointer import DurableSqliteSaver


@pytest.mark.parametrize("legacy_module", ["astraops.graphs.state", "backend.app.astraops.src.graphs.state"])
def test_legacy_replace_messages_can_resume_and_be_listed(tmp_path, legacy_module):
    database = tmp_path / "checkpoint.sqlite"
    message = HumanMessage(content="Restored message")
    replacement = ReplaceMessages([message])
    checkpoint = empty_checkpoint()
    checkpoint["channel_values"]["messages"] = [message]
    checkpoint["channel_versions"]["messages"] = 1
    config = {"configurable": {"thread_id": "legacy", "checkpoint_ns": ""}}
    with closing(DurableSqliteSaver(database)) as saver:
        saved_config = saver.put(
            config, checkpoint, {"source": "input", "step": 0, "parents": {}}, {"messages": 1},
        )
        saver.put_writes(saved_config, [("messages", replacement)], "legacy-task")

    _, raw_message = checkpoint_serializer().dumps_typed(message)
    message_ext = ormsgpack.unpackb(raw_message, ext_hook=ormsgpack.Ext)
    legacy_value = ormsgpack.Ext(2, ormsgpack.packb((
        legacy_module, "ReplaceMessages", {"messages": [message_ext]},
    )))
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("UPDATE lg_writes SET val_bytes = ?", (ormsgpack.packb(legacy_value),))
        conn.execute("UPDATE lg_blobs SET blob_bytes = ?", (ormsgpack.packb([legacy_value]),))

    with closing(DurableSqliteSaver(database, read_only=True)) as saver:
        saved = saver.get_tuple(config)
        assert saved is not None
        assert saved.pending_writes == [("legacy-task", "messages", replacement)]
        assert messages_reducer([HumanMessage(content="Old")], saved.pending_writes[0][2]) == [message]
    with closing(DurableSqliteSaver.iter_latest_session_states(database, channels=("messages",))) as states:
        assert list(states) == [("legacy", {"messages": [replacement]}, False)]
