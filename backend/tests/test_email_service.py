"""Tests for Cloudflare Email Sending integration and notification_outbox delivery."""

from __future__ import annotations

import json
from hashlib import sha256
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.db import apply_drizzle_migrations, open_db
from backend.email_service import (
    EmailDeliveryError,
    email_is_configured,
    enqueue_printing_notifications,
    flush_notification_outbox,
    send_email,
)
from backend.operator_api import _utc_iso
from backend.submissions import create_app


@pytest.fixture
def email_db(tmp_path, monkeypatch):
    db_path = tmp_path / "email_test.db"
    url = f"file:{db_path}"
    apply_drizzle_migrations(url)
    monkeypatch.setenv("TURSO_DATABASE_URL", url)
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("FRONTEND_ORIGINS", "http://testserver")
    monkeypatch.setenv("APP_ORIGIN", "https://printhive.example.com")
    for var in (
        "CLOUDFLARE_ACCOUNT_ID",
        "CLOUDFLARE_API_TOKEN",
        "CLOUDFLARE_EMAIL_FROM",
        "CLOUDFLARE_EMAIL_REPLY_TO",
        "CLOUDFLARE_API_BASE_URL",
        "EMAIL_FROM",
        "SMTP_HOST",
        "SMTP_FROM",
    ):
        monkeypatch.delenv(var, raising=False)
    return url


