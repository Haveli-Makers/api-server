import asyncio
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, AsyncContextManager, Awaitable, Callable, Dict, List, Optional

from fastapi.encoders import jsonable_encoder

from models.scripts import ScriptJob

logger = logging.getLogger(__name__)

JOB_ID_RE = re.compile(r"^[a-f0-9]{32}$")
ACTIVE_STATUSES = ("queued", "running")
MAX_ACTIVE_JOBS = max(1, int(os.environ.get("SCRIPT_MAX_ACTIVE_JOBS", "20")))
KEEP_JOB_FILES = max(10, int(os.environ.get("SCRIPT_KEEP_JOB_FILES", "200")))
KEEP_FINISHED_IN_MEMORY = 50
SHUTDOWN_GRACE_SECONDS = 10
NOT_SENT_RUN_UNSUCCESSFUL = "not sent: the run didn't succeed"


class JobLimitError(Exception):
    """Too many jobs are queued or running."""


class JobNotFoundError(KeyError):
    pass


class JobFinishedError(ValueError):
    pass


@dataclass
class PreparedScriptRun:
    """A validated, instantiated script ready to run, plus how it must be run."""

    script_name: str
    config: Dict[str, Any]
    run: Callable[[Callable[[], bool]], Awaitable[Any]]
    timeout_seconds: int
    heavy: bool


def _utc_now() -> datetime:
    return datetime.now(UTC)


def write_text_atomic(path: Path, text: str):
    """Write via a unique temp file + replace, so readers never see a partial file."""
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        tmp.unlink(missing_ok=True)


def read_text_retry(path: Path) -> str:
    """read_text that tolerates a read colliding with write_text_atomic's replace on Windows."""
    for attempt in range(5):
        try:
            return path.read_text(encoding="utf-8")
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))
    raise AssertionError("unreachable")


def _short(exc: BaseException, limit: int = 500) -> str:
    text = str(exc).strip() or type(exc).__name__
    return text if len(text) <= limit else text[:limit - 1] + "…"


