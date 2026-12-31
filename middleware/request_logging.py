import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Optional
from urllib.parse import parse_qsl, urlencode

from sqlalchemy import delete, select
from sqlalchemy.exc import DataError, IntegrityError
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from database.models import ApiRequestLog

logger = logging.getLogger(__name__)

MAX_BODY_CHARS = 8000
MAX_CAPTURE_BYTES = 1024 * 1024
MAX_ERROR_CHARS = 2000

EXCLUDED_PATHS = {"/", "/docs", "/openapi.json", "/redoc", "/favicon.ico"}

LOGGED_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

AUDIT_LOG_HEADER = "x-audit-log"

AUTH_USER_STATE_KEY = "audit_user"

USER_EMAIL_HEADER = "x-user-email"
_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
MAX_EMAIL_LENGTH = 254


def resolve_audit_user(request: Request, basic_username: str) -> str:
    """Resolve the email of the authenticated user for audit logging. """
    email = (request.headers.get(USER_EMAIL_HEADER) or "").strip()
    if len(email) <= MAX_EMAIL_LENGTH and _EMAIL_RE.fullmatch(email):
        return email.lower()
    return basic_username

SENSITIVE_PATH_PREFIXES = (
    "/accounts/add-credential",
    "/accounts/gateway/add-wallet",
    "/gateway/wallets",
)

REDACT_KEY_PARTS = (
    "secret", "key", "passphrase", "password", "passwd", "token",
    "mnemonic", "seed", "authorization", "credential", "signature", "cookie",
)

REDACTED = "***"

