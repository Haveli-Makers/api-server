import asyncio
import io
import logging
import os
import random
import re
import smtplib
import socket
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any, Callable, Iterable, List, Optional, Sequence, Tuple

from config import EmailSettings

logger = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
MAX_RECIPIENTS = 20
# Base64 grows attachments by ~4/3; most providers reject messages around 20-25 MB.
MAX_ENCODED_ATTACHMENT_BYTES = 18 * 1024 * 1024
# Above this a file isn't even read for zipping; the email points to it on the server instead.
MAX_FILE_BYTES_TO_ZIP = 300 * 1024 * 1024
MAX_ATTACHMENTS = 3
SEND_ATTEMPTS = 3
TOP_ROWS_IN_BODY = 10

NOT_CONFIGURED_MESSAGE = (
    "Email isn't configured on the API server: set SMTP_HOST, SMTP_USERNAME and SMTP_PASSWORD "
    "(and optionally SMTP_PORT, SMTP_USE_TLS, SMTP_FROM_EMAIL) in its environment."
)


def validate_recipients(values: Optional[Iterable[str]]) -> List[str]:
    """Normalise a list of addresses (comma/semicolon/space separated items allowed); raise ValueError if any is invalid."""
    recipients: List[str] = []
    for value in values or []:
        for item in re.split(r"[,;\s]+", str(value).strip()):
            item = item.strip()
            if item and item.lower() not in (r.lower() for r in recipients):
                recipients.append(item)
    invalid = [r for r in recipients if not EMAIL_RE.match(r)]
    if invalid:
        raise ValueError(f"Invalid email address(es): {', '.join(invalid)}")
    if len(recipients) > MAX_RECIPIENTS:
        raise ValueError(f"At most {MAX_RECIPIENTS} email recipients are allowed")
    return recipients


@dataclass
class Attachment:
    filename: str
    content: bytes
    subtype: str
    source: Path


def _artifact_roots() -> List[Path]:
    roots = [Path.cwd()]
    extra = os.environ.get("SCRIPT_ARTIFACT_DIRS", "")
    roots.extend(Path(p) for p in extra.split(os.pathsep) if p.strip())
    return [r.resolve() for r in roots]


def _is_allowed_artifact(path: Path) -> bool:
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    if not resolved.is_file():
        return False
    return any(resolved == root or root in resolved.parents for root in _artifact_roots())


def collect_artifact_paths(result: Any) -> List[str]:
    """Output files a script reported: result["artifacts"] (list of paths), else result["summary"]["csv_path"]."""
    if not isinstance(result, dict):
        return []
    paths: List[str] = []
    artifacts = result.get("artifacts")
    if isinstance(artifacts, list):
        paths.extend(str(p) for p in artifacts if isinstance(p, str) and p)
    summary = result.get("summary")
    if not paths and isinstance(summary, dict) and isinstance(summary.get("csv_path"), str):
        paths.append(summary["csv_path"])
    return paths[:MAX_ATTACHMENTS]


def deletes_artifacts_after_email(result: Any) -> bool:
    """Whether the script marked its output files as only needed for the email."""
    return isinstance(result, dict) and result.get("delete_artifacts_after_email") is True


def _subtype_for(path: Path) -> str:
    return {
        ".csv": "csv",
        ".json": "json",
        ".xlsx": "vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".zip": "zip",
    }.get(path.suffix.lower(), "octet-stream")


def build_attachments(paths: Sequence[str]) -> Tuple[List[Attachment], List[str]]:
    """
    Load output files for attaching. Files too large to send are zipped; if still too large (or not
    readable/allowed) they are skipped with a note for the email body. Blocking: run in a thread.
    """
    attachments: List[Attachment] = []
    notes: List[str] = []
    budget = MAX_ENCODED_ATTACHMENT_BYTES
    for raw in paths:
        path = Path(raw)
        if not _is_allowed_artifact(path):
            notes.append(f"{path.name}: not attached (file missing or outside the allowed output folders)")
            continue
        size = path.stat().st_size
        if size * 4 // 3 + 1 <= budget:
            attachments.append(Attachment(path.name, path.read_bytes(), _subtype_for(path), path))
            budget -= size * 4 // 3 + 1
            continue
        if size <= MAX_FILE_BYTES_TO_ZIP:
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
                archive.write(path, arcname=path.name)
            zipped = buffer.getvalue()
            if len(zipped) * 4 // 3 + 1 <= budget:
                attachments.append(Attachment(path.name + ".zip", zipped, "zip", path))
                budget -= len(zipped) * 4 // 3 + 1
                notes.append(f"{path.name} was zipped to fit the email size limit")
                continue
        notes.append(f"{path.name} ({size / 1024 / 1024:.1f} MB) is too large to email; it is on the server at {path}")
    return attachments, notes


def _is_transient(exc: BaseException) -> bool:
    if isinstance(exc, (smtplib.SMTPAuthenticationError, smtplib.SMTPRecipientsRefused)):
        return False
    if isinstance(exc, smtplib.SMTPResponseException):
        return 400 <= exc.smtp_code < 500
    return isinstance(exc, (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, socket.timeout,
                            TimeoutError, ConnectionError))


