"""Recurring invoice scheduling and invoice generation service."""

import calendar
import json
import secrets
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.models import (
    Customer,
    Invoice,
    InvoiceItem,
    RecurringInvoice,
    RecurringInvoiceRun,
    compute_slab_tax_paise,
    utcnow,
)
from app.services.activity_service import log_activity
from app.services.invoice_service import generate_invoice_number, parse_rupees_to_paise

VALID_FREQUENCIES = ("weekly", "monthly", "quarterly")


def _add_months(d: date, months: int) -> date:
    total = (d.year * 12 + (d.month - 1)) + months
    year = total // 12
    month = (total % 12) + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(d.day, last_day))


def advance_run_date(current: date, frequency: str) -> date:
    """Advance next_run_date strictly according to weekly / monthly / quarterly schedule."""
    freq = (frequency or "monthly").strip().lower()
    if freq == "weekly":
        return current + timedelta(days=7)
    if freq == "quarterly":
        return _add_months(current, 3)
    return _add_months(current, 1)


def parse_recurring_items(rec: RecurringInvoice) -> list[dict]:
    try:
        data = json.loads(rec.items_json or "[]")
        return data if isinstance(data, list) else []
    except Exception:
        return []


def estimate_recurring_total_paise(rec: RecurringInvoice) -> int:
    items = parse_recurring_items(rec)
    subtotal_paise = 0
    slab_pairs: list[tuple[int, float]] = []
    for it in items:
        qty = max(0.01, float(it.get("quantity", 1.0) or 1.0))
        unit_price_paise = parse_rupees_to_paise(it.get("unit_price", "0"))
        tax_rate = max(0.0, min(100.0, float(it.get("tax_rate", 0.0) or 0.0)))
        amt_paise = int(round(qty * unit_price_paise))
        subtotal_paise += amt_paise
        slab_pairs.append((amt_paise, tax_rate))
    tax_paise = compute_slab_tax_paise(slab_pairs)
    return max(0, subtotal_paise + tax_paise - (rec.discount_paise or 0))


def run_recurring_invoice(
    db: Session,
    rec: RecurringInvoice,
    *,
    run_date: date | None = None,
    trigger: str = "manual",
) -> Invoice | None:
    """Generate a single DRAFT invoice for rec.next_run_date, guaranteed duplicate-free across restarts."""
    period_date = rec.next_run_date
    existing_run = db.scalar(
        select(RecurringInvoiceRun.id).where(
            RecurringInvoiceRun.recurring_invoice_id == rec.id,
            RecurringInvoiceRun.scheduled_date == period_date,
        )
    )
    if existing_run is not None:
        # Advance cursor past already-generated period so subsequent ticks don't stall
        rec.next_run_date = advance_run_date(period_date, rec.frequency)
        if rec.end_date is not None and rec.next_run_date > rec.end_date:
            rec.is_active = False
        db.commit()
        return None

    issue_d = run_date or date.today()
    due_d = issue_d + timedelta(days=max(0, int(rec.due_days or 15)))
    inv_num = generate_invoice_number(db, rec.user_id)

    cust = rec.customer or db.get(Customer, rec.customer_id)
    cust_name = cust.name if cust else "Customer"

    # SAFETY RULE: Recurring invoices are ALWAYS created as Drafts.
    inv = Invoice(
        user_id=rec.user_id,
        customer_id=rec.customer_id,
        invoice_number=inv_num,
        issue_date=issue_d,
        due_date=due_d,
        discount_paise=max(0, int(rec.discount_paise or 0)),
        notes=(rec.notes or f"Generated from recurring template '{rec.template_name}' ({rec.frequency})."),
        share_token=secrets.token_urlsafe(16),
        is_draft=True,
        direction="sales",
    )

    for it in parse_recurring_items(rec):
        desc = str(it.get("description", "")).strip()
        if not desc:
            continue
        inv.items.append(
            InvoiceItem(
                description=desc,
                quantity=max(0.01, float(it.get("quantity", 1.0) or 1.0)),
                unit_price=parse_rupees_to_paise(it.get("unit_price", "0")),
                tax_rate=max(0.0, min(100.0, float(it.get("tax_rate", 0.0) or 0.0))),
                category=(str(it.get("category", "")).strip() or None),
            )
        )

    db.add(inv)
    db.flush()

    run_entry = RecurringInvoiceRun(
        recurring_invoice_id=rec.id,
        scheduled_date=period_date,
        invoice_id=inv.id,
        trigger=trigger,
    )
    db.add(run_entry)

    rec.last_run_at = utcnow()
    rec.last_invoice_id = inv.id
    rec.run_count = int(rec.run_count or 0) + 1
    next_dt = advance_run_date(
        period_date if trigger == "scheduled" else max(period_date, issue_d),
        rec.frequency,
    )
    rec.next_run_date = next_dt
    if rec.end_date is not None and rec.next_run_date > rec.end_date:
        rec.is_active = False

    log_activity(
        db,
        rec.user_id,
        "recurring_created",
        f"Recurring draft {inv.invoice_number} created for {cust_name}",
        detail=f"Template: {rec.template_name} ({rec.frequency}, {trigger}, period {period_date.isoformat()})",
        link_url=f"/invoices/{inv.id}",
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    db.refresh(inv)
    return inv


def process_due_recurring_invoices(
    db: Session,
    *,
    today: date | None = None,
    max_periods_per_template: int = 52,
) -> list[Invoice]:
    """Run all active recurring templates whose next_run_date <= today, catching up missed periods."""
    ref_day = today or date.today()
    due_templates = db.scalars(
        select(RecurringInvoice)
        .where(RecurringInvoice.is_active.is_(True), RecurringInvoice.next_run_date <= ref_day)
        .options(selectinload(RecurringInvoice.customer))
        .order_by(RecurringInvoice.next_run_date.asc(), RecurringInvoice.id.asc())
    ).all()

    created: list[Invoice] = []
    for rec in due_templates:
        periods = 0
        while rec.is_active and rec.next_run_date <= ref_day and periods < max_periods_per_template:
            if rec.end_date is not None and rec.next_run_date > rec.end_date:
                rec.is_active = False
                db.commit()
                break
            prev_period = rec.next_run_date
            inv = run_recurring_invoice(db, rec, run_date=prev_period, trigger="scheduled")
            if inv is not None:
                created.append(inv)
            db.refresh(rec)
            periods += 1
            if rec.next_run_date <= prev_period:
                # Defensive guard so a malformed cursor can never loop forever
                break
    return created