_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)([\w-]*(?:" + "|".join(REDACT_KEY_PARTS) + r")[\w-]*[\"']?\s*[=:]\s*)"
    r"(?:(?:bearer|basic)\s+)?(?:\"[^\"]*\"|'[^']*'|[^\s&,;)}\]]+)"
)


def _is_sensitive_key(key: Any) -> bool:
    normalized = str(key).lower().replace("_", "").replace("-", "")
    return any(part in normalized for part in REDACT_KEY_PARTS)


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: (REDACTED if _is_sensitive_key(k) else _redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


def _redact_query(request: Request) -> Optional[str]:
    if not request.query_params:
        return None
    pairs = [
        (k, REDACTED if _is_sensitive_key(k) else v)
        for k, v in parse_qsl(request.url.query, keep_blank_values=True)
    ]
    return urlencode(pairs)


def _redact_error(exc: BaseException) -> str:
    """Exception type and message, with secret-looking values masked and capped."""
    text = _SECRET_ASSIGNMENT_RE.sub(lambda m: m.group(1) + REDACTED, f"{type(exc).__name__}: {exc}")
    if len(text) > MAX_ERROR_CHARS:
        text = text[:MAX_ERROR_CHARS] + "...<truncated>"
    return text


def _format_body(raw: bytes, total_size: Optional[int] = None) -> Optional[str]:
    size = total_size if total_size is not None else len(raw)
    if size == 0:
        return None
    if size > MAX_CAPTURE_BYTES:
        return f"<{size} bytes, too large to log>"
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return f"<non-JSON body, {size} bytes>"

    if isinstance(parsed, list):
        parts, length = [], 2
        for item in parsed:
            part = json.dumps(_redact(item))
            parts.append(part)
            length += len(part) + 2
            if length > MAX_BODY_CHARS:
                break
        text = "[" + ", ".join(parts) + "]"
        complete = len(parts) == len(parsed)
        summary = f"list of {len(parsed)} items"
    else:
        text = json.dumps(_redact(parsed))
        complete = True
        summary = f"object with {len(parsed)} keys" if isinstance(parsed, dict) else type(parsed).__name__

    if not complete or len(text) > MAX_BODY_CHARS:
        text = text[:MAX_BODY_CHARS] + f"...<truncated: {summary}, {size} bytes>"
    return text


def _is_json(content_type: Optional[str]) -> bool:
    if not content_type:
        return False
    media_type = content_type.split(";", 1)[0].strip().lower()
    return media_type == "application/json" or media_type.endswith("+json")


class AuditLogWriter:
    """Asynchronously writes API request audit logs to the database in batches.

    Best effort: failed inserts are retried with backoff. Rows are dropped only
    when the queue is full, retries run out, or shutdown times out; every drop
    is counted in stats() (GET /audit-log/stats) and logged at ERROR.
    """

    def __init__(
        self,
        db_manager,
        max_queue_size: int = 10_000,
        batch_size: int = 200,
        retention_days: int = 30,
        purge_interval_s: float = 3600.0,
        purge_batch_size: int = 5000,
        retry_delays_s: tuple = (0.5, 2.0, 5.0),
    ):
        self._db_manager = db_manager
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=max_queue_size)
        self._batch_size = batch_size
        self._retention_days = retention_days
        self._purge_interval_s = purge_interval_s
        self._purge_batch_size = purge_batch_size
        self._retry_delays_s = retry_delays_s
        self._worker: Optional[asyncio.Task] = None
        self._purger: Optional[asyncio.Task] = None
        self._in_flight = 0
        self._written = 0
        self._dropped = {"queue_full": 0, "write_failed": 0, "shutdown": 0}
        self._last_drop_at: Optional[datetime] = None
        self._last_error: Optional[str] = None

    def start(self) -> None:
        if self._worker is None:
            self._worker = asyncio.create_task(self._run(), name="audit-log-writer")
        if self._purger is None and self._retention_days > 0:
            self._purger = asyncio.create_task(self._purge_loop(), name="audit-log-purger")

    def stats(self) -> dict:
        return {
            "queued": self._queue.qsize(),
            "written": self._written,
            "dropped": dict(self._dropped),
            "dropped_total": sum(self._dropped.values()),
            "last_drop_at": self._last_drop_at.isoformat() if self._last_drop_at else None,
            "last_error": self._last_error,
        }

    def enqueue(self, row: dict) -> None:
        try:
            self._queue.put_nowait(row)
        except asyncio.QueueFull:
            self._count_dropped("queue_full", 1)

    def _count_dropped(self, reason: str, count: int) -> None:
        if count <= 0:
            return
        before = self._dropped[reason]
        self._dropped[reason] += count
        self._last_drop_at = datetime.now(timezone.utc)
        if reason != "queue_full" or before == 0 or before // 1000 != self._dropped[reason] // 1000:
            logger.error("Audit log dropped %d row(s) (%s); %d %s drops so far",
                         count, reason, self._dropped[reason], reason)

    async def stop(self, timeout: float = 10.0) -> None:
        """Write everything still queued, then stop. Call before db_manager.close()."""
        if self._purger is not None:
            self._purger.cancel()
            await asyncio.gather(self._purger, return_exceptions=True)
            self._purger = None
        if self._worker is None:
            return
        try:
            await asyncio.wait_for(self._queue.join(), timeout=timeout)
        except asyncio.TimeoutError:
            self._count_dropped("shutdown", self._queue.qsize() + self._in_flight)
        self._worker.cancel()
        await asyncio.gather(self._worker, return_exceptions=True)
        self._worker = None

    async def _run(self) -> None:
        while True:
            batch = [await self._queue.get()]
            while len(batch) < self._batch_size and not self._queue.empty():
                batch.append(self._queue.get_nowait())
            self._in_flight = len(batch)
            try:
                await self._write_batch(batch)
            finally:
                self._in_flight = 0
                for _ in batch:
                    self._queue.task_done()

    async def _insert(self, rows: list) -> None:
        async with self._db_manager.get_session_context() as session:
            session.add_all([ApiRequestLog(**row) for row in rows])

    async def _write_batch(self, batch: list) -> None:
        error: Optional[Exception] = None
        for attempt, delay in enumerate((0.0, *self._retry_delays_s)):
            if delay:
                await asyncio.sleep(delay)
            try:
                await self._insert(batch)
                self._written += len(batch)
                return
            except (DataError, IntegrityError) as exc:
                error = exc 
                break
            except Exception as exc:
                error = exc
                logger.warning("Audit log write failed (attempt %d), retrying: %s", attempt + 1, exc)
        self._last_error = f"{type(error).__name__}: {error}"[:500]

        if isinstance(error, (DataError, IntegrityError)) and len(batch) > 1:
            failed = 0
            for row in batch:
                try:
                    await self._insert([row])
                    self._written += 1
                except Exception:
                    failed += 1
            self._count_dropped("write_failed", failed)
        else:
            self._count_dropped("write_failed", len(batch))
        logger.error("Audit log write failed: %s", self._last_error)

    async def _purge_loop(self) -> None:
        while True:
            try:
                purged = await self._purge_once()
                if purged:
                    logger.info("Purged %d audit rows older than %d days", purged, self._retention_days)
            except Exception:
                logger.exception("Failed to purge old API request audit rows")
            await asyncio.sleep(self._purge_interval_s)

    async def _purge_once(self) -> int:
        """Delete expired rows in batches, so no single DELETE runs long."""
        cutoff = datetime.now(timezone.utc) - timedelta(days=self._retention_days)
        total = 0
        while True:
            expired_ids = (
                select(ApiRequestLog.id)
                .where(ApiRequestLog.timestamp < cutoff)
                .limit(self._purge_batch_size)
            )
            async with self._db_manager.get_session_context() as session:
                result = await session.execute(
                    delete(ApiRequestLog)
                    .where(ApiRequestLog.id.in_(expired_ids))
                    .execution_options(synchronize_session=False)
                )
            deleted = result.rowcount or 0
            total += deleted
            if deleted < self._purge_batch_size:
                return total
            await asyncio.sleep(0) 


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.url.path in EXCLUDED_PATHS or not self._should_log(request):
            return await call_next(request)

        started_at = datetime.now(timezone.utc)
        start = time.monotonic()
        capture_bodies = not request.url.path.startswith(SENSITIVE_PATH_PREFIXES)
        request_body = await request.body() if capture_bodies else b""

        try:
            response = await call_next(request)
        except Exception as exc:
            if self._auth_user(request) is not None:
                self._enqueue(
                    request, started_at,
                    status_code=500,
                    duration_ms=(time.monotonic() - start) * 1000,
                    request_body=request_body,
                    response_body=None,
                    error_message=_redact_error(exc),
                )
            raise

        if self._auth_user(request) is None:
            return response

        capture_response = capture_bodies and _is_json(response.headers.get("content-type"))
        placeholder = None
        if capture_bodies and not capture_response:
            placeholder = f"<{response.headers.get('content-type', 'unknown')} body not logged>"

        response.body_iterator = self._tee(
            response.body_iterator, request, started_at, start, response.status_code,
            request_body, capture_response, placeholder,
        )
        return response

    async def _tee(
        self,
        body_iterator: AsyncIterator[bytes],
        request: Request,
        started_at: datetime,
        start: float,
        status_code: int,
        request_body: bytes,
        capture: bool,
        placeholder: Optional[str],
    ) -> AsyncIterator[bytes]:
        captured = bytearray()
        total = 0
        try:
            async for chunk in body_iterator:
                if capture:
                    if isinstance(chunk, str):
                        chunk = chunk.encode("utf-8")
                    total += len(chunk)
                    if total <= MAX_CAPTURE_BYTES:
                        captured.extend(chunk)
                yield chunk
        finally:
            response_body = _format_body(bytes(captured), total) if capture else placeholder
            self._enqueue(request, started_at, status_code, (time.monotonic() - start) * 1000,
                          request_body, response_body, None)

    @staticmethod
    def _should_log(request: Request) -> bool:
        if request.method in LOGGED_METHODS:
            return True
        return request.method == "GET" and request.headers.get(AUDIT_LOG_HEADER) == "1"

    @staticmethod
    def _auth_user(request: Request) -> Optional[str]:
        return getattr(request.state, AUTH_USER_STATE_KEY, None)

    def _enqueue(
        self,
        request: Request,
        started_at: datetime,
        status_code: int,
        duration_ms: float,
        request_body: bytes,
        response_body: Optional[str],
        error_message: Optional[str],
    ) -> None:
        writer: Optional[AuditLogWriter] = getattr(request.app.state, "audit_log_writer", None)
        if writer is None:
            return  # e.g. a request that raced app startup

        writer.enqueue({
            "timestamp": started_at,
            "method": request.method,
            "path": request.url.path,
            "status_code": status_code,
            "duration_ms": duration_ms,
            "user_email": self._auth_user(request),
            "query_params": _redact_query(request),
            "request_body": _format_body(request_body),
            "response_body": response_body,
            "error_message": error_message,
        })
