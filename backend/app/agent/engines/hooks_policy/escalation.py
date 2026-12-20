"""Shared permission broker for checkpointed lead calls and live teammate calls."""
import asyncio
from dataclasses import dataclass
from difflib import unified_diff
from pathlib import Path
from threading import RLock
from time import time
from typing import Callable

from backend.app.agent.engines.bus import AstraBus
from backend.app.agent.engines.task_worktree import TaskWorktreeEngine

from .audit import PermissionJournal
from .grants import Grant
from .models import (
    DEFAULT_PERMISSION_MODE,
    PERMISSION_MODE_LABELS,
    Call,
    PermissionContext,
    PermissionMode,
    digest,
    normalize_permission_mode,
)
from .reviewer import PermissionReviewer, ReviewDecision
from .roles import FILES, WRITES, file_target, path_kind


@dataclass
class Waiting:
    call: Call
    card: dict
    future: asyncio.Future
    protocol_id: str


def _redact(value):
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, dict):
        secrets = ("key", "token", "password", "secret", "authorization", "cookie")
        return {key: "•••" if any(word in key.lower() for word in secrets) else _redact(item)
                for key, item in value.items()}
    return value


def _preview(call: Call, args: dict) -> str:
    path = call.target
    if call.tool not in WRITES or call.kind != "ordinary" or not path:
        return ""
    try:
        if path.exists() and path.stat().st_size > 65536:
            return "文件超过 64 KiB，省略差异。"
        old = path.read_text(encoding="utf-8") if path.is_file() else ""
        new = args["content"] if call.tool == "write_file" else old.replace(args["old_text"], args["new_text"], 1)
        lines = unified_diff(old.splitlines(), new.splitlines(), "原文件", "修改后", lineterm="")
        body = "\n".join(lines)
        return body[:6000] + ("\n…差异已截断" if len(body) > 6000 else "")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "无法生成差异。"


