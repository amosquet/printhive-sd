"""Outbound email delivery via Cloudflare Email Sending (with SMTP fallback)."""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import smtplib
import ssl
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import parseaddr
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from dotenv import load_dotenv

from .db import get_database_config, open_db

LOG = logging.getLogger(__name__)

_DEFAULT_CF_API_BASE = "https://api.cloudflare.com/client/v4"
_DEFAULT_TIMEOUT_S = 15.0
_MAX_OUTBOX_ATTEMPTS = 10
_MAIL_ATTEMPTS = 3
_IN_FLIGHT_LOCK = threading.Lock()
_IN_FLIGHT_IDS: set[str] = set()


def _utc_iso() -> str:
    return (
        datetime.now(UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _dicts(cursor) -> list[dict[str, Any]]:
    rows = cursor.fetchall()
    if not rows:
        return []
    cols = [col[0] for col in cursor.description]
    return [dict(zip(cols, row, strict=True)) for row in rows]


def _json_load(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


class EmailDeliveryError(RuntimeError):
    """Raised when an outbound email provider rejects or fails delivery."""

    def __init__(self, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.transient = transient


def _cloudflare_config() -> tuple[str, str, str, str | None, str] | None:
    account_id = (os.environ.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    api_token = (os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
    from_addr = (
        os.environ.get("CLOUDFLARE_EMAIL_FROM")
        or os.environ.get("EMAIL_FROM")
        or os.environ.get("SMTP_FROM")
        or ""
    ).strip()
    if not account_id or not api_token or not from_addr:
        return None
    reply_to = (os.environ.get("CLOUDFLARE_EMAIL_REPLY_TO") or "").strip() or None
    api_base = (
        os.environ.get("CLOUDFLARE_API_BASE_URL") or _DEFAULT_CF_API_BASE
    ).strip().rstrip("/")
    return account_id, api_token, from_addr, reply_to, api_base


def _smtp_config() -> tuple[str, str, int, bool, str, str] | None:
    smtp_host = (os.environ.get("SMTP_HOST") or "").strip()
    smtp_from = (
        os.environ.get("SMTP_FROM") or os.environ.get("EMAIL_FROM") or ""
    ).strip()
    if not smtp_host or not smtp_from:
        return None
    secure = os.environ.get("SMTP_SECURE", "true").lower() != "false"
    port = int(os.environ.get("SMTP_PORT") or (465 if secure else 1025))
    username = (os.environ.get("SMTP_USERNAME") or "").strip()
    password = os.environ.get("SMTP_PASSWORD") or ""
    return smtp_host, smtp_from, port, secure, username, password


def email_is_configured() -> bool:
    """Return True when either Cloudflare Email Sending or SMTP is configured."""
    return _cloudflare_config() is not None or _smtp_config() is not None


def _format_cf_address(raw: str) -> str | dict[str, str]:
    name, addr = parseaddr(raw)
    cleaned_addr = addr.strip() or raw.strip()
    cleaned_name = name.strip()
    if cleaned_name:
        return {"address": cleaned_addr, "name": cleaned_name}
    return cleaned_addr


def _send_via_cloudflare(
    *,
    account_id: str,
    api_token: str,
    from_addr: str,
    reply_to: str | None,
    api_base: str,
    to_email: str,
    subject: str,
    text_body: str,
    html_body: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> str | None:
    url = f"{api_base}/accounts/{account_id}/email/sending/send"
    payload: dict[str, Any] = {
        "from": _format_cf_address(from_addr),
        "to": [to_email],
        "subject": subject,
        "text": text_body,
    }
    if html_body:
        payload["html"] = html_body
    if reply_to:
        payload["reply_to"] = _format_cf_address(reply_to)

    client_kwargs: dict[str, Any] = {"timeout": _DEFAULT_TIMEOUT_S}
    if transport is not None:
        client_kwargs["transport"] = transport

    try:
        with httpx.Client(**client_kwargs) as client:
            response = client.post(
                url,
                headers={
                    "Authorization": f"Bearer {api_token}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
    except httpx.HTTPError as exc:
        raise EmailDeliveryError(
            f"Cloudflare Email Sending request failed: {exc}",
            transient=True,
        ) from exc

    body: dict[str, Any] | None = None
    try:
        parsed = response.json()
        if isinstance(parsed, dict):
            body = parsed
    except ValueError:
        body = None

    if response.status_code >= 400 or (body is not None and body.get("success") is False):
        detail = ""
        if body and isinstance(body.get("errors"), list) and body["errors"]:
            messages = [
                str(err.get("message") or err.get("code") or err)
                for err in body["errors"]
                if isinstance(err, dict)
            ]
            detail = "; ".join(m for m in messages if m)
        if not detail:
            detail = response.text.strip()[:300] or f"HTTP {response.status_code}"
        is_transient = response.status_code == 429 or response.status_code >= 500
        raise EmailDeliveryError(
            f"Cloudflare Email Sending error ({response.status_code}): {detail}",
            transient=is_transient,
        )

    result = body.get("result") if body and isinstance(body.get("result"), dict) else {}
    bounces = result.get("permanent_bounces")
    if isinstance(bounces, list) and bounces:
        raise EmailDeliveryError(
            f"Cloudflare Email Sending bounced recipient(s): {', '.join(str(b) for b in bounces)}",
            transient=False,
        )
    message_id = result.get("message_id")
    return str(message_id) if isinstance(message_id, str) and message_id else None


def _send_via_smtp(
    *,
    smtp_host: str,
    smtp_from: str,
    port: int,
    secure: bool,
    username: str,
    password: str,
    to_email: str,
    subject: str,
    text_body: str,
    html_body: str | None = None,
) -> None:
    msg = EmailMessage()
    msg["From"] = smtp_from
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(text_body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")

    try:
        if secure:
            with smtplib.SMTP_SSL(smtp_host, port, timeout=15) as client:
                if username:
                    client.login(username, password)
                client.send_message(msg)
        else:
            starttls = (os.environ.get("SMTP_STARTTLS") or "true").strip().lower() not in (
                "0",
                "false",
                "no",
            )
            with smtplib.SMTP(smtp_host, port, timeout=15) as client:
                if starttls:
                    client.ehlo()
                    client.starttls(context=ssl.create_default_context())
                    client.ehlo()
                if username:
                    client.login(username, password)
                client.send_message(msg)
    except smtplib.SMTPResponseException as exc:
        raise EmailDeliveryError(
            f"SMTP error ({exc.smtp_code}): {exc.smtp_error}",
            transient=400 <= exc.smtp_code < 500,
        ) from exc
    except (OSError, smtplib.SMTPException) as exc:
        raise EmailDeliveryError(f"SMTP delivery failed: {exc}", transient=True) from exc


def send_email(
    *,
    to_email: str,
    subject: str,
    text_body: str,
    html_body: str | None = None,
    transport: httpx.BaseTransport | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Send one email via Cloudflare Email Sending (or SMTP fallback).

    Retries transient network/rate-limit/5xx errors up to 3 times.
    Returns ``True`` when delivered, ``False`` when no email provider is configured,
    and raises ``EmailDeliveryError`` on permanent or exhausted failures.
    """
    cf = _cloudflare_config()
    smtp = None if cf is not None else _smtp_config()
    if cf is None and smtp is None:
        return False

    for attempt in range(1, _MAIL_ATTEMPTS + 1):
        try:
            if cf is not None:
                account_id, api_token, from_addr, reply_to, api_base = cf
                _send_via_cloudflare(
                    account_id=account_id,
                    api_token=api_token,
                    from_addr=from_addr,
                    reply_to=reply_to,
                    api_base=api_base,
                    to_email=to_email,
                    subject=subject,
                    text_body=text_body,
                    html_body=html_body,
                    transport=transport,
                )
            else:
                assert smtp is not None
                smtp_host, smtp_from, port, secure, username, password = smtp
                _send_via_smtp(
                    smtp_host=smtp_host,
                    smtp_from=smtp_from,
                    port=port,
                    secure=secure,
                    username=username,
                    password=password,
                    to_email=to_email,
                    subject=subject,
                    text_body=text_body,
                    html_body=html_body,
                )
            return True
        except EmailDeliveryError as exc:
            if attempt < _MAIL_ATTEMPTS and exc.transient:
                LOG.warning(
                    "Retrying transient email failure (%d/%d): %s",
                    attempt,
                    _MAIL_ATTEMPTS,
                    exc,
                )
                sleep_fn(0.3 * attempt * attempt)
                continue
            raise

    return False


def enqueue_printing_notifications(
    db,
    batch_id: str,
    now_iso: str,
    *,
    printer_name: str | None = None,
) -> int:
    """Queue one ``printing`` notification per part in ``batch_id`` (idempotent)."""
    part_rows = db.execute(
        """SELECT DISTINCT part_id
           FROM dispatch_batch_items
           WHERE batch_id = ?""",
        (batch_id,),
    ).fetchall()
    if not part_rows:
        return 0
    resolved_printer = printer_name
    if resolved_printer is None:
        row = db.execute(
            """SELECT p.name
               FROM dispatch_batches b
               LEFT JOIN printers p ON p.id = b.printer_id
               WHERE b.id = ?""",
            (batch_id,),
        ).fetchone()
        resolved_printer = str(row[0]) if row and row[0] else None

    existing = {
        str(r[0])
        for r in db.execute(
            """SELECT part_id
               FROM notification_outbox
               WHERE event_type = 'printing'
                 AND part_id IN (
                     SELECT part_id FROM dispatch_batch_items WHERE batch_id = ?
                 )
                 AND json_extract(payload, '$.batch_id') = ?""",
            (batch_id, batch_id),
        ).fetchall()
        if r[0] is not None
    }

    queued = 0
    for (part_id,) in part_rows:
        pid = str(part_id)
        if pid in existing:
            continue
        db.execute(
            """INSERT INTO notification_outbox
                   (id, part_id, event_type, payload, created_at)
               VALUES (?, ?, 'printing', ?, ?)""",
            (
                str(uuid4()),
                pid,
                json.dumps({"batch_id": batch_id, "printer_name": resolved_printer}),
                now_iso,
            ),
        )
        queued += 1
    return queued


def _app_origin() -> str:
    return (os.environ.get("APP_ORIGIN") or "http://localhost:4321").strip().rstrip("/")


def _extract_outbox_item(row: dict[str, Any]) -> dict[str, Any] | None:
    payload = _json_load(row.get("payload"), {})
    if not isinstance(payload, dict):
        payload = {}

    recipient = payload.get("recipient") or row.get("submission_email") or ""
    if not isinstance(recipient, str) or not recipient.strip():
        return None
    to_email = recipient.strip().lower()

    title = str(
        payload.get("title")
        or row.get("submission_title")
        or row.get("part_filename")
        or "Your 3D print"
    ).strip()
    part_filename = str(row.get("part_filename") or "").strip()
    event_type = str(row.get("event_type") or "").strip()
    detail = str(
        payload.get("message")
        or payload.get("reason")
        or payload.get("operator_note")
        or ""
    ).strip()
    cubby = str(payload.get("cubby") or "").strip()
    printer_name = str(payload.get("printer_name") or "").strip()
    return {
        "id": str(row["id"]),
        "to_email": to_email,
        "event_type": event_type,
        "title": title,
        "part_filename": part_filename,
        "detail": detail,
        "cubby": cubby,
        "printer_name": printer_name,
        "attempts": int(row.get("attempts") or 0),
    }


def _humanize_event_type(event_type: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", " ", event_type or "").strip().lower()
    return cleaned or "status update"


def _format_item_line(item: dict[str, Any], *, include_cubby: bool = False) -> str:
    label = item["title"]
    if item["part_filename"] and item["part_filename"] != item["title"]:
        label = f"{item['title']} — {item['part_filename']}"
    if include_cubby and item["cubby"]:
        return f"- {label} (Cubby {item['cubby']})"
    return f"- {label}"


def _render_outbox_group(items: list[dict[str, Any]]) -> tuple[str, str, str, str]:
    first = items[0]
    to_email = first["to_email"]
    event_type = first["event_type"]
    detail = first["detail"]
    my_prints_url = f"{_app_origin()}/my-prints"

    if len(items) == 1:
        title = first["title"]
        cubby = first["cubby"]
        printer_name = first["printer_name"]

        if event_type == "submission_approved":
            subject = f"Print approved: {title}"
            lines = [
                f"Your 3D print submission “{title}” was approved by an operator and is queued for printing.",
            ]
            if detail:
                lines.append(f"Operator note: {detail}")
        elif event_type == "submission_rejected":
            subject = f"Print request not approved: {title}"
            lines = [f"Your 3D print submission “{title}” was not approved."]
            if detail:
                lines.append(f"Reason: {detail}")
        elif event_type == "printing":
            on_printer = f" on {printer_name}" if printer_name else ""
            subject = f"Print started: {title}"
            lines = [f"Your 3D print “{title}” has started printing{on_printer}."]
        elif event_type == "ready_for_pickup":
            cubby_note = f" in cubby {cubby}" if cubby else ""
            subject = (
                f"Ready for pickup ({cubby}): {title}"
                if cubby
                else f"Ready for pickup: {title}"
            )
            lines = [
                f"Your 3D print “{title}” is finished and ready for pickup at The Hive{cubby_note}.",
            ]
        elif event_type == "needs_student_action":
            subject = f"Action needed for your 3D print: {title}"
            lines = [
                f"Your 3D print “{title}” could not be completed because of an issue with the model.",
            ]
            if detail:
                lines.append(f"Notes: {detail}")
        elif event_type == "requeued":
            subject = f"Print requeued: {title}"
            lines = [
                f"Your 3D print “{title}” encountered a printer issue and was automatically requeued.",
            ]
            if detail:
                lines.append(f"Details: {detail}")
        elif event_type == "print_canceled":
            subject = f"Print canceled: {title}"
            lines = [f"Your active 3D print “{title}” was canceled by an operator."]
            if detail:
                lines.append(f"Reason: {detail}")
        else:
            readable = _humanize_event_type(event_type)
            subject = f"PrintHive update: {title}"
            lines = [f"Update for your 3D print “{title}”: {readable}."]
            if detail:
                lines.append(f"Details: {detail}")
    else:
        count = len(items)
        titles = {item["title"] for item in items}
        shared_title = next(iter(titles)) if len(titles) == 1 else None
        group_label = (
            f"“{shared_title}” ({count} parts)" if shared_title else f"{count} prints"
        )
        include_cubby = event_type == "ready_for_pickup"
        bullet_list = "\n".join(
            _format_item_line(item, include_cubby=include_cubby) for item in items
        )

        if event_type == "submission_approved":
            subject = f"Prints approved: {group_label}"
            lines = [
                f"Your {group_label} were approved and queued for printing:\n{bullet_list}",
            ]
            if detail:
                lines.append(f"Operator note: {detail}")
        elif event_type == "submission_rejected":
            subject = f"Print requests not approved: {group_label}"
            lines = [
                f"Your {group_label} were not approved:\n{bullet_list}",
            ]
            if detail:
                lines.append(f"Reason: {detail}")
        elif event_type == "printing":
            printer_name = first["printer_name"]
            on_printer = f" on {printer_name}" if printer_name else ""
            subject = f"Prints started: {group_label}"
            lines = [
                f"Your {group_label} started printing{on_printer}:\n{bullet_list}",
            ]
        elif event_type == "ready_for_pickup":
            subject = f"Ready for pickup: {group_label}"
            lines = [
                f"Your {group_label} are finished and ready for pickup at The Hive:\n{bullet_list}",
            ]
        elif event_type == "needs_student_action":
            subject = f"Action needed for {group_label}"
            lines = [
                f"Your {group_label} could not be completed because of a model issue:\n{bullet_list}",
            ]
            if detail:
                lines.append(f"Notes: {detail}")
        elif event_type == "requeued":
            subject = f"Prints requeued: {group_label}"
            lines = [
                f"Your {group_label} encountered a printer issue and were automatically requeued:\n{bullet_list}",
            ]
            if detail:
                lines.append(f"Details: {detail}")
        elif event_type == "print_canceled":
            subject = f"Prints canceled: {group_label}"
            lines = [
                f"Your active {group_label} were canceled by an operator:\n{bullet_list}",
            ]
            if detail:
                lines.append(f"Reason: {detail}")
        else:
            readable = _humanize_event_type(event_type)
            subject = f"PrintHive update: {group_label}"
            lines = [
                f"Update for your {group_label} ({readable}):\n{bullet_list}",
            ]
            if detail:
                lines.append(f"Details: {detail}")

    lines.append(f"View details: {my_prints_url}")
    text_body = "\n\n".join(lines)
    html_parts: list[str] = []
    for line in lines[:-1]:
        if "\n" in line:
            intro, *bullets = line.split("\n")
            html_parts.append(f"<p>{html.escape(intro)}</p>")
            html_parts.append(
                "<ul>"
                + "".join(
                    f"<li>{html.escape(b.removeprefix('- '))}</li>"
                    for b in bullets
                    if b.strip()
                )
                + "</ul>"
            )
        else:
            html_parts.append(f"<p>{html.escape(line)}</p>")
    html_parts.append(
        f'<p><a href="{html.escape(my_prints_url, quote=True)}">Open My Prints</a></p>'
    )
    html_body = f"<div>{''.join(html_parts)}</div>"
    return to_email, subject, text_body, html_body


def flush_notification_outbox(
    database_url: str,
    auth_token: str | None = None,
    *,
    limit: int = 50,
    transport: httpx.BaseTransport | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    """Deliver pending ``notification_outbox`` rows via Cloudflare/SMTP.

    Consolidates rows sharing the same recipient, event type, and message/reason
    into a single batch email, mirroring PrintHive's batch notification behavior.
    Returns the number of emails delivered during this pass.
    """
    if not email_is_configured():
        return 0

    with open_db(database_url, auth_token=auth_token) as db:
        rows = _dicts(
            db.execute(
                """SELECT o.id,
                          o.part_id,
                          o.event_type,
                          o.payload,
                          o.attempts,
                          p.filename AS part_filename,
                          s.email AS submission_email,
                          s.title AS submission_title
                   FROM notification_outbox o
                   LEFT JOIN print_submission_parts p ON p.id = o.part_id
                   LEFT JOIN print_submissions s ON s.id = p.submission_id
                   WHERE o.sent_at IS NULL
                     AND o.attempts < ?
                   ORDER BY o.created_at ASC
                   LIMIT ?""",
                (_MAX_OUTBOX_ATTEMPTS, limit),
            )
        )

    invalid_ids: list[str] = []
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for row in rows:
        item = _extract_outbox_item(row)
        if item is None:
            invalid_ids.append(str(row["id"]))
            continue
        key = (item["to_email"], item["event_type"], item["detail"])
        groups.setdefault(key, []).append(item)

    if invalid_ids:
        with open_db(database_url, auth_token=auth_token) as db:
            placeholders = ",".join("?" for _ in invalid_ids)
            db.execute(
                f"UPDATE notification_outbox SET attempts = ? WHERE id IN ({placeholders})",
                (_MAX_OUTBOX_ATTEMPTS, *invalid_ids),
            )

    sent_emails = 0
    for items in groups.values():
        with _IN_FLIGHT_LOCK:
            reserved_items = [item for item in items if item["id"] not in _IN_FLIGHT_IDS]
            for item in reserved_items:
                _IN_FLIGHT_IDS.add(item["id"])
        if not reserved_items:
            continue

        reserved_ids = [item["id"] for item in reserved_items]
        try:
            claimed_items: list[dict[str, Any]] = []
            with open_db(database_url, auth_token=auth_token) as db:
                for item in reserved_items:
                    cur = db.execute(
                        """UPDATE notification_outbox
                           SET attempts = attempts + 1
                           WHERE id = ? AND sent_at IS NULL AND attempts = ?""",
                        (item["id"], item["attempts"]),
                    )
                    if cur.rowcount == 1:
                        claimed_items.append(item)

            if not claimed_items:
                continue

            to_email, subject, text_body, html_body = _render_outbox_group(claimed_items)
            group_ids = [str(item["id"]) for item in claimed_items]
            placeholders = ",".join("?" for _ in group_ids)
            now_iso = _utc_iso()
            try:
                delivered = send_email(
                    to_email=to_email,
                    subject=subject,
                    text_body=text_body,
                    html_body=html_body,
                    transport=transport,
                    sleep_fn=sleep_fn,
                )
            except EmailDeliveryError as exc:
                LOG.warning("Failed to deliver notification batch %s: %s", group_ids, exc)
                continue

            if not delivered:
                break

            with open_db(database_url, auth_token=auth_token) as db:
                db.execute(
                    f"""UPDATE notification_outbox
                        SET sent_at = ?
                        WHERE id IN ({placeholders}) AND sent_at IS NULL""",
                    (now_iso, *group_ids),
                )
            sent_emails += 1
        finally:
            with _IN_FLIGHT_LOCK:
                _IN_FLIGHT_IDS.difference_update(reserved_ids)

    return sent_emails


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Flush pending PrintHive notification emails")
    parser.add_argument("--limit", type=int, default=50)
    args = parser.parse_args(argv)

    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    database_url, auth_token = get_database_config()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    sent = flush_notification_outbox(database_url, auth_token=auth_token, limit=args.limit)
    LOG.info("Flushed %d notification email(s)", sent)


if __name__ == "__main__":
    main()
