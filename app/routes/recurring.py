"""Routes for managing recurring invoice templates (weekly, monthly, quarterly)."""

import json
from datetime import date

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.auth import add_flash, get_current_user, require_csrf
from app.database import get_db
from app.models import Customer, RecurringInvoice, User
from app.routes.dashboard import render_app_page
from app.services.invoice_service import parse_rupees_to_paise
from app.services.recurring_service import (
    VALID_FREQUENCIES,
    estimate_recurring_total_paise,
    parse_recurring_items,
    run_recurring_invoice,
)

router = APIRouter(prefix="/recurring", tags=["recurring"])


def _parse_date(raw: str | None, fallback: date | None = None) -> date | None:
    if not raw or not raw.strip():
        return fallback
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        return fallback


@router.get("", response_class=HTMLResponse)
def list_recurring(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    templates_list = db.scalars(
        select(RecurringInvoice)
        .where(RecurringInvoice.user_id == user.id)
        .options(selectinload(RecurringInvoice.customer), selectinload(RecurringInvoice.last_invoice))
        .order_by(RecurringInvoice.is_active.desc(), RecurringInvoice.next_run_date.asc(), RecurringInvoice.id.desc())
    ).all()
    customers = db.scalars(
        select(Customer).where(Customer.user_id == user.id).order_by(Customer.name.asc())
    ).all()

    rows = [
        {
            "rec": r,
            "line_items": parse_recurring_items(r),
            "estimated_total_paise": estimate_recurring_total_paise(r),
        }
        for r in templates_list
    ]

    return render_app_page(
        request,
        "recurring/list.html",
        user,
        active_nav="recurring",
        context={
            "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}, {"label": "Recurring Invoices"}],
            "rows": rows,
            "customers": customers,
            "today_iso": date.today().isoformat(),
            "default_tax_rate": user.default_tax_rate,
        },
    )


@router.post("", dependencies=[Depends(require_csrf)])
async def create_recurring(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    form = await request.form()
    template_name = str(form.get("template_name", "")).strip()
    cust_raw = str(form.get("customer_id", "")).strip()
    frequency = str(form.get("frequency", "monthly")).strip().lower()
    if frequency not in VALID_FREQUENCIES:
        frequency = "monthly"

    start_d = _parse_date(str(form.get("start_date", "")), date.today()) or date.today()
    end_d = _parse_date(str(form.get("end_date", "")), None)
    if end_d is not None and end_d < start_d:
        resp = RedirectResponse(url="/recurring", status_code=303)
        add_flash(resp, "End date cannot be earlier than start date.", "error")
        return resp

    try:
        due_days = max(0, min(365, int(str(form.get("due_days", "15") or "15"))))
    except ValueError:
        due_days = 15

    discount_paise = parse_rupees_to_paise(str(form.get("discount_rupees", "0")))
    notes = str(form.get("notes", "")).strip() or None
    auto_finalize = False  # Always create recurring invoices safely as Drafts

    customer = (
        db.scalar(select(Customer).where(Customer.id == int(cust_raw), Customer.user_id == user.id))
        if cust_raw.isdigit()
        else None
    )

    descriptions = [str(x) for x in form.getlist("item_description")]
    quantities = [str(x) for x in form.getlist("item_quantity")]
    prices = [str(x) for x in form.getlist("item_price")]
    taxes = [str(x) for x in form.getlist("item_tax")]

    items_list: list[dict] = []
    for idx, desc in enumerate(descriptions):
        clean_desc = desc.strip()
        if not clean_desc:
            continue
        try:
            qty = max(0.01, float(quantities[idx])) if idx < len(quantities) and quantities[idx] else 1.0
        except ValueError:
            qty = 1.0
        rate_paise = parse_rupees_to_paise(prices[idx] if idx < len(prices) else "0")
        try:
            tax_rate = float(taxes[idx]) if idx < len(taxes) and taxes[idx] != "" else user.default_tax_rate
        except ValueError:
            tax_rate = user.default_tax_rate
        tax_rate = max(0.0, min(100.0, tax_rate))
        items_list.append(
            {
                "description": clean_desc,
                "quantity": qty,
                "unit_price": f"{rate_paise / 100:.2f}",
                "tax_rate": tax_rate,
            }
        )

    if not template_name or not customer or not items_list:
        resp = RedirectResponse(url="/recurring", status_code=303)
        add_flash(resp, "Template name, customer, and at least one item are required.", "error")
        return resp

    rec = RecurringInvoice(
        user_id=user.id,
        customer_id=customer.id,
        template_name=template_name,
        frequency=frequency,
        start_date=start_d,
        end_date=end_d,
        next_run_date=start_d,
        due_days=due_days,
        items_json=json.dumps(items_list),
        discount_paise=discount_paise,
        notes=notes,
        is_active=True,
        auto_finalize=auto_finalize,
    )
    db.add(rec)
    db.commit()

    resp = RedirectResponse(url="/recurring", status_code=303)
    add_flash(resp, f"Created recurring template '{rec.template_name}' ({rec.frequency}).", "success")
    return resp


@router.post("/{rec_id}/toggle", dependencies=[Depends(require_csrf)])
def toggle_recurring(
    rec_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rec = db.scalar(
        select(RecurringInvoice).where(RecurringInvoice.id == rec_id, RecurringInvoice.user_id == user.id)
    )
    if not rec:
        resp = RedirectResponse(url="/recurring", status_code=303)
        add_flash(resp, "Recurring template not found.", "error")
        return resp

    rec.is_active = not bool(rec.is_active)
    db.commit()
    state = "resumed" if rec.is_active else "paused"
    resp = RedirectResponse(url="/recurring", status_code=303)
    add_flash(resp, f"Template '{rec.template_name}' {state}.", "info")
    return resp


@router.post("/{rec_id}/run-now", dependencies=[Depends(require_csrf)])
def run_recurring_now(
    rec_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rec = db.scalar(
        select(RecurringInvoice)
        .where(RecurringInvoice.id == rec_id, RecurringInvoice.user_id == user.id)
        .options(selectinload(RecurringInvoice.customer))
    )
    if not rec:
        resp = RedirectResponse(url="/recurring", status_code=303)
        add_flash(resp, "Recurring template not found.", "error")
        return resp

    inv = run_recurring_invoice(db, rec, trigger="manual")
    resp = RedirectResponse(url="/recurring", status_code=303)
    if inv is None:
        add_flash(resp, f"This scheduled period for '{rec.template_name}' was already generated — duplicate skipped.", "info")
    else:
        add_flash(resp, f"Generated draft {inv.invoice_number} from '{rec.template_name}'.", "success")
    return resp


@router.post("/{rec_id}/delete", dependencies=[Depends(require_csrf)])
def delete_recurring(
    rec_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    rec = db.scalar(
        select(RecurringInvoice).where(RecurringInvoice.id == rec_id, RecurringInvoice.user_id == user.id)
    )
    if not rec:
        resp = RedirectResponse(url="/recurring", status_code=303)
        add_flash(resp, "Recurring template not found.", "error")
        return resp

    name = rec.template_name
    db.delete(rec)
    db.commit()
    resp = RedirectResponse(url="/recurring", status_code=303)
    add_flash(resp, f"Deleted recurring template '{name}'.", "success")
    return resp
