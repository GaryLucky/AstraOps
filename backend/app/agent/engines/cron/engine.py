"""Persistent Cron jobs and dispatch to the ingress queue."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime
import logging
from pathlib import Path
import secrets
import threading

from backend.app.agent.engines.bus import AstraBus
from backend.app.agent.engines.cron.expression import cron_matches, validate_cron_expression
from backend.app.infra.storage import atomic_write_json, read_json_or_default

logger = logging.getLogger(__package__)


@dataclass
class CronJob:
    id: str
    cron: str
    prompt: str
    recurring: bool = True
    durable: bool = True
    thread_id: str = "default"
    last_fired_minute: str = ""
    pending_delivery: bool = False


class CronEngine:
    """Self-contained cron scheduler decoupled from the agent loop via IngressBus."""

    def __init__(self, workspace: Path, bus: AstraBus) -> None:
        self.workspace = workspace.resolve()
        self.bus = bus
        self.store_path = self.workspace / ".scheduled_tasks.json"
        self._lock = threading.RLock()
        self._jobs: dict[str, CronJob] = {}
        self._task: asyncio.Task[None] | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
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
                            recurring=bool(item.get("recurring", True)),
                            durable=bool(item.get("durable", True)),
                            thread_id=str(item.get("thread_id", self.bus.default_thread_id)),
                            last_fired_minute=str(item.get("last_fired_minute", "")),
                            pending_delivery=bool(item.get("pending_delivery", False)),
                        )
                        self._jobs[job.id] = job
                        if job.pending_delivery and not self.bus.ingress.has_job_event(job.id):
                            try:
                                self.bus.ingress.enqueue(
                                    kind="cron.fired",
                                    thread_id=job.thread_id,
                                    content=f"[Scheduled ({job.id})] {job.prompt}",
                                    metadata={
                                        "job_id": job.id,
                                        "cron": job.cron,
                                        "prompt": job.prompt,
                                        "recurring": job.recurring,
                                    },
                                )
                            except OSError as exc:
                                logger.warning("Could not restore pending Cron delivery %s: %s", job.id, exc)

    def _save_durable_jobs(self, jobs: dict[str, CronJob]) -> None:
        atomic_write_json(self.store_path, [asdict(job) for job in jobs.values() if job.durable])

    def schedule(
        self,
        cron: str,
        prompt: str,
        *,
        recurring: bool = True,
        durable: bool = True,
        thread_id: str | None = None,
    ) -> CronJob:
        normalized = validate_cron_expression(cron)
        clean_prompt = prompt.strip()
        if not clean_prompt:
            raise ValueError("Scheduled prompt cannot be empty")
        job = CronJob(
            id=f"cron_{secrets.token_hex(4)}",
            cron=normalized,
            prompt=clean_prompt,
            recurring=recurring,
            durable=durable,
            thread_id=thread_id or self.bus.events.current_thread_id or self.bus.default_thread_id,
        )
        with self._lock:
            jobs = {**self._jobs, job.id: job}
            if durable:
                self._save_durable_jobs(jobs)
            self._jobs = jobs
        self.bus.events.publish("cron.scheduled", asdict(job), source="cron", thread_id=job.thread_id)
        return job

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            removed = self._jobs.get(job_id)
            if removed is None:
                return False
            jobs = self._jobs.copy()
            del jobs[job_id]
            if removed.durable:
                self._save_durable_jobs(jobs)
            self._jobs = jobs
            try:
                self.bus.ingress.discard_job_events(job_id)
            except OSError as exc:
                logger.warning("Could not discard queued events for cancelled Cron job %s: %s", job_id, exc)
        self.bus.events.publish("cron.cancelled", {"id": job_id}, source="cron", thread_id=removed.thread_id)
        return True

    def acknowledge(self, job_ids: list[str]) -> None:
        """Remove one-shot jobs (`recurring=False`) once a model turn accepts their prompts."""
        if not job_ids:
            return
        removed_jobs: list[CronJob] = []
        with self._lock:
            jobs = self._jobs.copy()
            durable_changed = False
            for job_id in job_ids:
                current = jobs.get(job_id)
                if current is not None and not current.recurring and current.pending_delivery:
                    del jobs[job_id]
                    removed_jobs.append(current)
                    durable_changed = durable_changed or current.durable
            if removed_jobs:
                if durable_changed:
                    try:
                        self._save_durable_jobs(jobs)
                    except OSError as exc:
                        logger.warning("Could not persist acknowledged Cron jobs: %s", exc)
                        return
                self._jobs = jobs
        for job in removed_jobs:
            self.bus.events.publish("cron.completed", {"id": job.id}, source="cron", thread_id=job.thread_id)

    @property
    def is_running(self) -> bool:
        return self._running

    def has_queued_event(self, job_id: str) -> bool:
        return self.bus.ingress.has_job_event(job_id)

    def list_jobs(self) -> list[CronJob]:
        with self._lock:
            return list(self._jobs.values())

    def count_for_thread(self, thread_id: str) -> int:
        with self._lock:
            return sum(1 for job in self._jobs.values() if job.thread_id == thread_id)

    def tick(self, now: datetime | None = None) -> list[CronJob]:
        """Check all jobs against `now` and enqueue due prompts into IngressBus."""
        dt = now or datetime.now()
        minute_key = dt.strftime("%Y-%m-%d %H:%M")
        fired: list[CronJob] = []
        with self._lock:
            durable_changed = False
            for job in self._jobs.values():
                if job.pending_delivery:
                    continue
                if job.last_fired_minute == minute_key or not cron_matches(job.cron, dt):
                    continue
                try:
                    self.bus.ingress.enqueue(
                        kind="cron.fired",
                        thread_id=job.thread_id,
                        content=f"[Scheduled ({job.id})] {job.prompt}",
                        metadata={
                            "job_id": job.id,
                            "cron": job.cron,
                            "prompt": job.prompt,
                            "recurring": job.recurring,
                        },
                    )
                except OSError as exc:
                    logger.warning("Could not persist Cron job %s for %s: %s", job.id, minute_key, exc)
                    continue
                job.last_fired_minute = minute_key
                if not job.recurring:
                    job.pending_delivery = True
                durable_changed = durable_changed or job.durable
                fired.append(job)
            if durable_changed:
                try:
                    self._save_durable_jobs(self._jobs)
                except OSError as exc:
                    logger.warning("Could not persist Cron firing state for %s: %s", minute_key, exc)
        for job in fired:
            self.bus.events.publish(
                "cron.fired", {"job_id": job.id, "prompt": job.prompt, "recurring": job.recurring},
                source="cron", thread_id=job.thread_id,
            )
        return fired

    async def _loop(self, poll_seconds: float = 1.0) -> None:
        while self._running:
            self.tick()
            await asyncio.sleep(poll_seconds)

    def _thread_loop(self, poll_seconds: float = 1.0) -> None:
        while self._running and not self._stop_event.is_set():
            self.tick()
            if self._stop_event.wait(poll_seconds):
                break

    def start(self, poll_seconds: float = 1.0) -> None:
        if self._running:
            return
        self._running = True
        self._stop_event.clear()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._thread = threading.Thread(
                target=self._thread_loop,
                args=(poll_seconds,),
                name="astraops-cron-ticker",
                daemon=True,
            )
            self._thread.start()
            return
        self._task = loop.create_task(self._loop(poll_seconds))

    async def stop(self) -> None:
        self._running = False
        self._stop_event.set()
        task, self._task = self._task, None
        thread, self._thread = self._thread, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if thread is not None and thread.is_alive():
            await asyncio.to_thread(thread.join, 2.0)
