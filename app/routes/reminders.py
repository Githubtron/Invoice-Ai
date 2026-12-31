"""Routes for overdue invoice reminders (email via SMTP + WhatsApp share link + sent log)."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.auth import add_flash, get_current_user, require_csrf
from app.database import get_db
from app.models import Invoice, PaymentAttempt, PaymentOrder, ReminderLog, User
from app.routes.dashboard import render_app_page
from app.services.reminder_service import (
    build_whatsapp_reminder_url,
    get_test_recipient,
    is_smtp_configured,
    process_overdue_reminders,
    reminder_already_sent,
    send_invoice_reminder,
)

router = APIRouter(prefix="/reminders", tags=["reminders"])


@router.get("", response_class=HTMLResponse)
def reminders_page(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    invoices = db.scalars(
        select(Invoice)
        .where(Invoice.user_id == user.id, Invoice.is_draft.is_(False))
        .options(
            selectinload(Invoice.customer),
            selectinload(Invoice.items),
            selectinload(Invoice.payment_orders)
            .selectinload(PaymentOrder.attempts)
            .selectinload(PaymentAttempt.refunds),
        )
        .order_by(Invoice.due_date.asc(), Invoice.id.asc())
    ).all()

    base_url = str(request.base_url).rstrip("/")
    overdue_rows = []
    for inv in invoices:
        if inv.status == "overdue" and inv.balance_due_paise > 0:
            pay_url = f"{base_url}/pay/{inv.share_token}" if inv.share_token else f"{base_url}/invoices/{inv.id}"
            overdue_rows.append(
                {
                    "invoice": inv,
                    "wa_url": build_whatsapp_reminder_url(inv, user, pay_url),
                    "already_sent": reminder_already_sent(db, inv) is not None,
                }
            )

    logs = db.scalars(
        select(ReminderLog)
        .where(ReminderLog.user_id == user.id)
        .options(selectinload(ReminderLog.invoice), selectinload(ReminderLog.customer))
        .order_by(ReminderLog.created_at.desc(), ReminderLog.id.desc())
        .limit(50)
    ).all()

    return render_app_page(
        request,
        "reminders/list.html",
        user,
        active_nav="reminders",
        context={
            "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}, {"label": "Reminders"}],
            "smtp_configured": is_smtp_configured(),
            "test_recipient": get_test_recipient(),
            "overdue_rows": overdue_rows,
            "logs": logs,
        },
    )


@router.post("/send/{invoice_id}", dependencies=[Depends(require_csrf)])
def send_single_reminder(
    request: Request,
    invoice_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    inv = db.scalar(
        select(Invoice)
        .where(Invoice.id == invoice_id, Invoice.user_id == user.id)
        .options(
            selectinload(Invoice.customer),
            selectinload(Invoice.items),
            selectinload(Invoice.payment_orders)
            .selectinload(PaymentOrder.attempts)
            .selectinload(PaymentAttempt.refunds),
        )
    )
    if not inv:
        resp = RedirectResponse(url="/reminders", status_code=303)
        add_flash(resp, "Invoice not found.", "error")
        return resp

    base_url = str(request.base_url).rstrip("/")
    log = send_invoice_reminder(db, user, inv, base_url=base_url, sent_by="manual")
    resp = RedirectResponse(url="/reminders", status_code=303)
    if log is None:
        add_flash(resp, f"Reminder already sent for {inv.invoice_number} — duplicate skipped.", "info")
    elif log.status == "sent":
        add_flash(resp, f"Reminder emailed to {log.recipient} for {inv.invoice_number}.", "success")
    elif log.status == "whatsapp_only":
        add_flash(
            resp,
            f"WhatsApp reminder prepared and logged for {inv.customer.name} ({log.error_detail})",
            "info",
        )
    else:
        add_flash(resp, f"Reminder email failed for {inv.invoice_number}: {log.error_detail}", "error")
    return resp


@router.post("/run-now", dependencies=[Depends(require_csrf)])
def run_overdue_reminders_now(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    base_url = str(request.base_url).rstrip("/")
    sent = process_overdue_reminders(db, user_id=user.id, base_url=base_url)
    resp = RedirectResponse(url="/reminders", status_code=303)
    if sent:
        add_flash(resp, f"Processed {len(sent)} overdue reminder(s).", "success")
    else:
        add_flash(resp, "No eligible overdue invoices needed a reminder right now.", "info")
    return resp
