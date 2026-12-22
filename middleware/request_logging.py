import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Optional
from urllib.parse import parse_qsl, urlencode

from sqlalchemy import delete
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from database.models import ApiRequestLog

logger = logging.getLogger(__name__)

MAX_BODY_CHARS = 8000
MAX_CAPTURE_BYTES = 1024 * 1024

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
    """Asynchronously writes API request audit logs to the database in batches."""
    def __init__(
        self,
        db_manager,
        max_queue_size: int = 10_000,
        batch_size: int = 200,
        retention_days: int = 30,
        purge_interval_s: float = 3600.0,
    ):
        self._db_manager = db_manager
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=max_queue_size)
        self._batch_size = batch_size
        self._retention_days = retention_days
        self._purge_interval_s = purge_interval_s
        self._worker: Optional[asyncio.Task] = None
        self._purger: Optional[asyncio.Task] = None
        self._dropped = 0

    def start(self) -> None:
        if self._worker is None:
            self._worker = asyncio.create_task(self._run(), name="audit-log-writer")
        if self._purger is None and self._retention_days > 0:
            self._purger = asyncio.create_task(self._purge_loop(), name="audit-log-purger")

    def enqueue(self, row: dict) -> None:
        try:
            self._queue.put_nowait(row)
        except asyncio.QueueFull:
            self._dropped += 1
            if self._dropped == 1 or self._dropped % 1000 == 0:
                logger.warning("Audit log queue full; %d rows dropped so far", self._dropped)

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
            logger.warning("Audit log flush timed out; %d rows lost", self._queue.qsize())
        self._worker.cancel()
        await asyncio.gather(self._worker, return_exceptions=True)
        self._worker = None

    async def _run(self) -> None:
        while True:
            batch = [await self._queue.get()]
            while len(batch) < self._batch_size and not self._queue.empty():
                batch.append(self._queue.get_nowait())
            try:
                async with self._db_manager.get_session_context() as session:
                    session.add_all([ApiRequestLog(**row) for row in batch])
            except Exception:
                logger.exception("Failed to write %d API request audit rows", len(batch))
            finally:
                for _ in batch:
                    self._queue.task_done()

    async def _purge_loop(self) -> None:
        while True:
            try:
                cutoff = datetime.now(timezone.utc) - timedelta(days=self._retention_days)
                async with self._db_manager.get_session_context() as session:
                    result = await session.execute(
                        delete(ApiRequestLog).where(ApiRequestLog.timestamp < cutoff)
                    )
                if result.rowcount:
                    logger.info("Purged %d audit rows older than %d days",
                                result.rowcount, self._retention_days)
            except Exception:
                logger.exception("Failed to purge old API request audit rows")
            await asyncio.sleep(self._purge_interval_s)


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.url.path in EXCLUDED_PATHS or not self._should_log(request):
            return await call_next(request)

        start = time.monotonic()
        capture_bodies = not request.url.path.startswith(SENSITIVE_PATH_PREFIXES)
        request_body = await request.body() if capture_bodies else b""

        try:
            response = await call_next(request)
        except Exception as exc:
            if self._auth_user(request) is not None:
                self._enqueue(
                    request,
                    status_code=500,
                    duration_ms=(time.monotonic() - start) * 1000,
                    request_body=request_body,
                    response_body=None,
                    error_message=str(exc),
                )
            raise

        duration_ms = (time.monotonic() - start) * 1000

        if self._auth_user(request) is None:
            return response

        if not capture_bodies:
            self._enqueue(request, response.status_code, duration_ms, b"", None, None)
            return response

        if not _is_json(response.headers.get("content-type")):
            placeholder = f"<{response.headers.get('content-type', 'unknown')} body not logged>"
            self._enqueue(request, response.status_code, duration_ms,
                          request_body, placeholder, None)
            return response

        response.body_iterator = self._tee(
            response.body_iterator, request, response.status_code, duration_ms, request_body,
        )
        return response

    async def _tee(
        self,
        body_iterator: AsyncIterator[bytes],
        request: Request,
        status_code: int,
        duration_ms: float,
        request_body: bytes,
    ) -> AsyncIterator[bytes]:
        captured = bytearray()
        total = 0
        try:
            async for chunk in body_iterator:
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8")
                total += len(chunk)
                if total <= MAX_CAPTURE_BYTES:
                    captured.extend(chunk)
                yield chunk
        finally:
            self._enqueue(request, status_code, duration_ms, request_body,
                          _format_body(bytes(captured), total), None)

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
            "method": request.method,
            "path": request.url.path,
            "status_code": status_code,
            "duration_ms": duration_ms,
            "user_email": self._auth_user(request),
            "client_ip": request.client.host if request.client else None,
            "query_params": _redact_query(request),
            "request_body": _format_body(request_body),
            "response_body": response_body,
            "error_message": error_message,
        })
