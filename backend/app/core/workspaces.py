"""Multi-workspace registry and isolated lazy-loaded runtime slots for AstraOps Web."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
import os
from pathlib import Path
import secrets
import time
from typing import Any

from fastapi import FastAPI, Request

from backend.app.agent.config import AstraConfig
from backend.app.agent.host import AstraRuntime
from backend.app.infra.locking import LockBusyError, file_lock
from backend.app.infra.storage import atomic_write_json, read_json_or_default

from ..modules.chat.service import ChatService
from .context_settings import ContextSettingsStore
from .errors import APIError
from .model_connections import ModelConnections

WORKSPACE_HEADER = "x-astraops-workspace"
MAX_WORKSPACE_NAME_LENGTH = 80
_SYSTEM_HIDDEN_DIRS = frozenset({"$recycle.bin", "system volume information", "$winreagent"})


def normalize_workspace_name(raw: str, fallback_path: Path) -> str:
    clean = " ".join(raw.split()).strip()
    if not clean:
        clean = fallback_path.name or str(fallback_path)
    if len(clean) > MAX_WORKSPACE_NAME_LENGTH:
        raise ValueError(f"工作区名称不能超过 {MAX_WORKSPACE_NAME_LENGTH} 个字符。")
    return clean


def _path_key(path: Path) -> str:
    resolved = str(path.resolve())
    return resolved.lower() if os.name == "nt" else resolved


@dataclass
class WorkspaceEntry:
    id: str
    name: str
    path: Path
    is_default: bool = False
    added_at: float = 0.0
    last_used_at: float = 0.0

    def to_record(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "path": str(self.path),
            "is_default": self.is_default,
            "added_at": self.added_at,
            "last_used_at": self.last_used_at,
        }


class WorkspaceSlot:
    """Isolated runtime, chat service, model connections, and context settings for one workspace directory."""

    def __init__(
        self,
        entry: WorkspaceEntry,
        *,
        base_config: AstraConfig,
        runtime_factory: Callable[[AstraConfig], AstraRuntime],
        include_environment: bool,
        global_connections_file: Path | None,
        shared_seed: dict | None,
        on_state_changed: Callable[[WorkspaceSlot], None],
    ) -> None:
        self.entry = entry
        self._runtime_factory = runtime_factory
        self._on_state_changed = on_state_changed
        ws_defaults = base_config.model_copy(update={"workspace": entry.path})
        self.connections = ModelConnections(
            ws_defaults,
            include_environment=include_environment,
            global_path=global_connections_file,
            shared_seed=shared_seed,
        )
        self.config: AstraConfig = self.connections.startup_config()
        self.context_settings = ContextSettingsStore(self.config)
        self.chat: ChatService | None = None
        self._stack = AsyncExitStack()
        self._start_lock = asyncio.Lock()

    async def ensure_started(self) -> None:
        if self.chat is not None or not self.config.api_key:
            return
        await self.start_chat(self.config)

    async def start_chat(self, cfg: AstraConfig, persist: Callable[[], None] | None = None) -> None:
        async with self._start_lock:
            if self.chat is not None:
                self.config = cfg
                if persist:
                    persist()
                self._on_state_changed(self)
                return
            cfg_ws = cfg.model_copy(update={"workspace": self.entry.path})
            async with AsyncExitStack() as startup:
                lock = file_lock(cfg_ws.workspace / ".agent" / "session.lock", non_blocking=True)
                startup.enter_context(lock)
                runtime = self._runtime_factory(cfg_ws)
                if self.context_settings.has_saved_override():
                    runtime.apply_context_settings(self.context_settings.load())
                startup.push_async_callback(runtime.aclose)
                chat = ChatService(runtime)
                if persist:
                    persist()
                runtime.cron.start()
                chat.start_event_loop()
                startup.push_async_callback(chat.stop_event_loop)
                self._stack.push_async_callback(startup.pop_all().aclose)
                self.chat = chat
                self.config = cfg_ws
                self._on_state_changed(self)

    def is_busy(self) -> bool:
        if self.chat is None:
            return False
        return self.chat._operation.locked() or self.chat.runtime.team.has_active_workers()

    def scheduled_jobs_count(self) -> int:
        if self.chat is not None:
            return len(self.chat.runtime.cron.list_jobs())
        raw = read_json_or_default(self.entry.path / ".scheduled_tasks.json", [])
        if not isinstance(raw, list):
            return 0
        return sum(1 for item in raw if isinstance(item, dict) and "id" in item and "cron" in item)

    async def aclose(self) -> None:
        self.chat = None
        await self._stack.aclose()
        self._stack = AsyncExitStack()


class WorkspaceManager:
    """Registry and lazy multi-slot pool for bound local workspaces."""

    def __init__(
        self,
        app: FastAPI,
        *,
        base_config: AstraConfig,
        runtime_factory: Callable[[AstraConfig], AstraRuntime],
        include_environment: bool,
        workspaces_file: Path | None = None,
        global_connections_file: Path | None = None,
    ) -> None:
        self.app = app
        self.base_config = base_config
        self.runtime_factory = runtime_factory
        self.include_environment = include_environment
        self.workspaces_file = workspaces_file
        self.global_connections_file = global_connections_file
        self._lock = asyncio.Lock()
        self._shared_seed: dict | None = None

        now = time.time()
        default_path = base_config.workspace.resolve()
        default_name = default_path.name or "默认工作区"
        self.entries: dict[str, WorkspaceEntry] = {
            "default": WorkspaceEntry(
                id="default",
                name=default_name,
                path=default_path,
                is_default=True,
                added_at=now,
                last_used_at=now,
            )
        }
        self.active_id: str = "default"
        self.slots: dict[str, WorkspaceSlot] = {}
        self._load_registry()

    def _load_registry(self) -> None:
        if self.workspaces_file is None:
            return
        raw = read_json_or_default(self.workspaces_file, None)
        if not isinstance(raw, dict):
            return
        default_key = _path_key(self.entries["default"].path)
        seen_paths = {default_key}
        items = raw.get("workspaces")
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                ws_id = str(item.get("id") or "").strip()
                raw_path = str(item.get("path") or "").strip()
                raw_name = str(item.get("name") or "").strip()
                if not ws_id or not raw_path:
                    continue
                if ws_id == "default":
                    if raw_name:
                        with suppress(ValueError):
                            self.entries["default"].name = normalize_workspace_name(
                                raw_name, self.entries["default"].path
                            )
                    continue
                try:
                    resolved = Path(raw_path).expanduser().resolve()
                except OSError:
                    continue
                pkey = _path_key(resolved)
                if pkey in seen_paths:
                    continue
                seen_paths.add(pkey)
                try:
                    clean_name = normalize_workspace_name(raw_name, resolved)
                except ValueError:
                    clean_name = (resolved.name or str(resolved))[:MAX_WORKSPACE_NAME_LENGTH]
                self.entries[ws_id] = WorkspaceEntry(
                    id=ws_id,
                    name=clean_name,
                    path=resolved,
                    is_default=False,
                    added_at=float(item.get("added_at") or time.time()),
                    last_used_at=float(item.get("last_used_at") or time.time()),
                )
        saved_active = str(raw.get("active_id") or "").strip()
        if saved_active in self.entries and (
            saved_active == "default" or self.entries[saved_active].path.is_dir()
        ):
            self.active_id = saved_active

    def _save_registry(self) -> None:
        if self.workspaces_file is None:
            return
        ordered = sorted(
            self.entries.values(),
            key=lambda item: (0 if item.is_default else 1, item.added_at),
        )
        payload = {
            "active_id": self.active_id,
            "workspaces": [item.to_record() for item in ordered],
        }
        atomic_write_json(self.workspaces_file, payload)

    def _on_slot_changed(self, slot: WorkspaceSlot) -> None:
        exported = slot.connections.export_payload()
        if exported:
            self._shared_seed = exported
            for other in self.slots.values():
                if other is not slot and other.chat is None:
                    other.connections._apply_saved_payload(exported)
                    other.connections._has_seed = True
                    other.config = other.connections.startup_config()
        if slot.entry.id == self.active_id:
            self._sync_app_state(slot)

    def _sync_app_state(self, slot: WorkspaceSlot) -> None:
        state = self.app.state
        state.workspaces = self
        state.connections = slot.connections
        state.context_settings = slot.context_settings
        state.config = slot.config
        state.chat = slot.chat
        state.start_chat = slot.start_chat

    def _build_slot(self, entry: WorkspaceEntry) -> WorkspaceSlot:
        slot = WorkspaceSlot(
            entry,
            base_config=self.base_config,
            runtime_factory=self.runtime_factory,
            include_environment=self.include_environment,
            global_connections_file=self.global_connections_file,
            shared_seed=self._shared_seed,
            on_state_changed=self._on_slot_changed,
        )
        exported = slot.connections.export_payload()
        if exported and self._shared_seed is None:
            self._shared_seed = exported
        return slot

    async def startup(self) -> None:
        # Build default slot first so its saved `.agent/model-connections.json` seeds global inheritance if needed
        default_slot = self._build_slot(self.entries["default"])
        self.slots["default"] = default_slot
        if self.active_id != "default":
            active_slot = self._build_slot(self.entries[self.active_id])
            self.slots[self.active_id] = active_slot
        else:
            active_slot = default_slot

        try:
            await active_slot.ensure_started()
        except LockBusyError:
            if self.active_id != "default":
                self.active_id = "default"
                active_slot = default_slot
                await active_slot.ensure_started()
            else:
                raise
        self._sync_app_state(active_slot)

    async def shutdown(self) -> None:
        slots = list(self.slots.values())
        self.slots.clear()
        for slot in reversed(slots):
            with suppress(Exception):
                await slot.aclose()
        self.app.state.chat = None

    @property
    def active_slot(self) -> WorkspaceSlot:
        return self.slots[self.active_id]

    async def get_or_load_slot(self, workspace_id: str | None = None) -> WorkspaceSlot:
        target_id = (workspace_id or "").strip() or self.active_id
        entry = self.entries.get(target_id)
        if entry is None:
            raise APIError(404, "WORKSPACE_NOT_FOUND", f"找不到工作区 '{target_id}'，可能已解除绑定。")
        if not entry.is_default and not entry.path.is_dir():
            raise APIError(422, "WORKSPACE_PATH_MISSING", f"工作区目录不存在：{entry.path}")

        async with self._lock:
            slot = self.slots.get(target_id)
            if slot is None:
                slot = self._build_slot(entry)
                self.slots[target_id] = slot
            try:
                await slot.ensure_started()
            except LockBusyError:
                raise APIError(409, "WORKSPACE_LOCKED", "该工作区正被另一 AstraOps 进程占用。") from None
            return slot

    def list_public(self) -> dict[str, Any]:
        ordered = sorted(
            self.entries.values(),
            key=lambda item: (0 if item.is_default else 1, item.added_at),
        )
        rows: list[dict[str, Any]] = []
        for entry in ordered:
            slot = self.slots.get(entry.id)
            exists = entry.path.is_dir() or (entry.is_default and not entry.path.exists())
            rows.append(
                {
                    "id": entry.id,
                    "name": entry.name,
                    "path": str(entry.path),
                    "is_default": entry.is_default,
                    "active": entry.id == self.active_id,
                    "exists": entry.path.is_dir(),
                    "available": exists,
                    "loaded": slot is not None and slot.chat is not None,
                    "busy": slot.is_busy() if slot is not None else False,
                    "scheduled_jobs": slot.scheduled_jobs_count()
                    if slot is not None
                    else (
                        sum(
                            1
                            for item in (read_json_or_default(entry.path / ".scheduled_tasks.json", []) or [])
                            if isinstance(item, dict) and "id" in item and "cron" in item
                        )
                        if entry.path.is_dir()
                        else 0
                    ),
                    "last_used_at": entry.last_used_at,
                }
            )
        return {
            "active_id": self.active_id,
            "workspaces": rows,
        }

    async def activate(self, workspace_id: str) -> WorkspaceSlot:
        slot = await self.get_or_load_slot(workspace_id)
        slot.entry.last_used_at = time.time()
        self.active_id = slot.entry.id
        self._sync_app_state(slot)
        self._save_registry()
        return slot

    async def bind(
        self,
        raw_path: str,
        name: str = "",
        *,
        create_if_missing: bool = False,
        activate: bool = True,
    ) -> WorkspaceSlot:
        clean_raw = raw_path.strip()
        if not clean_raw:
            raise APIError(422, "INVALID_WORKSPACE_PATH", "请输入或选择有效的工作区目录路径。")
        try:
            resolved = Path(clean_raw).expanduser().resolve()
        except OSError as exc:
            raise APIError(422, "INVALID_WORKSPACE_PATH", f"路径格式无效：{exc}") from exc

        if resolved.exists() and not resolved.is_dir():
            raise APIError(422, "INVALID_WORKSPACE_PATH", "所选路径是文件而非文件夹，请选择目录。")
        if not resolved.exists():
            if not create_if_missing:
                raise APIError(404, "WORKSPACE_PATH_MISSING", f"目录不存在：{resolved}")
            try:
                resolved.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise APIError(500, "WORKSPACE_MKDIR_FAILED", f"无法创建工作区目录：{exc}") from exc

        try:
            clean_name = normalize_workspace_name(name, resolved)
        except ValueError as exc:
            raise APIError(422, "INVALID_WORKSPACE_NAME", str(exc)) from exc

        target_key = _path_key(resolved)
        existing = next((e for e in self.entries.values() if _path_key(e.path) == target_key), None)
        if existing is not None:
            if name.strip():
                existing.name = clean_name
            existing.last_used_at = time.time()
            self._save_registry()
            return await (self.activate(existing.id) if activate else self.get_or_load_slot(existing.id))

        now = time.time()
        ws_id = f"ws_{secrets.token_hex(4)}"
        while ws_id in self.entries:
            ws_id = f"ws_{secrets.token_hex(4)}"
        entry = WorkspaceEntry(
            id=ws_id,
            name=clean_name,
            path=resolved,
            is_default=False,
            added_at=now,
            last_used_at=now,
        )
        self.entries[ws_id] = entry
        self._save_registry()
        return await (self.activate(ws_id) if activate else self.get_or_load_slot(ws_id))

    def rename(self, workspace_id: str, name: str) -> WorkspaceEntry:
        entry = self.entries.get(workspace_id.strip())
        if entry is None:
            raise APIError(404, "WORKSPACE_NOT_FOUND", f"找不到工作区 '{workspace_id}'。")
        try:
            entry.name = normalize_workspace_name(name, entry.path)
        except ValueError as exc:
            raise APIError(422, "INVALID_WORKSPACE_NAME", str(exc)) from exc
        self._save_registry()
        return entry

    async def unbind(self, workspace_id: str) -> str:
        target_id = workspace_id.strip()
        entry = self.entries.get(target_id)
        if entry is None:
            raise APIError(404, "WORKSPACE_NOT_FOUND", f"找不到工作区 '{target_id}'。")
        if entry.is_default:
            raise APIError(422, "DEFAULT_WORKSPACE_PROTECTED", "系统默认工作区不可解除绑定。")

        async with self._lock:
            slot = self.slots.get(target_id)
            if slot is not None and slot.is_busy():
                raise APIError(409, "WORKSPACE_BUSY", "该工作区正在执行任务，请等待完成后再解除绑定。")
            if slot is not None:
                del self.slots[target_id]
                await slot.aclose()
            del self.entries[target_id]
            if self.active_id == target_id:
                self.active_id = "default"
                default_slot = self.slots.get("default")
                if default_slot is None:
                    default_slot = self._build_slot(self.entries["default"])
                    self.slots["default"] = default_slot
                await default_slot.ensure_started()
                self._sync_app_state(default_slot)
            self._save_registry()
        return self.active_id

    def browse_directories(self, raw_path: str | None = None) -> dict[str, Any]:
        clean = (raw_path or "").strip()
        roots = self._list_roots()
        if not clean:
            if os.name == "nt":
                return {
                    "current": "",
                    "parent": None,
                    "roots": roots,
                    "directories": [
                        {"name": r["label"], "path": r["path"], "is_git": False, "is_astraops": False}
                        for r in roots
                        if r["kind"] == "drive"
                    ],
                }
            clean = str(Path.home())

        try:
            target = Path(clean).expanduser().resolve()
        except OSError as exc:
            raise APIError(422, "INVALID_WORKSPACE_PATH", f"路径无效：{exc}") from exc

        if not target.exists() or not target.is_dir():
            raise APIError(404, "DIR_NOT_FOUND", f"目录不存在：{target}")

        if target.parent == target:
            parent: str | None = "" if os.name == "nt" else None
        else:
            parent = str(target.parent)

        subdirs: list[dict[str, Any]] = []
        try:
            children = list(target.iterdir())
        except PermissionError:
            raise APIError(403, "DIR_PERMISSION_DENIED", f"无权访问目录：{target}") from None
        except OSError as exc:
            raise APIError(500, "DIR_READ_FAILED", f"读取目录失败：{exc}") from exc

        for child in children:
            name = child.name
            if not name or name.lower() in _SYSTEM_HIDDEN_DIRS:
                continue
            try:
                if not child.is_dir():
                    continue
                is_git = (child / ".git").exists()
                is_astraops = (child / ".agent").is_dir()
            except OSError:
                continue
            subdirs.append(
                {
                    "name": name,
                    "path": str(child),
                    "is_git": is_git,
                    "is_astraops": is_astraops,
                }
            )

        subdirs.sort(key=lambda item: (item["name"].startswith("."), item["name"].lower()))
        return {
            "current": str(target),
            "parent": parent,
            "roots": roots,
            "directories": subdirs[:400],
        }

    def create_directory(self, parent_path: str, folder_name: str) -> str:
        clean_parent = parent_path.strip()
        clean_folder = folder_name.strip()
        if not clean_parent:
            raise APIError(422, "INVALID_WORKSPACE_PATH", "请先选择一个父目录后再新建文件夹。")
        if not clean_folder or any(sep in clean_folder for sep in ("/", "\\", "..", ":")):
            raise APIError(422, "INVALID_FOLDER_NAME", "文件夹名称不合法，请使用单层目录名称。")
        try:
            base = Path(clean_parent).expanduser().resolve()
            if not base.is_dir():
                raise APIError(404, "DIR_NOT_FOUND", f"父目录不存在：{base}")
            created = (base / clean_folder).resolve()
            if created.parent != base:
                raise APIError(422, "INVALID_FOLDER_NAME", "文件夹名称不能越出父目录。")
            created.mkdir(parents=False, exist_ok=True)
        except APIError:
            raise
        except OSError as exc:
            raise APIError(500, "WORKSPACE_MKDIR_FAILED", f"创建文件夹失败：{exc}") from exc
        return str(created)

    def _list_roots(self) -> list[dict[str, str]]:
        roots: list[dict[str, str]] = []
        home = Path.home().resolve()
        if home.is_dir():
            roots.append({"kind": "bookmark", "label": "用户主目录", "path": str(home)})
        default_ws = self.entries["default"].path
        if default_ws.is_dir():
            roots.append({"kind": "bookmark", "label": "默认工作区", "path": str(default_ws)})
        if os.name == "nt":
            for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                drive = Path(f"{letter}:\\")
                with suppress(OSError):
                    if drive.exists():
                        roots.append({"kind": "drive", "label": f"{letter}:\\", "path": f"{letter}:\\"})
        else:
            roots.append({"kind": "drive", "label": "/", "path": "/"})
        return roots


async def resolve_workspace_slot(request: Request) -> WorkspaceSlot:
    manager: WorkspaceManager = request.app.state.workspaces
    requested_id = (request.headers.get(WORKSPACE_HEADER) or "").strip()
    return await manager.get_or_load_slot(requested_id or None)
