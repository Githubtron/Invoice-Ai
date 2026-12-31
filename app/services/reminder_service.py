"""Overdue invoice reminders: SMTP email + WhatsApp share link, per-customer opt-out, cooldown, and sent log."""

import os
import re
import secrets
import smtplib
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Callable
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.config import settings
from app.models import Invoice, PaymentAttempt, PaymentOrder, ReminderLog, User
from app.services.activity_service import log_activity


def _smtp_config() -> dict:
    return {
        "host": os.getenv("SMTP_HOST", settings.smtp_host).strip(),
        "port": int(os.getenv("SMTP_PORT", str(settings.smtp_port)) or "587"),
        "username": os.getenv("SMTP_USERNAME", settings.smtp_username).strip(),
        "password": os.getenv("SMTP_PASSWORD", settings.smtp_password),
        "from_addr": os.getenv("SMTP_FROM", settings.smtp_from).strip(),
        "use_tls": os.getenv("SMTP_USE_TLS", "true" if settings.smtp_use_tls else "false").lower()
        in ("1", "true", "yes"),
        "test_recipient": os.getenv("SMTP_TEST_RECIPIENT", settings.smtp_test_recipient).strip(),
    }


def get_test_recipient() -> str:
    return _smtp_config()["test_recipient"]


def build_reminder_key(invoice: Invoice) -> str:
    """Unique idempotency key per (invoice, due_date) so the same overdue reminder is never sent twice."""
    return f"overdue:{invoice.id}:{invoice.due_date.isoformat()}"


def reminder_already_sent(db: Session, invoice: Invoice) -> ReminderLog | None:
    key = build_reminder_key(invoice)
    return db.scalar(
        select(ReminderLog).where(
            ReminderLog.reminder_key == key,
            ReminderLog.status != "failed",
        )
    )


def is_smtp_configured() -> bool:
    return bool(_smtp_config()["host"])


def _normalize_wa_phone(phone: str | None) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 10:
        return f"91{digits}"
    if len(digits) >= 11:
        return digits
    return ""


def build_reminder_message(
    invoice: Invoice,
    owner: User,
    pay_url: str,
    *,
    today: date | None = None,
) -> str:
    ref_day = today or date.today()
    days_overdue = max(0, (ref_day - invoice.due_date).days)
    due_phrase = (
        f"overdue by {days_overdue} day{'s' if days_overdue != 1 else ''}"
        if days_overdue > 0
        else f"due on {invoice.due_date.strftime('%d %b %Y')}"
    )
    biz = owner.business_name or owner.name
    cust_name = invoice.customer.name if invoice.customer else "Customer"
    return (
        f"Hello {cust_name}, this is a friendly reminder from {biz} that invoice "
        f"{invoice.invoice_number} for ₹{invoice.balance_due_paise / 100:,.2f} is {due_phrase}. "
        f"Please view and pay online here: {pay_url}"
    )


def build_whatsapp_reminder_url(
    invoice: Invoice,
    owner: User,
    pay_url: str,
    *,
    today: date | None = None,
) -> str:
    msg = build_reminder_message(invoice, owner, pay_url, today=today)
    wa_phone = _normalize_wa_phone(invoice.customer.phone if invoice.customer else None)
    if wa_phone:
        return f"https://wa.me/{wa_phone}?text={quote(msg)}"
    return f"https://wa.me/?text={quote(msg)}"


def send_smtp_email(
    to_email: str,
    subject: str,
    body: str,
    *,
    smtp_factory: Callable | None = None,
) -> tuple[bool, str]:
    cfg = _smtp_config()
    if not cfg["host"]:
        return False, "SMTP_HOST not configured"
    if not to_email:
        return False, "Customer has no email address"

    actual_to = to_email
    actual_subject = subject
    if cfg["test_recipient"]:
        actual_to = cfg["test_recipient"]
        actual_subject = f"[TEST -> {to_email}] {subject}"

    msg = EmailMessage()
    msg["Subject"] = actual_subject
    msg["From"] = cfg["from_addr"] or cfg["username"] or "noreply@invoiceai.local"
    msg["To"] = actual_to
    msg.set_content(body)

    factory = smtp_factory or smtplib.SMTP
    try:
        with factory(cfg["host"], cfg["port"], timeout=15) as server:
            if cfg["use_tls"] and hasattr(server, "starttls"):
                server.starttls()
            if cfg["username"] and cfg["password"] and hasattr(server, "login"):
                server.login(cfg["username"], cfg["password"])
            server.send_message(msg)
        return True, ""
    except Exception as exc:
        return False, str(exc)