class ScriptJobManager:
    def __init__(
        self,
        storage_path: Path,
        prepare: Callable[[str, Dict[str, Any]], PreparedScriptRun],
        run_slot: Callable[[bool], AsyncContextManager[None]],
        run_io: Callable[..., Awaitable[Any]],
        notify: Optional[Callable[[ScriptJob, Any], Awaitable[str]]] = None,
    ):
        """
        :param prepare: validates the config and instantiates the script; raises FileNotFoundError,
            pydantic.ValidationError, ValueError or KeyError for bad requests.
        :param run_slot: async context manager factory that limits concurrent heavy runs.
        :param run_io: runs a blocking function off the event loop.
        :param notify: sends the result email for a finished job; returns a status string, never raises.
        """
        self._path = Path(storage_path)
        self._prepare = prepare
        self._run_slot = run_slot
        self._run_io = run_io
        self._notify = notify
        self._jobs: Dict[str, ScriptJob] = {}
        self._dedupe_keys: Dict[str, str] = {}
        self._tasks: Dict[str, asyncio.Task] = {}
        self._cancel_reasons: Dict[str, str] = {}
        self._save_locks: Dict[str, asyncio.Lock] = {}
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ lifecycle

    async def start(self):
        await self._run_io(self._mark_interrupted_sync)

    async def stop(self):
        tasks = list(self._tasks.items())
        for job_id, task in tasks:
            self._cancel_reasons[job_id] = "Cancelled: the API server shut down while this job was running"
            task.cancel()
        if tasks:
            await asyncio.wait([task for _, task in tasks], timeout=SHUTDOWN_GRACE_SECONDS)

    # ------------------------------------------------------------------ public API

    async def submit(self, script_name: str, config: Dict[str, Any],
                     notify_emails: Optional[List[str]] = None) -> ScriptJob:
        """:param notify_emails: already-validated recipients of the result email."""
        notify_emails = list(notify_emails or [])
        prepared = self._prepare(script_name, config)
        dedupe_key = json.dumps([prepared.script_name, prepared.config], sort_keys=True, default=str)

        async with self._lock:
            for job_id, key in self._dedupe_keys.items():
                existing = self._jobs.get(job_id)
                if key == dedupe_key and existing is not None and existing.status in ACTIVE_STATUSES:
                    known = {e.lower() for e in existing.notify_emails}
                    added = [e for e in notify_emails if e.lower() not in known]
                    if added:
                        existing.notify_emails = existing.notify_emails + added
                        existing.email_status = existing.email_status or "pending"
                        await self._save(existing)
                    return existing.model_copy(update={"deduplicated": True})

            active = sum(1 for job in self._jobs.values() if job.status in ACTIVE_STATUSES)
            if active >= MAX_ACTIVE_JOBS:
                raise JobLimitError(
                    f"{active} script jobs are already queued or running (limit {MAX_ACTIVE_JOBS}). "
                    f"Wait for some to finish or cancel them."
                )

            job = ScriptJob(
                job_id=uuid.uuid4().hex,
                script_name=prepared.script_name,
                config=prepared.config,
                status="queued",
                created_at=_utc_now(),
                timeout_seconds=prepared.timeout_seconds,
                heavy=prepared.heavy,
                notify_emails=notify_emails,
                email_status="pending" if notify_emails else None,
            )
            self._jobs[job.job_id] = job
            self._dedupe_keys[job.job_id] = dedupe_key
            await self._save(job)
            self._tasks[job.job_id] = asyncio.create_task(self._execute(job, prepared))
        logger.info("Script job %s queued: %s (heavy=%s, timeout=%ss)",
                    job.job_id, job.script_name, job.heavy, job.timeout_seconds)
        return job

    async def get(self, job_id: str, include_result: bool = True) -> ScriptJob:
        self._validate_id(job_id)
        job = self._jobs.get(job_id)
        if job is None:
            job = await self._run_io(self._load_meta_sync, job_id)
            if job is None:
                raise JobNotFoundError(job_id)
        if include_result and job.status == "success":
            result = await self._run_io(self._load_result_sync, job_id)
            job = job.model_copy(update={"result": result})
        return job

    async def list(self, limit: int = 20) -> List[ScriptJob]:
        on_disk = await self._run_io(self._list_meta_sync, limit)
        merged: Dict[str, ScriptJob] = {job.job_id: job for job in on_disk}
        merged.update({job_id: job for job_id, job in self._jobs.items()})  # in-memory state is newest
        jobs = sorted(merged.values(), key=lambda j: j.created_at, reverse=True)
        return jobs[:limit]

    async def cancel(self, job_id: str) -> ScriptJob:
        self._validate_id(job_id)
        task = self._tasks.get(job_id)
        current = self._jobs.get(job_id)
        if task is None or task.done() or current is None or current.status not in ACTIVE_STATUSES:
            job = await self.get(job_id, include_result=False)
            raise JobFinishedError(f"Job {job_id} already finished with status '{job.status}'")
        self._cancel_reasons[job_id] = "Cancelled by user"
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=SHUTDOWN_GRACE_SECONDS)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass
        return await self.get(job_id, include_result=False)

    # ------------------------------------------------------------------ execution

    async def _execute(self, job: ScriptJob, prepared: PreparedScriptRun):
        result: Any = None
        try:
            async with self._run_slot(prepared.heavy):
                job.status = "running"
                job.started_at = _utc_now()
                await self._save(job)
                result = await asyncio.wait_for(
                    prepared.run(lambda: bool(job.notify_emails)),
                    timeout=prepared.timeout_seconds,
                )
            result = jsonable_encoder(result)
            job.status = "success"
        except asyncio.CancelledError:
            job.status = "cancelled"
            job.error = self._cancel_reasons.pop(job.job_id, "Cancelled")
        except asyncio.TimeoutError:
            job.status = "timeout"
            job.error = (f"The run exceeded its {prepared.timeout_seconds}s limit and was stopped. "
                         f"Narrow the selection and run it again.")
        except ValueError as exc:
            job.status = "failed"
            job.error = _short(exc)
        except Exception as exc:
            logger.exception("Script job %s (%s) failed", job.job_id, job.script_name)
            job.status = "failed"
            job.error = f"{type(exc).__name__}: {_short(exc)}"
        finally:
            job.completed_at = _utc_now()
            send_email = job.status == "success" and bool(job.notify_emails) and self._notify is not None
            if job.notify_emails and job.status != "success":
                job.email_status = NOT_SENT_RUN_UNSUCCESSFUL
            self._dedupe_keys.pop(job.job_id, None)
            try:
                await self._save(job, result if job.status == "success" else None)
            except Exception:
                logger.exception("Could not persist script job %s", job.job_id)
            logger.info("Script job %s finished: %s", job.job_id, job.status)
            if send_email:
                await self._send_notification(job, result)
            self._tasks.pop(job.job_id, None)
            self._trim_memory()

    async def _send_notification(self, job: ScriptJob, result: Any):
        try:
            job.email_status = "sending"
            await self._save(job)
            job.email_status = await self._notify(job, result)
        except asyncio.CancelledError:
            job.email_status = "not sent: the API server shut down while sending"
            raise
        except Exception as exc:
            logger.exception("Result email for script job %s failed", job.job_id)
            job.email_status = f"failed: {_short(exc, 300)}"
        finally:
            try:
                await self._save(job)
            except Exception:
                logger.exception("Could not persist email status for script job %s", job.job_id)

    def _trim_memory(self):
        finished = [j for j in self._jobs.values() if j.status not in ACTIVE_STATUSES]
        finished.sort(key=lambda j: j.completed_at or j.created_at, reverse=True)
        for stale in finished[KEEP_FINISHED_IN_MEMORY:]:
            self._jobs.pop(stale.job_id, None)
            self._save_locks.pop(stale.job_id, None)

    # ------------------------------------------------------------------ persistence

    @staticmethod
    def _validate_id(job_id: str):
        if not JOB_ID_RE.match(job_id or ""):
            raise JobNotFoundError(job_id)

    def _meta_file(self, job_id: str) -> Path:
        return self._path / f"{job_id}.json"

    def _result_file(self, job_id: str) -> Path:
        return self._path / f"{job_id}.result.json"

    async def _save(self, job: ScriptJob, result: Any = None):
        lock = self._save_locks.setdefault(job.job_id, asyncio.Lock())
        async with lock:
            meta = job.model_dump(mode="json", exclude={"result", "deduplicated"})
            await self._run_io(self._save_sync, job.job_id, meta, result)

    def _save_sync(self, job_id: str, meta: Dict[str, Any], result: Any):
        self._path.mkdir(parents=True, exist_ok=True)
        if result is not None:
            self._write_atomic(self._result_file(job_id), json.dumps(result, default=str))
        self._write_atomic(self._meta_file(job_id), json.dumps(meta))
        if meta.get("status") not in ACTIVE_STATUSES:
            self._prune_sync()

    @staticmethod
    def _write_atomic(path: Path, text: str):
        write_text_atomic(path, text)

    def _meta_files_newest_first(self) -> List[Path]:
        if not self._path.exists():
            return []
        files = [p for p in self._path.glob("*.json") if not p.name.endswith(".result.json")]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return files

    def _prune_sync(self):
        active = set(self._tasks)
        try:
            for stale in self._meta_files_newest_first()[KEEP_JOB_FILES:]:
                job_id = stale.stem
                if job_id in active:
                    continue
                stale.unlink(missing_ok=True)
                self._result_file(job_id).unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Could not prune old script job files: %s", exc)

    @staticmethod
    def _read_text(path: Path) -> str:
        return read_text_retry(path)

    def _load_meta_sync(self, job_id: str) -> Optional[ScriptJob]:
        path = self._meta_file(job_id)
        if not path.exists():
            return None
        try:
            return ScriptJob(**json.loads(self._read_text(path)))
        except Exception as exc:
            logger.warning("Unreadable script job file %s: %s", path, exc)
            return None

    def _load_result_sync(self, job_id: str) -> Any:
        path = self._result_file(job_id)
        if not path.exists():
            return None
        return json.loads(self._read_text(path))

    def _list_meta_sync(self, limit: int) -> List[ScriptJob]:
        jobs = []
        for path in self._meta_files_newest_first()[:limit]:
            job = self._load_meta_sync(path.stem)
            if job is not None:
                jobs.append(job)
        return jobs

    def _mark_interrupted_sync(self):
        self._path.mkdir(parents=True, exist_ok=True)
        for path in self._meta_files_newest_first():
            job = self._load_meta_sync(path.stem)
            if job is None:
                continue
            changed = False
            if job.status in ACTIVE_STATUSES:
                job.status = "failed"
                job.error = "Interrupted: the API server restarted before this job finished. Run it again."
                job.completed_at = _utc_now()
                changed = True
            if job.email_status in ("pending", "sending"):
                job.email_status = "not sent: the API server restarted"
                changed = True
            if changed:
                self._write_atomic(path, json.dumps(job.model_dump(mode="json", exclude={"result", "deduplicated"})))
