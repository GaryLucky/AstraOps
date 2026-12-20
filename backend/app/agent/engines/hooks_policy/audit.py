"""Permission journal. Never persist arguments, output, file content or model intent here."""
import sqlite3
from pathlib import Path
from time import time

from .models import Call


class PermissionJournal:
    """All operations are serialized by the broker's reentrant lock."""

    def __init__(self, workspace: Path):
        path = workspace / ".agent" / "permissions.sqlite"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS calls (
              id TEXT PRIMARY KEY, thread_id TEXT, actor TEXT, role TEXT, tool TEXT,
              fingerprint TEXT, action TEXT, status TEXT, created REAL, task_id TEXT, version INTEGER);
            CREATE TABLE IF NOT EXISTS audit (
              seq INTEGER PRIMARY KEY, at REAL, thread_id TEXT, actor TEXT, tool TEXT,
              request_id TEXT, event TEXT, task_id TEXT, version INTEGER);
            CREATE INDEX IF NOT EXISTS by_thread ON audit(thread_id,seq);
            CREATE TABLE IF NOT EXISTS capabilities (
              id TEXT PRIMARY KEY, thread_id TEXT, actor TEXT, task_id TEXT, version INTEGER);
            CREATE TABLE IF NOT EXISTS session_modes (
              thread_id TEXT PRIMARY KEY, mode TEXT NOT NULL, updated REAL);
            CREATE TABLE IF NOT EXISTS reviews (
              id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, verdict TEXT NOT NULL,
              reason TEXT NOT NULL, alternative TEXT NOT NULL DEFAULT '');
        """)
        review_cols = {row["name"] for row in self.db.execute("PRAGMA table_info(reviews)")}
        if "alternative" not in review_cols:
            with self.db:
                self.db.execute("ALTER TABLE reviews ADD COLUMN alternative TEXT NOT NULL DEFAULT ''")
        with self.db:
            self.db.execute("""INSERT INTO audit(at,thread_id,actor,tool,request_id,event,task_id,version)
                SELECT ?,thread_id,actor,tool,id,'expired',task_id,version FROM calls
                WHERE status='pending' AND role='teammate'""", (time(),))
            self.db.execute("UPDATE calls SET status='expired' WHERE status='pending' AND role='teammate'")
            self.db.execute("""INSERT INTO audit(at,thread_id,actor,tool,request_id,event,task_id,version)
                SELECT ?,thread_id,actor,tool,id,'unknown',task_id,version FROM calls
                WHERE status='executing'""", (time(),))
            self.db.execute("UPDATE calls SET status='unknown' WHERE status='executing'")
            self.db.execute("""INSERT INTO audit(at,thread_id,actor,tool,request_id,event,task_id,version)
                SELECT ?,thread_id,actor,'files',id,'expired',task_id,version FROM capabilities""", (time(),))
            self.db.execute("DELETE FROM capabilities")

    def record(self, ctx, tool: str, key: str, event: str) -> None:
        with self.db:
            if event == "granted":
                self.db.execute("INSERT INTO capabilities VALUES (?,?,?,?,?)",
                                (key, ctx.thread_id, ctx.actor, ctx.task_id, ctx.version))
            elif event in {"expired", "revoked"}:
                self.db.execute("DELETE FROM capabilities WHERE id=?", (key,))
            self.db.execute("""INSERT INTO audit(at,thread_id,actor,tool,request_id,event,task_id,version)
                VALUES (?,?,?,?,?,?,?,?)""", (time(), ctx.thread_id, ctx.actor, tool, key,
                                               event, ctx.task_id, ctx.version))

    def prepare(self, call: Call) -> tuple[sqlite3.Row, bool]:
        ctx = call.context
        with self.db:
            cursor = self.db.execute("INSERT OR IGNORE INTO calls VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (call.id, ctx.thread_id, ctx.actor, ctx.role, call.tool, call.fingerprint, call.action,
                 "pending", time(), ctx.task_id, ctx.version))
            row = self.db.execute("SELECT * FROM calls WHERE id=?", (call.id,)).fetchone()
        if cursor.rowcount:
            if call.action == "review":
                event_name = "review_requested"
            elif call.action in {"confirm", "escalate"}:
                event_name = "requested"
            else:
                event_name = call.action
            self.record(ctx, call.tool, call.id, event_name)
        return row, bool(cursor.rowcount)

    def transition(self, call: Call, status: str, expected: str = "pending") -> bool:
        with self.db:
            changed = self.db.execute("UPDATE calls SET status=? WHERE id=? AND status=? AND fingerprint=?",
                                      (status, call.id, expected, call.fingerprint)).rowcount
        if changed:
            self.record(call.context, call.tool, call.id, status)
        return bool(changed)

    def get_mode(self, thread: str, default: str = "auto") -> str:
        row = self.db.execute("SELECT mode FROM session_modes WHERE thread_id=?", (thread,)).fetchone()
        return str(row["mode"]) if row else default

    def set_mode(self, thread: str, mode: str, *, record_audit: bool = True) -> None:
        now = time()
        with self.db:
            self.db.execute(
                "INSERT INTO session_modes(thread_id, mode, updated) VALUES (?,?,?) "
                "ON CONFLICT(thread_id) DO UPDATE SET mode=excluded.mode, updated=excluded.updated",
                (thread, mode, now),
            )
            if record_audit:
                self.db.execute(
                    "INSERT INTO audit(at,thread_id,actor,tool,request_id,event,task_id,version) VALUES (?,?,?,?,?,?,?,?)",
                    (now, thread, "user", "mode", mode, f"mode_{mode}", None, 0),
                )

    def get_review(self, call: Call) -> tuple[str, str, str] | None:
        row = self.db.execute(
            "SELECT verdict, reason, alternative FROM reviews WHERE id=? AND fingerprint=?",
            (call.id, call.fingerprint),
        ).fetchone()
        return (str(row["verdict"]), str(row["reason"]), str(row["alternative"] or "")) if row else None

    def save_review(self, call: Call, verdict: str, reason: str, alternative: str = "") -> None:
        event_map = {"allow": "review_allowed", "deny": "review_denied", "confirm": "review_escalated"}
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO reviews(id, fingerprint, verdict, reason, alternative) VALUES (?,?,?,?,?)",
                (call.id, call.fingerprint, verdict, reason[:300], (alternative or "")[:500]),
            )
        self.record(call.context, call.tool, call.id, event_map.get(verdict, "review_escalated"))

    def history(self, thread: str, limit: int, offset: int) -> list[dict]:
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM audit WHERE thread_id=? ORDER BY seq DESC LIMIT ? OFFSET ?", (thread, limit, offset))]