def test_send_email_via_cloudflare_rest_api(monkeypatch):
    assert email_is_configured() is False
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct-123")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "cf-token-xyz")
    monkeypatch.setenv("CLOUDFLARE_EMAIL_FROM", "PrintHive <noreply@printhive.example.com>")
    monkeypatch.setenv("CLOUDFLARE_EMAIL_REPLY_TO", "hive@purdue.edu")
    assert email_is_configured() is True

    captured: list[tuple[str, dict[str, str], dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            (
                str(request.url),
                dict(request.headers),
                json.loads(request.content.decode("utf-8")),
            )
        )
        return httpx.Response(
            200,
            json={
                "success": True,
                "errors": [],
                "messages": [],
                "result": {
                    "message_id": "<msg-1@printhive.example.com>",
                    "delivered": ["student@purdue.edu"],
                    "queued": [],
                    "permanent_bounces": [],
                },
            },
        )

    transport = httpx.MockTransport(handler)
    sent = send_email(
        to_email="student@purdue.edu",
        subject="Hello from PrintHive",
        text_body="Plain text body",
        html_body="<p>HTML body</p>",
        transport=transport,
    )
    assert sent is True
    assert len(captured) == 1
    url, headers, body = captured[0]
    assert url == "https://api.cloudflare.com/client/v4/accounts/acct-123/email/sending/send"
    assert headers["authorization"] == "Bearer cf-token-xyz"
    assert body == {
        "from": {"address": "noreply@printhive.example.com", "name": "PrintHive"},
        "to": ["student@purdue.edu"],
        "subject": "Hello from PrintHive",
        "text": "Plain text body",
        "html": "<p>HTML body</p>",
        "reply_to": "hive@purdue.edu",
    }


def test_cloudflare_errors_and_bounces_raise_delivery_error(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct-123")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "cf-token-xyz")
    monkeypatch.setenv("CLOUDFLARE_EMAIL_FROM", "noreply@printhive.example.com")

    err_transport = httpx.MockTransport(
        lambda _req: httpx.Response(
            403,
            json={
                "success": False,
                "errors": [{"code": 10208, "message": "Token lacks Email Sending: Edit"}],
                "messages": [],
                "result": None,
            },
        )
    )
    with pytest.raises(EmailDeliveryError, match="Token lacks Email Sending: Edit"):
        send_email(
            to_email="student@purdue.edu",
            subject="Test",
            text_body="Test",
            transport=err_transport,
        )

    bounce_transport = httpx.MockTransport(
        lambda _req: httpx.Response(
            200,
            json={
                "success": True,
                "errors": [],
                "result": {
                    "message_id": "<msg-2@printhive.example.com>",
                    "delivered": [],
                    "permanent_bounces": ["bounced@purdue.edu"],
                },
            },
        )
    )
    with pytest.raises(EmailDeliveryError, match="bounced@purdue.edu"):
        send_email(
            to_email="bounced@purdue.edu",
            subject="Test",
            text_body="Test",
            transport=bounce_transport,
        )


def test_hive_magic_link_uses_cloudflare_and_rolls_back_on_error(email_db, monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct-123")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "cf-token-xyz")
    monkeypatch.setenv("CLOUDFLARE_EMAIL_FROM", "noreply@printhive.example.com")

    with open_db(email_db) as db:
        db.execute(
            "INSERT INTO hive_whitelist (email) VALUES (?)",
            ("student@purdue.edu",),
        )

    sent_payloads: list[dict] = []

    def fake_send(**kwargs):
        sent_payloads.append(kwargs)
        return True

    monkeypatch.setattr("backend.member_auth.send_email", fake_send)

    with TestClient(create_app()) as client:
        ok = client.post(
            "/api/auth/hive/link",
            json={"email": "student@purdue.edu", "next": "/submit"},
        )
        assert ok.status_code == 200
        assert len(sent_payloads) == 1
        assert sent_payloads[0]["to_email"] == "student@purdue.edu"
        assert "https://printhive.example.com/sign-in/email?token=" in sent_payloads[0]["text_body"]
        assert "https://printhive.example.com/sign-in/email?token=" in sent_payloads[0]["html_body"]

        def failing_send(**_kwargs):
            raise EmailDeliveryError("upstream 500")

        monkeypatch.setattr("backend.member_auth.send_email", failing_send)
        fail = client.post(
            "/api/auth/hive/link",
            json={"email": "student@purdue.edu"},
        )
        # /api/auth/hive/link delivers in background and always returns 200 to prevent enumeration;
        # the failed token is cleaned up asynchronously.
        assert fail.status_code == 200

    with open_db(email_db) as db:
        assert db.execute("SELECT COUNT(*) FROM member_links").fetchone()[0] == 1


def test_flush_notification_outbox_delivers_and_retries(email_db, monkeypatch):
    now_iso = _utc_iso()
    sub_id = str(uuid4())
    part_id = str(uuid4())
    outbox_ready = str(uuid4())
    outbox_approved = str(uuid4())
    outbox_canceled = str(uuid4())

    with open_db(email_db) as db:
        db.execute(
            """INSERT INTO print_submissions
                   (id, title, email, notes, request_hash, status, created_at, updated_at)
               VALUES (?, 'Rocket Fin', 'maker@purdue.edu', '', ?, 'submitted', ?, ?)""",
            (sub_id, sha256(sub_id.encode()).hexdigest(), now_iso, now_iso),
        )
        db.execute(
            """INSERT INTO print_submission_parts
                   (id, submission_id, position, filename, file_size_bytes, file_sha256, model,
                    profile, material, color, supports, units, scale_percent, copies, mirror,
                    rotation, created_at)
               VALUES (?, ?, 0, 'fin.stl', 3, 'sha', X'53544c', 'standard', 'PLA', 'black',
                       'none', 'mm', 100, 1, 0, '[1,0,0,0,1,0,0,0,1]', ?)""",
            (part_id, sub_id, now_iso),
        )
        db.execute(
            """INSERT INTO notification_outbox (id, part_id, event_type, payload, created_at)
               VALUES (?, ?, 'submission_approved', ?, ?)""",
            (
                outbox_approved,
                part_id,
                json.dumps(
                    {
                        "submission_id": sub_id,
                        "recipient": "maker@purdue.edu",
                        "title": "Rocket Fin",
                        "operator_note": "Looks great",
                    }
                ),
                now_iso,
            ),
        )
        db.execute(
            """INSERT INTO notification_outbox (id, part_id, event_type, payload, created_at)
               VALUES (?, ?, 'ready_for_pickup', ?, ?)""",
            (
                outbox_ready,
                part_id,
                json.dumps({"cubby": "A-04", "reason": None}),
                now_iso,
            ),
        )
        db.execute(
            """INSERT INTO notification_outbox (id, part_id, event_type, payload, created_at)
               VALUES (?, ?, 'print_canceled', ?, ?)""",
            (
                outbox_canceled,
                part_id,
                json.dumps({"reason": "Spaghetti detected"}),
                now_iso,
            ),
        )

    # Unconfigured -> leaves rows pending without burning attempts.
    assert flush_notification_outbox(email_db) == 0

    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct-123")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "cf-token-xyz")
    monkeypatch.setenv("CLOUDFLARE_EMAIL_FROM", "noreply@printhive.example.com")

    fail_ready = True
    delivered_subjects: list[str] = []

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if fail_ready and "Ready for pickup" in body["subject"]:
            return httpx.Response(500, json={"success": False, "errors": [{"message": "Retry me"}]})
        delivered_subjects.append(body["subject"])
        return httpx.Response(
            200,
            json={
                "success": True,
                "errors": [],
                "result": {"message_id": f"<msg-{len(delivered_subjects)}@printhive.example.com>"},
            },
        )

    transport = httpx.MockTransport(flaky_handler)
    first_pass = flush_notification_outbox(email_db, transport=transport, sleep_fn=lambda _: None)
    assert first_pass == 2
    assert delivered_subjects == [
        "Print approved: Rocket Fin",
        "Print canceled: Rocket Fin",
    ]

    with open_db(email_db) as db:
        ready_row = db.execute(
            "SELECT sent_at, attempts FROM notification_outbox WHERE id = ?",
            (outbox_ready,),
        ).fetchone()
        assert ready_row == (None, 1)

    # Second pass retries and delivers the remaining ready_for_pickup email.
    fail_ready = False
    second_pass = flush_notification_outbox(email_db, transport=transport, sleep_fn=lambda _: None)
    assert second_pass == 1
    assert delivered_subjects[-1] == "Ready for pickup (A-04): Rocket Fin"

    with open_db(email_db) as db:
        rows = db.execute(
            "SELECT sent_at, attempts FROM notification_outbox ORDER BY id"
        ).fetchall()
        assert all(sent_at is not None and attempts >= 1 for sent_at, attempts in rows)


def test_transient_retries_and_batch_consolidation(email_db, monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct-123")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "cf-token-xyz")
    monkeypatch.setenv("CLOUDFLARE_EMAIL_FROM", "noreply@printhive.example.com")

    # Transient 429/503 retries up to 3 attempts and succeeds.
    attempts = 0

    def retry_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(429, json={"success": False, "errors": [{"message": "Rate limited"}]})
        return httpx.Response(200, json={"success": True, "result": {"message_id": "<ok@test>"}})

    assert (
        send_email(
            to_email="maker@purdue.edu",
            subject="Retry test",
            text_body="Hi",
            transport=httpx.MockTransport(retry_handler),
            sleep_fn=lambda _: None,
        )
        is True
    )
    assert attempts == 3

    now_iso = _utc_iso()
    sub_id = str(uuid4())
    part_a = str(uuid4())
    part_b = str(uuid4())
    batch_id = str(uuid4())

    with open_db(email_db) as db:
        db.execute(
            """INSERT INTO printers (id, name, model_key, manufacturer, bed_x_mm, bed_y_mm, bed_z_mm)
               VALUES ('p1', 'Prusa Core ONE+', 'prusa-core-one+', 'Prusa Research', 250, 220, 270)"""
        )
        db.execute(
            """INSERT INTO print_submissions
                   (id, title, email, notes, request_hash, status, created_at, updated_at)
               VALUES (?, 'Drone Frame', 'maker@purdue.edu', '', ?, 'printing', ?, ?)""",
            (sub_id, sha256(sub_id.encode()).hexdigest(), now_iso, now_iso),
        )
        for idx, (pid, fname) in enumerate(((part_a, "arm_left.stl"), (part_b, "arm_right.stl"))):
            db.execute(
                """INSERT INTO print_submission_parts
                       (id, submission_id, position, filename, file_size_bytes, file_sha256, model,
                        profile, material, color, supports, units, scale_percent, copies, mirror,
                        rotation, created_at)
                   VALUES (?, ?, ?, ?, 3, ?, X'53544c', 'standard', 'PLA', 'black',
                           'none', 'mm', 100, 1, 0, '[1,0,0,0,1,0,0,0,1]', ?)""",
                (pid, sub_id, idx, fname, f"sha-{idx}", now_iso),
            )
        db.execute(
            """INSERT INTO dispatch_batches
                   (id, printer_id, printer_model_key, title, material, color, profile,
                    state, submitted_at, created_at, updated_at)
               VALUES (?, 'p1', 'prusa-core-one+', 'Drone Frame', 'PLA', 'black', 'standard',
                       'printing', ?, ?, ?)""",
            (batch_id, now_iso, now_iso, now_iso),
        )
        db.execute(
            "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index) VALUES (?, ?, 0)",
            (batch_id, part_a),
        )
        db.execute(
            "INSERT INTO dispatch_batch_items (batch_id, part_id, copy_index) VALUES (?, ?, 0)",
            (batch_id, part_b),
        )
        # Idempotent enqueueing for 'printing' across both parts.
        assert enqueue_printing_notifications(db, batch_id, now_iso, printer_name="Prusa Core ONE+") == 2
        assert enqueue_printing_notifications(db, batch_id, now_iso, printer_name="Prusa Core ONE+") == 0

        # Also enqueue ready_for_pickup for both parts in different cubbies.
        db.execute(
            """INSERT INTO notification_outbox (id, part_id, event_type, payload, created_at)
               VALUES (?, ?, 'ready_for_pickup', ?, ?)""",
            (str(uuid4()), part_a, json.dumps({"cubby": "A-01", "reason": None}), now_iso),
        )
        db.execute(
            """INSERT INTO notification_outbox (id, part_id, event_type, payload, created_at)
               VALUES (?, ?, 'ready_for_pickup', ?, ?)""",
            (str(uuid4()), part_b, json.dumps({"cubby": "A-02", "reason": None}), now_iso),
        )

    sent_messages: list[dict] = []

    def capture_handler(request: httpx.Request) -> httpx.Response:
        sent_messages.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"success": True, "result": {"message_id": "<ok@test>"}})

    # 4 outbox rows (2 printing, 2 ready_for_pickup) -> 2 consolidated emails total!
    emails_sent = flush_notification_outbox(
        email_db,
        transport=httpx.MockTransport(capture_handler),
        sleep_fn=lambda _: None,
    )
    assert emails_sent == 2
    assert len(sent_messages) == 2

    printing_msg = next(m for m in sent_messages if "started" in m["subject"])
    assert "“Drone Frame” (2 parts)" in printing_msg["subject"]
    assert "arm_left.stl" in printing_msg["text"]
    assert "arm_right.stl" in printing_msg["text"]

    pickup_msg = next(m for m in sent_messages if "Ready for pickup" in m["subject"])
    assert "“Drone Frame” (2 parts)" in pickup_msg["subject"]
    assert "arm_left.stl (Cubby A-01)" in pickup_msg["text"]
    assert "arm_right.stl (Cubby A-02)" in pickup_msg["text"]

    with open_db(email_db) as db:
        pending = db.execute(
            "SELECT COUNT(*) FROM notification_outbox WHERE sent_at IS NULL"
        ).fetchone()[0]
        assert pending == 0


def test_flush_notification_outbox_concurrent_delivers_once(email_db, monkeypatch):
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct-123")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "cf-token-xyz")
    monkeypatch.setenv("CLOUDFLARE_EMAIL_FROM", "noreply@printhive.example.com")

    now_iso = _utc_iso()
    with open_db(email_db) as db:
        for i in range(3):
            db.execute(
                """INSERT INTO notification_outbox (id, part_id, event_type, payload, created_at)
                   VALUES (?, NULL, 'submission_approved', ?, ?)""",
                (
                    str(uuid4()),
                    json.dumps(
                        {
                            "recipient": f"student{i}@purdue.edu",
                            "title": f"Part {i}",
                        }
                    ),
                    now_iso,
                ),
            )

    lock = threading.Lock()
    sent_recipients: list[str] = []
    in_flight = 0
    max_in_flight = 0
    barrier = threading.Barrier(3, timeout=2.0)

    def slow_handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            # Proves concurrent flush workers do not hold a global lock across network I/O.
            barrier.wait()
            time.sleep(0.02)
            body = json.loads(request.content.decode("utf-8"))
            with lock:
                sent_recipients.extend(body["to"])
        finally:
            with lock:
                in_flight -= 1
        return httpx.Response(200, json={"success": True, "result": {"message_id": "<ok@test>"}})

    transport = httpx.MockTransport(slow_handler)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(
                flush_notification_outbox,
                email_db,
                transport=transport,
                sleep_fn=lambda _: None,
            )
            for _ in range(4)
        ]
        totals = [f.result() for f in futs]

    assert max_in_flight >= 2
    assert sum(totals) == 3
    assert sorted(sent_recipients) == [
        "student0@purdue.edu",
        "student1@purdue.edu",
        "student2@purdue.edu",
    ]
    with open_db(email_db) as db:
        rows = db.execute("SELECT sent_at, attempts FROM notification_outbox").fetchall()
        assert len(rows) == 3
        assert all(sent_at is not None and attempts == 1 for sent_at, attempts in rows)


def test_smtp_starttls_before_login_unless_disabled(monkeypatch):
    import smtplib
    import ssl

    from backend.email_service import _send_via_smtp

    events: list[str] = []
    starttls_contexts: list[ssl.SSLContext | None] = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            events.append(f"connect:{host}:{port}")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def ehlo(self):
            events.append("ehlo")

        def starttls(self, *, context=None):
            starttls_contexts.append(context)
            events.append("starttls")

        def login(self, user, _pw):
            events.append(f"login:{user}")

        def send_message(self, _msg):
            events.append("send")

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.delenv("SMTP_STARTTLS", raising=False)
    _send_via_smtp(
        smtp_host="smtp.example.com",
        smtp_from="noreply@example.com",
        port=587,
        secure=False,
        username="mailer",
        password="secret",
        to_email="user@example.com",
        subject="Test",
        text_body="Hi",
    )
    assert events.index("starttls") < events.index("login:mailer")
    assert len(starttls_contexts) == 1
    ctx = starttls_contexts[0]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True

    # Unauthenticated relay must also upgrade to TLS with certificate verification.
    events.clear()
    starttls_contexts.clear()
    _send_via_smtp(
        smtp_host="smtp.example.com",
        smtp_from="noreply@example.com",
        port=587,
        secure=False,
        username="",
        password="",
        to_email="user@example.com",
        subject="Test",
        text_body="Hi",
    )
    assert "starttls" in events
    assert not any(e.startswith("login:") for e in events)
    assert len(starttls_contexts) == 1
    ctx2 = starttls_contexts[0]
    assert isinstance(ctx2, ssl.SSLContext)
    assert ctx2.verify_mode == ssl.CERT_REQUIRED
    assert ctx2.check_hostname is True

    events.clear()
    starttls_contexts.clear()
    monkeypatch.setenv("SMTP_STARTTLS", "false")
    _send_via_smtp(
        smtp_host="smtp.example.com",
        smtp_from="noreply@example.com",
        port=1025,
        secure=False,
        username="mailer",
        password="secret",
        to_email="user@example.com",
        subject="Test",
        text_body="Hi",
    )
    assert "starttls" not in events
    assert "login:mailer" in events

    events.clear()
    starttls_contexts.clear()
    _send_via_smtp(
        smtp_host="smtp.example.com",
        smtp_from="noreply@example.com",
        port=1025,
        secure=False,
        username="",
        password="",
        to_email="user@example.com",
        subject="Test",
        text_body="Hi",
    )
    assert "starttls" not in events
    assert not any(e.startswith("login:") for e in events)


def test_render_outbox_group_formats_unexpected_event_type():
    from backend.email_service import _render_outbox_group

    to_email, subject, text_body, html_body = _render_outbox_group(
        [
            {
                "id": "1",
                "to_email": "maker@purdue.edu",
                "event_type": "bed_clearance_pending",
                "title": "Gear",
                "part_filename": "gear.stl",
                "detail": "Waiting for operator",
                "cubby": "",
                "printer_name": "",
                "attempts": 0,
            }
        ]
    )
    assert to_email == "maker@purdue.edu"
    assert subject == "PrintHive update: Gear"
    assert "bed_clearance_pending" not in text_body
    assert "bed clearance pending" in text_body
    assert "Waiting for operator" in text_body
    assert "bed clearance pending" in html_body