class PermissionBroker:
    def __init__(
        self,
        bus: AstraBus,
        tasks: TaskWorktreeEngine,
        timeout: float = 600,
        *,
        default_mode: PermissionMode = DEFAULT_PERMISSION_MODE,
        reviewer: PermissionReviewer | None = None,
    ):
        self.bus, self.tasks, self.timeout = bus, tasks, timeout
        self.default_mode: PermissionMode = normalize_permission_mode(default_mode)
        self.reviewer = reviewer or PermissionReviewer()
        self.lock = RLock()
        self.journal = PermissionJournal(tasks.workspace)
        self._origins: dict[str, str] = {}
        self._waiting: dict[str, Waiting] = {}
        self._grants: dict[str, Grant] = {}
        self._unsubscribe = [bus.events.subscribe(topic, self._assignment_changed)
                             for topic in ("task.assignment_changed", "task.assignment_released")]

    def get_mode(self, thread: str) -> PermissionMode:
        with self.lock:
            try:
                return normalize_permission_mode(self.journal.get_mode(thread, self.default_mode))
            except ValueError:
                return self.default_mode

    def set_mode(self, thread: str, raw_mode: str) -> PermissionMode:
        mode = normalize_permission_mode(raw_mode)
        with self.lock:
            previous = self.get_mode(thread)
            stored = self.journal.get_mode(thread, "")
            if previous == mode and stored == mode:
                return mode
            self.journal.set_mode(thread, mode, record_audit=(previous != mode or not stored))
            if mode == "read_only":
                for grant in list(self._grants.values()):
                    if grant.context.thread_id == thread:
                        self.revoke(thread, grant.id, "revoked")
        self.bus.events.publish(
            "permission.mode_changed",
            {"mode": mode, "previous": previous},
            source="permissions",
            thread_id=thread,
        )
        return mode

    def _assignment_changed(self, event):
        self.invalidate(lambda ctx: ctx.actor == event.payload["owner"])

    def begin(self, thread: str, message: str):
        with self.lock:
            if self._origins.get(thread) != message:
                self.invalidate(lambda c: c.thread_id == thread and not c.task_id and c.message_id != message)
                self._origins[thread] = message

    def end(self, thread: str):
        with self.lock:
            self.invalidate(lambda c: c.thread_id == thread and not c.task_id)
            self._origins.pop(thread, None)

    def context(self, thread: str, worker=None) -> PermissionContext:
        actor = worker.name if worker else "agent"
        task, version, cwd = self.tasks.assignment_snapshot(actor)
        with self.lock:
            return PermissionContext(thread, "teammate" if worker else "lead", actor,
                                     worker.instance if worker else "lead", task, version, cwd.resolve(),
                                     self._origins.get(thread, ""))

    def inspect(self, ctx: PermissionContext, key: str, tool: str, args: dict, intent=None) -> Call:
        target, kind, grant_id = None, "", None
        mode = self.get_mode(ctx.thread_id)
        if tool in FILES and isinstance(args.get("path"), str):
            try:
                target = file_target(ctx.cwd, args["path"])
                kind = path_kind(ctx.cwd, target)
            except (OSError, ValueError, RuntimeError):
                kind = "blocked"
            if kind == "ordinary" and tool in WRITES and mode == "read_only":
                with self.lock:
                    grant_id = next((g.id for g in self._grants.values() if g.covers(ctx, target)), None)
        verdict = self.bus.events.run_interceptors("pre_tool_use", dict(
            name=tool, args=dict(args), cwd=ctx.cwd, role=ctx.role, actor=ctx.actor, intent=intent,
            granted=grant_id is not None, thread_id=ctx.thread_id, task_id=ctx.task_id, mode=mode))
        fingerprint = digest([key, ctx.binding, tool, args, target, kind])
        return Call(ctx, key, tool, fingerprint, target, kind, verdict.action, verdict.reason, grant_id)

    async def review(
        self, call: Call, args: dict, intent: str | None, *, active_request: str = ""
    ) -> ReviewDecision:
        with self.lock:
            cached = self.journal.get_review(call)
        if cached is not None:
            return ReviewDecision(cached[0], cached[1], cached[2])  # type: ignore[arg-type]

        autonomous = self.get_mode(call.context.thread_id) == "ai_full"
        decision = await self.reviewer.evaluate(
            call,
            args,
            intent=intent,
            active_request=active_request,
            diff=_preview(call, args),
            autonomous=autonomous,
        )
        if autonomous and decision.verdict == "confirm":
            decision = ReviewDecision(
                "deny",
                decision.reason,
                decision.alternative or "请缩小操作范围或改用工作区内无副作用的安全工具后重新提交 AI 审批。",
            )
        first_save = False
        with self.lock:
            existing = self.journal.get_review(call)
            if existing is not None:
                return ReviewDecision(existing[0], existing[1], existing[2])  # type: ignore[arg-type]
            self.journal.save_review(call, decision.verdict, decision.reason, decision.alternative)
            first_save = True
        if first_save:
            self.notify(call, "reviewed", decision.verdict)
            if decision.verdict == "confirm" and call.context.role == "lead":
                self.notify(call, "requested")
        return decision

    def notify(self, call: Call, event: str, outcome: str = ""):
        ctx = call.context
        self.bus.events.publish("permission." + event, dict(
            request_id=call.id, actor=ctx.actor, role=ctx.role, task_id=ctx.task_id,
            tool=call.tool, outcome=outcome), source="permissions", thread_id=ctx.thread_id)

    def prepare(self, call: Call):
        with self.lock:
            row, created = self.journal.prepare(call)
            if created and call.context.role == "lead" and call.action in {"confirm", "escalate"}:
                self.notify(call, "requested")
            return row

    def card(self, call: Call, args: dict, intent: str | None, created: float, *, review_note: str = "") -> dict:
        ctx = call.context
        sensitive = call.kind == "sensitive"
        visible = {"path": args.get("path")} if sensitive else args
        if call.tool == "save_skill" and isinstance(visible, dict) and isinstance(visible.get("body"), str):
            raw_body = visible["body"]
            if len(raw_body) > 1200:
                visible = {**visible, "body": raw_body[:1200] + "\n…(正文预览已截断)"}
        if call.tool.startswith("mcp__"):
            visible = _redact(visible)
        note = None if sensitive else ((review_note or call.review_note or "").strip() or None)
        return dict(request_id=call.id, fingerprint=call.fingerprint, tool=call.tool, role=ctx.role,
                    actor=ctx.actor, instance=ctx.instance, task_id=ctx.task_id, version=ctx.version,
                    thread_id=ctx.thread_id, cwd=str(ctx.cwd), message_id=ctx.message_id,
                    intent=None if sensitive else intent, review_note=note, args=visible, reason=call.reason,
                    target=str(call.target) if call.target else None, grantable=call.grantable,
                    directory=str(call.target.parent) if call.grantable and call.target.parent != ctx.cwd else None,
                    diff=_preview(call, args), sensitive=sensitive, created=created,
                    expires_at=created + self.timeout if ctx.role == "teammate" else None)

    def describe(self, thread: str, arg: str = "") -> str:
        clean_arg = arg.strip()
        if clean_arg == "mode" or clean_arg.startswith("mode "):
            parts = clean_arg.split(maxsplit=1)
            if len(parts) == 2:
                updated = self.set_mode(thread, parts[1])
                return f"已切换权限模式 · {PERMISSION_MODE_LABELS[updated]}"
            return f"当前权限模式 · {PERMISSION_MODE_LABELS[self.get_mode(thread)]}"
        if clean_arg:
            return "已撤销授权" if self.revoke(thread, clean_arg.split()[1]) else "授权不存在或已失效"
        mode_label = PERMISSION_MODE_LABELS[self.get_mode(thread)]
        pending, grants = self.pending(thread), self.grants(thread)
        lines = [f"权限模式 · {mode_label} · 队友待审批 {len(pending)} · 有效授权 {len(grants)}"]
        lines.extend(f"{w['actor']} · {w['tool']} · 等待审批" for w in pending)
        lines.extend(f"{g['actor']} · {g['path']} · /permissions revoke {g['id']}" for g in grants)
        return "\n".join(lines)

    def pending(self, thread: str) -> list[dict]:
        with self.lock:
            return [dict(w.card) for w in self._waiting.values() if w.call.context.thread_id == thread]

    def grants(self, thread: str) -> list[dict]:
        with self.lock:
            return [g.public() for g in self._grants.values() if g.context.thread_id == thread]

    def history(self, thread: str, limit=50, offset=0):
        with self.lock:
            return self.journal.history(thread, limit, offset)

    def revoke(self, thread: str, key: str, event="revoked") -> bool:
        with self.lock:
            grant = self._grants.get(key)
            if not grant or grant.context.thread_id != thread:
                return False
            del self._grants[key]
            self.journal.record(grant.context, "files", key, event)
            self.bus.events.publish("permission." + event, dict(grant_id=key, actor=grant.context.actor,
                                    role=grant.context.role, tool="files"), source="permissions", thread_id=thread)
            return True

    def invalidate(self, matches: Callable[[PermissionContext], bool]):
        with self.lock:
            for grant in list(self._grants.values()):
                if matches(grant.context):
                    self.revoke(grant.context.thread_id, grant.id, "expired")
            for w in list(self._waiting.values()):
                if matches(w.call.context):
                    self._resolve(w, "expired")

    def _resolve(self, w: Waiting, result: str):
        call = w.call
        self._waiting.pop(call.id, None)
        approved = result in {"once", "task", "file"}
        self.bus.mailbox.resolve_protocol_response(response_type="permission_response", request_id=w.protocol_id,
            approve=approved, from_agent="lead", to_agent=call.context.actor)
        if not approved:
            self.journal.transition(call, result)
        self.notify(call, "expired" if result == "expired" else "resolved", result)
        def wake():
            if not w.future.done():
                w.future.set_result(result)
        w.future.get_loop().call_soon_threadsafe(wake)

    def decide(self, thread: str, key: str, approved: bool, scope: str = "once") -> bool:
        with self.lock:
            w = self._waiting.get(key)
            if not w or w.call.context.thread_id != thread:
                return False
            if time() >= w.card["expires_at"] or w.future.done():
                self._resolve(w, "expired")
                return False
            if approved and scope != "once":
                Grant.issue(w.call, scope)  # validate scope before consuming the request
            self._resolve(w, scope if approved else "denied")
            return True

    async def wait(
        self, call: Call, args: dict, intent: str | None, created: float, *, review_note: str = ""
    ) -> str:
        ctx = call.context
        with self.lock:
            if call.id in self._waiting:
                return "denied"
            card = self.card(call, args, intent, created, review_note=review_note)
            req = self.bus.mailbox.create_protocol_request(protocol_type="permission", sender=ctx.actor,
                target="lead", payload=call.id, task_id=ctx.task_id, work_version=ctx.version,
                thread_id=ctx.thread_id, worker_instance=ctx.instance)
            future = asyncio.get_running_loop().create_future()
            self._waiting[call.id] = Waiting(call, card, future, req.request_id)
            self.notify(call, "requested")
        try:
            return await asyncio.wait_for(asyncio.shield(future), self.timeout)
        except TimeoutError:
            return "expired"
        finally:
            with self.lock:
                if call.id in self._waiting:
                    self._resolve(self._waiting[call.id], "expired")

    def reserve(self, call: Call, ticket: dict) -> bool:
        """Single atomic admission before invoking the tool. Never retry an unknown outcome."""
        with self.lock:
            scope = ticket.get("scope")
            if call.action == "deny" or ticket.get("fingerprint") != call.fingerprint:
                return False
            ctx = call.context
            task_id, version, cwd = self.tasks.assignment_snapshot(ctx.actor)
            if (task_id, version, cwd.resolve()) != (ctx.task_id, ctx.version, ctx.cwd):
                return False
            if not task_id and self._origins.get(ctx.thread_id, "") != ctx.message_id:
                return False
            if scope == "auto":
                if call.grant_id and call.grant_id not in self._grants:
                    return False
                if call.action != "allow" or ticket.get("grant_id") != call.grant_id:
                    return False
            elif scope == "review":
                cached = self.journal.get_review(call)
                if call.action != "review" or cached is None or cached[0] != "allow":
                    return False
            elif scope not in {"once", "task", "file"}:
                return False
            grant = Grant.issue(call, scope) if scope in {"task", "file"} else None
            if not self.journal.transition(call, "executing"):
                return False
            if scope not in {"auto", "review"}:
                self.journal.record(ctx, call.tool, call.id, "approved_" + scope)
            if grant:
                self.journal.record(call.context, call.tool, grant.id, "granted")
                self._grants[grant.id] = grant
            if call.grant_id and scope == "auto":
                self.journal.record(call.context, call.tool, call.id, "rule_allowed")
            return True

    def finish(self, call: Call, success: bool):
        with self.lock:
            self.journal.transition(call, "returned" if success else "error", "executing")

    def reject(self, call: Call):
        with self.lock:
            self.journal.transition(call, "denied")

    def close(self):
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self.invalidate(lambda _: True)
        self.journal.db.close()