def send_invoice_reminder(
    db: Session,
    user: User,
    invoice: Invoice,
    *,
    base_url: str | None = None,
    sent_by: str = "manual",
    smtp_factory: Callable | None = None,
    today: date | None = None,
) -> ReminderLog | None:
    """Send/log an overdue reminder strictly once per (invoice, due_date)."""
    if reminder_already_sent(db, invoice) is not None:
        return None

    if not invoice.share_token:
        invoice.share_token = secrets.token_urlsafe(16)
        db.flush()

    root = (base_url or os.getenv("APP_BASE_URL", settings.app_base_url)).rstrip("/")
    pay_url = f"{root}/pay/{invoice.share_token}"
    message = build_reminder_message(invoice, user, pay_url, today=today)
    wa_url = build_whatsapp_reminder_url(invoice, user, pay_url, today=today)

    cust = invoice.customer
    cust_email = (cust.email or "").strip() if cust else ""
    biz = user.business_name or user.name
    subject = f"Payment reminder: Invoice {invoice.invoice_number} from {biz}"
    test_recipient = get_test_recipient()

    status = "whatsapp_only"
    channel = "whatsapp"
    recipient = cust.phone if (cust and cust.phone) else (cust_email or None)
    error_detail: str | None = None

    if is_smtp_configured() and cust_email:
        ok, err = send_smtp_email(cust_email, subject, message, smtp_factory=smtp_factory)
        if ok:
            status = "sent"
            channel = "email+whatsapp"
            recipient = test_recipient or cust_email
            if test_recipient:
                error_detail = f"Safety redirect: sent to test address {test_recipient} (not {cust_email})."
        else:
            status = "failed"
            channel = "email"
            recipient = test_recipient or cust_email
            error_detail = err
    elif is_smtp_configured() and not cust_email:
        error_detail = "No customer email on file; WhatsApp link prepared."
    else:
        error_detail = "SMTP not configured; WhatsApp link prepared."

    log = ReminderLog(
        user_id=user.id,
        invoice_id=invoice.id,
        customer_id=invoice.customer_id,
        channel=channel,
        recipient=recipient,
        status=status,
        message=message,
        whatsapp_url=wa_url,
        error_detail=error_detail,
        sent_by=sent_by,
        reminder_key=build_reminder_key(invoice) if status != "failed" else None,
    )
    db.add(log)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return None

    cust_name = cust.name if cust else "Customer"
    log_activity(
        db,
        user.id,
        "reminder_sent",
        f"Reminder sent to {cust_name}",
        detail=f"Invoice {invoice.invoice_number} ({status.replace('_', ' ')})",
        link_url=f"/invoices/{invoice.id}",
    )
    db.commit()
    db.refresh(log)
    return log


def process_overdue_reminders(
    db: Session,
    *,
    user_id: int | None = None,
    base_url: str | None = None,
    cooldown_days: int | None = None,
    smtp_factory: Callable | None = None,
    today: date | None = None,
) -> list[ReminderLog]:
    """Send reminders for eligible overdue invoices (never twice per invoice due_date)."""
    ref_day = today or date.today()
    _ = cooldown_days  # Retained for caller compatibility; reminder_key enforces strict once-only delivery

    stmt = (
        select(Invoice)
        .where(Invoice.is_draft.is_(False), Invoice.due_date < ref_day)
        .options(
            selectinload(Invoice.user),
            selectinload(Invoice.customer),
            selectinload(Invoice.items),
            selectinload(Invoice.payment_orders)
            .selectinload(PaymentOrder.attempts)
            .selectinload(PaymentAttempt.refunds),
        )
        .order_by(Invoice.due_date.asc(), Invoice.id.asc())
    )
    if user_id is not None:
        stmt = stmt.where(Invoice.user_id == user_id)

    candidates = db.scalars(stmt).all()
    sent_logs: list[ReminderLog] = []
    for inv in candidates:
        if inv.status != "overdue" or inv.balance_due_paise <= 0:
            continue
        if not inv.customer or not inv.customer.auto_reminders_enabled:
            continue
        if reminder_already_sent(db, inv) is not None:
            continue

        owner = inv.user or db.get(User, inv.user_id)
        if not owner:
            continue
        log = send_invoice_reminder(
            db,
            owner,
            inv,
            base_url=base_url,
            sent_by="auto",
            smtp_factory=smtp_factory,
            today=ref_day,
        )
        if log is not None:
            sent_logs.append(log)
    return sent_logs