class EmailService:
    def __init__(self, settings: EmailSettings, sender: Optional[Callable[[MIMEMultipart, List[str]], None]] = None):
        """:param sender: replaces the SMTP send (tests)."""
        self._settings = settings
        self._sender = sender or self._smtp_send

    @property
    def configured(self) -> bool:
        return self._settings.configured

    def _from_address(self) -> str:
        return self._settings.from_email or self._settings.username

    def _smtp_send(self, message: MIMEMultipart, recipients: List[str]):
        s = self._settings
        smtp_class = smtplib.SMTP_SSL if s.use_tls and s.port == 465 else smtplib.SMTP
        with smtp_class(s.host, s.port, timeout=s.timeout) as server:
            if s.use_tls and smtp_class is smtplib.SMTP:
                server.starttls()
            server.login(s.username, s.password)
            server.sendmail(self._from_address(), recipients, message.as_string())

    def _build_message(self, recipients: List[str], subject: str, body: str,
                       attachments: List[Attachment]) -> MIMEMultipart:
        message = MIMEMultipart()
        message["From"] = self._from_address()
        message["To"] = ", ".join(recipients)
        message["Subject"] = subject
        message["Date"] = formatdate(localtime=True)
        message["Message-ID"] = make_msgid()
        message.attach(MIMEText(body, "plain", "utf-8"))
        for attachment in attachments:
            part = MIMEApplication(attachment.content, _subtype=attachment.subtype)
            part.add_header("Content-Disposition", "attachment", filename=attachment.filename)
            message.attach(part)
        return message

    def _send_with_retries(self, recipients: List[str], subject: str, body: str,
                           attachments: List[Attachment]):
        message = self._build_message(recipients, subject, body, attachments)
        for attempt in range(1, SEND_ATTEMPTS + 1):
            try:
                self._sender(message, recipients)
                return
            except Exception as exc:
                if attempt >= SEND_ATTEMPTS or not _is_transient(exc):
                    raise
                delay = 2 ** attempt + random.uniform(0, 1)
                logger.warning("Email send attempt %s failed (%s); retrying in %.0fs", attempt, exc, delay)
                time.sleep(delay)  # runs in a worker thread, not on the event loop

    async def send(self, recipients: List[str], subject: str, body: str,
                   attachment_paths: Sequence[str] = (), delete_after_send: bool = False) -> str:
        """
        Send an email; returns a status string ("sent to ...", "failed: ...", "skipped: ...").

        :param delete_after_send: delete the attached files once the email is sent. Files that could
            not be attached, or whose email failed, are kept.
        """
        if not recipients:
            return "skipped: no recipients"
        if not self.configured:
            return "skipped: " + NOT_CONFIGURED_MESSAGE

        def _work() -> str:
            attachments, notes = build_attachments(attachment_paths)
            full_body = body + ("\n\nAttachments:\n" + "\n".join(f"- {n}" for n in notes) if notes else "")
            self._send_with_retries(recipients, subject, full_body, attachments)
            if delete_after_send:
                for attachment in attachments:
                    try:
                        attachment.source.unlink(missing_ok=True)
                    except OSError as exc:
                        logger.warning("Could not delete emailed file %s: %s", attachment.source, exc)
            return f"sent to {', '.join(recipients)}"

        try:
            status = await asyncio.to_thread(_work)
            logger.info("Script notification email %s", status)
            return status
        except Exception as exc:
            logger.warning("Script notification email to %s failed: %s", recipients, exc)
            return f"failed: {type(exc).__name__}: {str(exc)[:300]}"


# ------------------------------------------------------------------------------------- script runs

def _fmt_number(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:,.4f}".rstrip("0").rstrip(".")
    if value is None:
        return "-"
    return str(value)


def _fmt_time(value: Any) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S %Z").strip()
    return str(value) if value else "-"


def compose_script_run_email(script_name: str, status: str, source: str, started_at: Any, completed_at: Any,
                             error: Optional[str], result: Any) -> Tuple[str, str]:
    """Subject and plain-text body for a finished script run."""
    label = script_name.replace("_", " ")
    outcome = {"success": "completed", "failed": "failed", "timeout": "timed out",
               "cancelled": "was cancelled"}.get(status, status)
    summary = result.get("summary") if isinstance(result, dict) and isinstance(result.get("summary"), dict) else {}
    months = summary.get("months")
    subject = f"[Scripts] {label} {outcome}" + (f" - {months}" if months else "")

    lines = [
        f"Script: {label}",
        f"Run: {source}",
        f"Status: {outcome}",
        f"Started: {_fmt_time(started_at)}",
        f"Finished: {_fmt_time(completed_at)}",
    ]
    if isinstance(started_at, datetime) and isinstance(completed_at, datetime):
        lines.append(f"Duration: {int((completed_at - started_at).total_seconds())}s")
    if error:
        lines += ["", "Error:", error]

    if summary:
        lines += ["", "Summary:"]
        lines += [f"- {key.replace('_', ' ')}: {_fmt_number(value)}" for key, value in summary.items()
                  if key != "csv_path" and value not in (None, "")]
    warnings = result.get("warnings") if isinstance(result, dict) else None
    if isinstance(warnings, list) and warnings:
        lines += ["", "Warnings:"] + [f"- {w}" for w in warnings]
    rows = result.get("rows") if isinstance(result, dict) else None
    if isinstance(rows, list) and rows and isinstance(rows[0], dict):
        shown = rows[:TOP_ROWS_IN_BODY]
        columns = list(shown[0].keys())
        lines += ["", f"First {len(shown)} of {len(rows)} rows (all rows are in the attachment):",
                  " | ".join(columns)]
        lines += [" | ".join(_fmt_number(row.get(c)) for c in columns) for row in shown]
    if status == "success" and not collect_artifact_paths(result):
        lines += ["", "This script produced no output file to attach."]
    return subject, "\n".join(lines)
