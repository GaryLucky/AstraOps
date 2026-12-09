"""CronEngine: 5-field Cron scheduler delivering due jobs into IngressBus."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
import secrets
import threading

from astraops.engines.bus import AstraBus
from astraops.infra.storage import atomic_write_json, read_json_or_default

FIELD_BOUNDS = (
    (0, 59, "minute"),
    (0, 23, "hour"),
    (1, 31, "day_of_month"),
    (1, 12, "month"),
    (0, 7, "day_of_week"),
)


def _validate_cron_field(expr: str, low: int, high: int, label: str) -> None:
    if not expr:
        raise ValueError(f"Empty cron {label} field")
    for part in expr.split(","):
        step = 1
        base = part
        if "/" in part:
            base, step_str = part.split("/", 1)
            if not step_str.isdigit() or int(step_str) <= 0:
                raise ValueError(f"Invalid step '{part}' in {label}")
            step = int(step_str)
        if base == "*":
            continue
        if "-" in base:
            start_s, end_s = base.split("-", 1)
            if not (start_s.isdigit() and end_s.isdigit()):
                raise ValueError(f"Invalid range '{part}' in {label}")
            s_val, e_val = int(start_s), int(end_s)
            if s_val > e_val or s_val < low or e_val > high:
                raise ValueError(f"Out-of-bounds range '{part}' in {label}")
        else:
            if not base.isdigit():
                raise ValueError(f"Invalid value '{part}' in {label}")
            val = int(base)
            if val < low or val > high:
                raise ValueError(f"Value {val} out of bounds [{low}, {high}] in {label}")
        _ = step


def validate_cron_expression(cron: str) -> str:
    fields = cron.strip().split()
    if len(fields) != 5:
        raise ValueError("Cron expression must have exactly 5 fields: min hour dom month dow")
    for expr, (low, high, label) in zip(fields, FIELD_BOUNDS):
        _validate_cron_field(expr, low, high, label)
    return " ".join(fields)


def _field_matches(expr: str, value: int, low: int, *, is_dow: bool = False) -> bool:
    for part in expr.split(","):
        step = 1
        base = part
        if "/" in part:
            base, step_s = part.split("/", 1)
            step = int(step_s)
        if base == "*":
            if (value - low) % step == 0:
                return True
            continue
        if "-" in base:
            s_val, e_val = (int(x) for x in base.split("-", 1))
            candidates = range(s_val, e_val + 1, step)
            for c in candidates:
                norm_c = 0 if (is_dow and c == 7) else c
                if norm_c == value:
                    return True
        else:
            c = int(base)
            norm_c = 0 if (is_dow and c == 7) else c
            if norm_c == value:
                return True
    return False


def cron_matches(cron: str, dt: datetime) -> bool:
    minute_f, hour_f, dom_f, month_f, dow_f = cron.strip().split()
    if not _field_matches(minute_f, dt.minute, 0):
        return False
    if not _field_matches(hour_f, dt.hour, 0):
        return False
    if not _field_matches(month_f, dt.month, 1):
        return False
    # Cron weekday: 0 or 7 is Sunday, 1..6 is Monday..Saturday
    cron_dow = (dt.weekday() + 1) % 7
    dom_wild = dom_f == "*"
    dow_wild = dow_f == "*"
    dom_ok = _field_matches(dom_f, dt.day, 1)
    dow_ok = _field_matches(dow_f, cron_dow, 0, is_dow=True)
    if not dom_wild and not dow_wild:
        return dom_ok or dow_ok
    return dom_ok and dow_ok


@dataclass
class CronJob:
    id: str
    cron: str
    prompt: str
    durable: bool = True
    thread_id: str = "default"
    last_fired_minute: str = ""


class CronEngine:
    """Self-contained cron scheduler decoupled from the agent loop via IngressBus."""

    def __init__(self, workspace: Path, bus: AstraBus) -> None:
        self.workspace = workspace.resolve()
        self.bus = bus
        self.store_path = self.workspace / ".scheduled_tasks.json"
        self._lock = threading.RLock()
        self._jobs: dict[str, CronJob] = {}
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self.load_durable_jobs()

    def load_durable_jobs(self) -> None:
        raw = read_json_or_default(self.store_path, [])
        with self._lock:
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, dict) and "id" in item and "cron" in item and "prompt" in item:
                        try:
                            validate_cron_expression(item["cron"])
                        except ValueError:
                            continue
                        job = CronJob(
                            id=str(item["id"]),
                            cron=str(item["cron"]),
                            prompt=str(item["prompt"]),
                            durable=bool(item.get("durable", True)),
                            thread_id=str(item.get("thread_id", self.bus.default_thread_id)),
                        )
                        self._jobs[job.id] = job

    def _save_durable_jobs(self) -> None:
        with self._lock:
            durable = [
                asdict(j)
                for j in self._jobs.values()
                if j.durable
            ]
        atomic_write_json(self.store_path, durable)

    def schedule(
        self, cron: str, prompt: str, *, durable: bool = True, thread_id: str | None = None
    ) -> CronJob:
        normalized = validate_cron_expression(cron)
        clean_prompt = prompt.strip()
        if not clean_prompt:
            raise ValueError("Scheduled prompt cannot be empty")
        job = CronJob(
            id=f"cron_{secrets.token_hex(4)}",
            cron=normalized,
            prompt=clean_prompt,
            durable=durable,
            thread_id=thread_id or self.bus.default_thread_id,
        )
        with self._lock:
            self._jobs[job.id] = job
            if durable:
                self._save_durable_jobs()
        self.bus.events.publish("cron.scheduled", asdict(job), source="cron")
        return job

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            removed = self._jobs.pop(job_id, None)
            if removed and removed.durable:
                self._save_durable_jobs()
        if removed:
            self.bus.events.publish("cron.cancelled", {"id": job_id}, source="cron")
            return True
        return False

    def list_jobs(self) -> list[CronJob]:
        with self._lock:
            return list(self._jobs.values())

    def tick(self, now: datetime | None = None) -> list[CronJob]:
        """Check all jobs against `now` and enqueue due prompts into IngressBus."""
        dt = now or datetime.now()
        minute_key = dt.strftime("%Y-%m-%d %H:%M")
        fired: list[CronJob] = []
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            if job.last_fired_minute == minute_key:
                continue
            if cron_matches(job.cron, dt):
                job.last_fired_minute = minute_key
                fired.append(job)
                self.bus.ingress.enqueue(
                    kind="cron.fired",
                    thread_id=job.thread_id,
                    content=f"[Scheduled ({job.id})] {job.prompt}",
                    metadata={"job_id": job.id, "cron": job.cron, "prompt": job.prompt},
                )
                self.bus.events.publish(
                    "cron.fired", {"job_id": job.id, "prompt": job.prompt}, source="cron"
                )
        return fired

    async def _loop(self, poll_seconds: float = 5.0) -> None:
        while self._running:
            self.tick()
            await asyncio.sleep(poll_seconds)

    def start(self, poll_seconds: float = 5.0) -> None:
        if self._running:
            return
        self._running = True
        try:
            loop = asyncio.get_running_loop()
            self._task = loop.create_task(self._loop(poll_seconds))
        except RuntimeError:
            self._task = None

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
