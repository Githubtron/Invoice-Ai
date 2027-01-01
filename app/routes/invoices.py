import json
import secrets
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.auth import add_flash, get_current_user, require_csrf
from app.config import get_base_url
from app.database import get_db
from app.mockpay.provider import MockPayProvider
from app.models import Customer, Invoice, Item, PaymentAttempt, PaymentOrder, ScanRecord, User
from app.routes.dashboard import render_app_page
from app.services.invoice_service import (
    build_invoice_items_from_lists,
    generate_invoice_number,
    load_user_invoices,
    parse_rupees_to_paise,
    parse_signed_round_off_to_paise,
    record_manual_payment,
)
from app.services.payment_service import refund_via_provider
from app.services.pdf_service import generate_invoice_pdf

router = APIRouter(prefix="/invoices", tags=["invoices"])

FILTER_COOKIE = "invoices_filter_qs"
PAGE_SIZE = 12


def _parse_date(raw: str | None, fallback: date) -> date:
    if not raw:
        return fallback
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        return fallback


def _get_user_invoice(db: Session, user_id: int, invoice_id: int) -> Invoice | None:
    return db.scalar(
        select(Invoice)
        .where(Invoice.id == invoice_id, Invoice.user_id == user_id)
        .options(
            selectinload(Invoice.customer),
            selectinload(Invoice.items),
            selectinload(Invoice.payment_orders)
            .selectinload(PaymentOrder.attempts)
            .selectinload(PaymentAttempt.refunds),
        )
    )


def _builder_context(
    db: Session,
    user: User,
    invoice: Invoice | None = None,
    prefill_customer_id: int | None = None,
    error: str | None = None,
) -> dict:
    customers = db.scalars(
        select(Customer).where(Customer.user_id == user.id).order_by(Customer.name.asc())
    ).all()
    catalogue_items = db.scalars(
        select(Item).where(Item.user_id == user.id).order_by(Item.name.asc())
    ).all()

    customers_data = [
        {"id": c.id, "name": c.name, "phone": c.phone or "", "gst_number": c.gst_number or ""}
        for c in customers
    ]
    catalogue_data = [
        {
            "id": it.id,
            "name": it.name,
            "description": it.description or it.name,
            "price_rupees": f"{it.default_price / 100:.2f}",
            "tax_rate": it.tax_rate,
            "unit": it.unit,
        }
        for it in catalogue_items
    ]

    if invoice:
        selected_cid = invoice.customer_id
        inv_number = invoice.invoice_number
        issue_date = invoice.issue_date.isoformat()
        due_date = invoice.due_date.isoformat()
        discount_rupees = f"{(invoice.discount_paise or 0) / 100:.2f}"
        round_off_rupees = f"{(invoice.round_off_paise or 0) / 100:.2f}"
        notes = invoice.notes or ""
        lines_data = [
            {
                "description": ln.description,
                "quantity": ln.quantity,
                "unit_price": f"{ln.unit_price / 100:.2f}",
                "tax_rate": ln.tax_rate,
                "category": ln.category or "",
            }
            for ln in invoice.items
        ]
    else:
        selected_cid = prefill_customer_id or (customers[0].id if len(customers) == 1 else "")
        inv_number = generate_invoice_number(db, user.id)
        today = date.today()
        issue_date = today.isoformat()
        due_date = (today + timedelta(days=15)).isoformat()
        discount_rupees = "0.00"
        round_off_rupees = "0.00"
        notes = "Thank you for your business. Please pay by the due date."
        lines_data = [
            {
                "description": "",
                "quantity": 1,
                "unit_price": "",
                "tax_rate": user.default_tax_rate,
                "category": "",
            }
        ]

    return {
        "invoice": invoice,
        "customers_json": json.dumps(customers_data),
        "catalogue_json": json.dumps(catalogue_data),
        "lines_json": json.dumps(lines_data),
        "selected_customer_id": selected_cid,
        "invoice_number": inv_number,
        "issue_date": issue_date,
        "due_date": due_date,
        "discount_rupees": discount_rupees,
        "round_off_rupees": round_off_rupees,
        "notes": notes,
        "default_tax_rate": user.default_tax_rate,
        "error": error,
    }


@router.get("", response_class=HTMLResponse)
def list_invoices(
    request: Request,
    status: str = "",
    customer_id: str = "",
    date_from: str = "",
    date_to: str = "",
    q: str = "",
    sort: str = "newest",
    page: int = 1,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    all_invoices = load_user_invoices(db, user.id)
    customers = db.scalars(
        select(Customer).where(Customer.user_id == user.id).order_by(Customer.name.asc())
    ).all()

    filtered = []
    q_clean = q.strip().lower()
    cid_int = int(customer_id) if customer_id.isdigit() else None
    d_from = _parse_date(date_from, date.min) if date_from else None
    d_to = _parse_date(date_to, date.max) if date_to else None

    for inv in all_invoices:
        st = inv.status
        if status == "unpaid_all":
            if st not in ("unpaid", "partially_paid", "overdue"):
                continue
        elif status and st != status:
            continue

        if cid_int is not None and inv.customer_id != cid_int:
            continue
        if d_from and inv.issue_date < d_from:
            continue
        if d_to and inv.issue_date > d_to:
            continue
        if q_clean:
            cust_name = inv.customer.name.lower() if inv.customer else ""
            if q_clean not in inv.invoice_number.lower() and q_clean not in cust_name:
                continue
        filtered.append(inv)

    if sort == "oldest":
        filtered.sort(key=lambda i: (i.issue_date, i.id))
    elif sort == "due_soon":
        filtered.sort(key=lambda i: (i.due_date, i.id))
    elif sort == "amount_high":
        filtered.sort(key=lambda i: i.total_paise, reverse=True)
    elif sort == "amount_low":
        filtered.sort(key=lambda i: i.total_paise)
    else:
        filtered.sort(key=lambda i: (i.issue_date, i.id), reverse=True)

    total_count = len(filtered)
    total_pages = max(1, (total_count + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, total_pages))
    start = (page - 1) * PAGE_SIZE
    page_items = filtered[start : start + PAGE_SIZE]

    qs_params = {
        k: v
        for k, v in {
            "status": status,
            "customer_id": customer_id,
            "date_from": date_from,
            "date_to": date_to,
            "q": q,
            "sort": sort if sort != "newest" else "",
            "page": str(page) if page > 1 else "",
        }.items()
        if v
    }
    current_qs = urlencode(qs_params)
    current_list_url = f"/invoices?{current_qs}" if current_qs else "/invoices"

    resp = render_app_page(
        request,
        "invoices/list.html",
        user,
        active_nav="invoices",
        context={
            "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}, {"label": "Invoices"}],
            "invoices": page_items,
            "customers": customers,
            "total_count": total_count,
            "page": page,
            "total_pages": total_pages,
            "filters": {
                "status": status,
                "customer_id": customer_id,
                "date_from": date_from,
                "date_to": date_to,
                "q": q,
                "sort": sort,
            },
            "current_qs": current_qs,
            "current_list_url": current_list_url,
            "base_qs_no_page": urlencode({k: v for k, v in qs_params.items() if k != "page"}),
        },
    )
    resp.set_cookie(key=FILTER_COOKIE, value=current_qs, max_age=3600, httponly=True, samesite="lax")
    return resp


@router.post("/bulk", dependencies=[Depends(require_csrf)])
async def bulk_action(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    form = await request.form()
    action = str(form.get("action", "")).strip()
    raw_ids = form.getlist("invoice_ids")
    ids = [int(x) for x in raw_ids if str(x).isdigit()]
    back_qs = request.cookies.get(FILTER_COOKIE, "")
    target_url = f"/invoices?{back_qs}" if back_qs else "/invoices"

    if not ids:
        resp = RedirectResponse(url=target_url, status_code=303)
        add_flash(resp, "Select at least one invoice first.", "warning")
        return resp

    invoices = db.scalars(
        select(Invoice)
        .where(Invoice.user_id == user.id, Invoice.id.in_(ids))
        .options(
            selectinload(Invoice.items),
            selectinload(Invoice.payment_orders)
            .selectinload(PaymentOrder.attempts)
            .selectinload(PaymentAttempt.refunds),
        )
    ).all()

    count = 0
    if action == "publish":
        for inv in invoices:
            if inv.is_draft:
                inv.is_draft = False
                count += 1
        db.commit()
        msg = f"Finalized {count} draft invoice(s)."
    elif action == "mark_paid":
        for inv in invoices:
            if inv.is_draft:
                inv.is_draft = False
            bal = inv.balance_due_paise
            if bal > 0:
                record_manual_payment(db, inv, bal, method="manual", reference="Bulk mark paid")
                count += 1
        db.commit()
        msg = f"Marked {count} invoice(s) as paid."
    elif action == "delete_drafts":
        for inv in invoices:
            if inv.is_draft:
                db.delete(inv)
                count += 1
        db.commit()
        msg = f"Deleted {count} draft invoice(s)."
    else:
        msg = "No valid bulk action selected."

    resp = RedirectResponse(url=target_url, status_code=303)
    add_flash(resp, msg, "success" if count > 0 else "info")
    return resp


@router.post("/quick-add", response_class=HTMLResponse, dependencies=[Depends(require_csrf)])
def quick_add_invoice_from_text(
    request: Request,
    prompt_text: str = Form(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.services.quick_add_service import preview_draft_from_text

    try:
        preview = preview_draft_from_text(db, user, prompt_text)
    except ValueError as exc:
        resp = RedirectResponse(url="/dashboard", status_code=303)
        add_flash(resp, str(exc), "error")
        return resp

    return render_app_page(
        request,
        "invoices/quick_add_preview.html",
        user,
        active_nav="dashboard",
        context={
            "breadcrumbs": [
                {"label": "Dashboard", "href": "/dashboard"},
                {"label": "Quick-Add Preview"},
            ],
            "preview": preview,
        },
    )


@router.post("/quick-add/confirm", dependencies=[Depends(require_csrf)])
async def quick_add_confirm_draft(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.services.activity_service import log_activity

    form = await request.form()
    cust_raw = str(form.get("customer_id", "")).strip()
    new_cust_name = str(form.get("new_customer_name", "")).strip()
    prompt_text = str(form.get("prompt_text", "")).strip()
    issue_d = _parse_date(str(form.get("issue_date", "")), date.today())
    due_d = _parse_date(str(form.get("due_date", "")), issue_d + timedelta(days=15))
    discount_paise = parse_rupees_to_paise(str(form.get("discount_rupees", "0")))
    direction_raw = str(form.get("direction", "sales")).strip().lower()
    direction = direction_raw if direction_raw in ("sales", "purchase") else "sales"
    notes = str(form.get("notes", "")).strip() or None

    descriptions = [str(x) for x in form.getlist("item_description")]
    quantities = [str(x) for x in form.getlist("item_quantity")]
    prices = [str(x) for x in form.getlist("item_price")]
    taxes = [str(x) for x in form.getlist("item_tax")]
    categories = [str(x) for x in form.getlist("item_category")]
    items = build_invoice_items_from_lists(
        descriptions, quantities, prices, taxes, categories, default_tax=user.default_tax_rate
    )

    customer = (
        db.scalar(select(Customer).where(Customer.id == int(cust_raw), Customer.user_id == user.id))
        if cust_raw.isdigit()
        else None
    )
    created_cust = False
    if customer is None and new_cust_name:
        customer = Customer(user_id=user.id, name=new_cust_name)
        db.add(customer)
        db.flush()
        created_cust = True

    if customer is None or not items:
        resp = RedirectResponse(url="/dashboard", status_code=303)
        add_flash(resp, "Please choose or enter a customer and at least one item.", "error")
        return resp

    inv = Invoice(
        user_id=user.id,
        customer_id=customer.id,
        invoice_number=generate_invoice_number(db, user.id),
        issue_date=issue_d,
        due_date=due_d,
        discount_paise=discount_paise,
        notes=notes or (f'Created as draft from quick-add: "{prompt_text}"' if prompt_text else None),
        share_token=secrets.token_urlsafe(16),
        is_draft=True,  # Always draft until user finalizes
        direction=direction,
    )
    for ln in items:
        inv.items.append(ln)
    db.add(inv)
    db.flush()

    log_activity(
        db,
        user.id,
        "quick_add_created",
        f"Quick-add draft {inv.invoice_number} created for {customer.name}",
        detail=(f'From text: "{prompt_text[:120]}"' if prompt_text else None),
        link_url=f"/invoices/{inv.id}",
    )
    db.commit()
    db.refresh(inv)

    cust_note = " (new customer added)" if created_cust else ""
    resp = RedirectResponse(url=f"/invoices/{inv.id}", status_code=303)
    add_flash(resp, f"Saved draft {inv.invoice_number}{cust_note}. Review and finalize when ready.", "success")
    return resp


@router.get("/new", response_class=HTMLResponse)
def new_invoice_page(
    request: Request,
    customer_id: int | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ctx = _builder_context(db, user, prefill_customer_id=customer_id)
    ctx["breadcrumbs"] = [
        {"label": "Dashboard", "href": "/dashboard"},
        {"label": "Invoices", "href": "/invoices"},
        {"label": "New Invoice"},
    ]
    return render_app_page(request, "invoices/form.html", user, active_nav="invoices", context=ctx)


@router.post("", response_class=HTMLResponse, dependencies=[Depends(require_csrf)])
async def create_invoice(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    form = await request.form()
    draft_id_raw = str(form.get("draft_id", "")).strip()
    cust_raw = str(form.get("customer_id", "")).strip()
    inv_number = str(form.get("invoice_number", "")).strip() or generate_invoice_number(db, user.id)
    issue_d = _parse_date(str(form.get("issue_date", "")), date.today())
    due_d = _parse_date(str(form.get("due_date", "")), issue_d + timedelta(days=15))
    discount_paise = parse_rupees_to_paise(str(form.get("discount_rupees", "0")))
    round_off_paise = parse_signed_round_off_to_paise(str(form.get("round_off_rupees", "0")))
    notes = str(form.get("notes", "")).strip() or None
    action = str(form.get("action", "publish")).strip()
    scan_record_raw = str(form.get("scan_record_id", "")).strip()
    direction_raw = str(form.get("direction", "sales")).strip().lower()
    direction = direction_raw if direction_raw in ("sales", "purchase") else "sales"

    descriptions = [str(x) for x in form.getlist("item_description")]
    quantities = [str(x) for x in form.getlist("item_quantity")]
    prices = [str(x) for x in form.getlist("item_price")]
    taxes = [str(x) for x in form.getlist("item_tax")]
    categories = [str(x) for x in form.getlist("item_category")]

    items = build_invoice_items_from_lists(
        descriptions, quantities, prices, taxes, categories, default_tax=user.default_tax_rate
    )

    customer = (
        db.scalar(select(Customer).where(Customer.id == int(cust_raw), Customer.user_id == user.id))
        if cust_raw.isdigit()
        else None
    )

    if not customer or not items:
        err = "Please select a customer and add at least one line item."
        ctx = _builder_context(db, user, error=err)
        ctx["breadcrumbs"] = [
            {"label": "Dashboard", "href": "/dashboard"},
            {"label": "Invoices", "href": "/invoices"},
            {"label": "New Invoice"},
        ]
        return render_app_page(request, "invoices/form.html", user, active_nav="invoices", context=ctx, status_code=400)

    # Remember last tax rate used
    if items:
        user.default_tax_rate = items[-1].tax_rate

    inv: Invoice | None = None
    if draft_id_raw.isdigit():
        inv = _get_user_invoice(db, user.id, int(draft_id_raw))

    if inv is None:
        # Ensure invoice number is unique
        exists = db.scalar(select(Invoice.id).where(Invoice.invoice_number == inv_number))
        if exists:
            inv_number = generate_invoice_number(db, user.id)
        inv = Invoice(
            user_id=user.id,
            customer_id=customer.id,
            invoice_number=inv_number,
            share_token=secrets.token_urlsafe(16),
        )
        db.add(inv)

    inv.customer_id = customer.id
    inv.invoice_number = inv_number
    inv.issue_date = issue_d
    inv.due_date = due_d
    inv.discount_paise = discount_paise
    inv.round_off_paise = round_off_paise
    inv.notes = notes
    inv.direction = direction
    inv.is_draft = action == "draft"
    inv.items.clear()
    for ln in items:
        inv.items.append(ln)

    db.flush()
    if scan_record_raw.isdigit():
        sr = db.scalar(
            select(ScanRecord).where(ScanRecord.id == int(scan_record_raw), ScanRecord.user_id == user.id)
        )
        if sr:
            inv.created_from_scan = True
            sr.invoice_id = inv.id
            sr.direction = direction
            sr.status = "reviewed_saved"

    db.commit()
    db.refresh(inv)

    resp = RedirectResponse(url=f"/invoices/{inv.id}", status_code=303)
    msg = "Draft saved." if inv.is_draft else f"Invoice {inv.invoice_number} created!"
    add_flash(resp, msg, "success")
    return resp


@router.post("/autosave", dependencies=[Depends(require_csrf)])
async def autosave_invoice(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    form = await request.form()
    draft_id_raw = str(form.get("draft_id", "")).strip()
    cust_raw = str(form.get("customer_id", "")).strip()
    if not cust_raw.isdigit():
        return JSONResponse({"saved": False, "reason": "Select a customer first"})

    customer = db.scalar(select(Customer).where(Customer.id == int(cust_raw), Customer.user_id == user.id))
    if not customer:
        return JSONResponse({"saved": False, "reason": "Customer not found"})

    descriptions = [str(x) for x in form.getlist("item_description")]
    quantities = [str(x) for x in form.getlist("item_quantity")]
    prices = [str(x) for x in form.getlist("item_price")]
    taxes = [str(x) for x in form.getlist("item_tax")]
    categories = [str(x) for x in form.getlist("item_category")]
    items = build_invoice_items_from_lists(
        descriptions, quantities, prices, taxes, categories, default_tax=user.default_tax_rate
    )
    if not items:
        return JSONResponse({"saved": False, "reason": "Add an item first"})

    inv: Invoice | None = None
    if draft_id_raw.isdigit():
        inv = _get_user_invoice(db, user.id, int(draft_id_raw))

    if inv is not None and not inv.is_draft:
        return JSONResponse({"saved": False, "reason": "Published invoices require Save"})

    inv_number = str(form.get("invoice_number", "")).strip() or generate_invoice_number(db, user.id)
    if inv is None:
        exists = db.scalar(select(Invoice.id).where(Invoice.invoice_number == inv_number))
        if exists:
            inv_number = generate_invoice_number(db, user.id)
        inv = Invoice(
            user_id=user.id,
            customer_id=customer.id,
            invoice_number=inv_number,
            share_token=secrets.token_urlsafe(16),
            is_draft=True,
        )
        db.add(inv)

    inv.customer_id = customer.id
    inv.issue_date = _parse_date(str(form.get("issue_date", "")), date.today())
    inv.due_date = _parse_date(str(form.get("due_date", "")), inv.issue_date + timedelta(days=15))
    inv.discount_paise = parse_rupees_to_paise(str(form.get("discount_rupees", "0")))
    inv.round_off_paise = parse_signed_round_off_to_paise(str(form.get("round_off_rupees", "0")))
    inv.notes = str(form.get("notes", "")).strip() or None
    inv.items.clear()
    for ln in items:
        inv.items.append(ln)

    db.commit()
    db.refresh(inv)
    return {
        "saved": True,
        "draft_id": inv.id,
        "saved_at": datetime.now().strftime("%H:%M:%S"),
    }


@router.get("/{invoice_id}", response_class=HTMLResponse)
def invoice_detail(
    request: Request,
    invoice_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    inv = _get_user_invoice(db, user.id, invoice_id)
    if not inv:
        return request.app.state.templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    back_qs = request.cookies.get(FILTER_COOKIE, "")
    back_url = f"/invoices?{back_qs}" if back_qs else "/invoices"

    if not inv.share_token:
        inv.share_token = secrets.token_urlsafe(16)
        db.commit()

    base_url = get_base_url(request)
    pay_url = f"{base_url}/pay/{inv.share_token}"
    wa_text = (
        f"Hello {inv.customer.name}, here is your invoice {inv.invoice_number} "
        f"from {user.business_name or user.name} for ₹{inv.balance_due_paise / 100:,.2f}. "
        f"View & pay here: {pay_url}"
    )
    wa_link = f"https://wa.me/?text={quote(wa_text)}"

    attempts = []
    for order in inv.payment_orders:
        for attempt in order.attempts:
            attempts.append(attempt)
    attempts.sort(key=lambda a: a.created_at, reverse=True)

    scan_record = db.scalar(
        select(ScanRecord)
        .where(ScanRecord.invoice_id == inv.id, ScanRecord.user_id == user.id)
        .order_by(ScanRecord.id.desc())
    )

    return render_app_page(
        request,
        "invoices/detail.html",
        user,
        active_nav="invoices",
        context={
            "breadcrumbs": [
                {"label": "Dashboard", "href": "/dashboard"},
                {"label": "Invoices", "href": back_url},
                {"label": inv.invoice_number},
            ],
            "invoice": inv,
            "attempts": attempts,
            "scan_record": scan_record,
            "back_url": back_url,
            "pay_url": pay_url,
            "wa_link": wa_link,
        },
    )


@router.post("/{invoice_id}/toggle-direction", dependencies=[Depends(require_csrf)])
def toggle_invoice_direction(
    invoice_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    inv = _get_user_invoice(db, user.id, invoice_id)
    if not inv:
        return RedirectResponse(url="/invoices", status_code=303)
    inv.direction = "purchase" if inv.direction == "sales" else "sales"
    sr = db.scalar(
        select(ScanRecord).where(ScanRecord.invoice_id == inv.id, ScanRecord.user_id == user.id)
    )
    if sr:
        sr.direction = inv.direction
    db.commit()
    resp = RedirectResponse(url=f"/invoices/{inv.id}", status_code=303)
    add_flash(
        resp,
        f"Switched {inv.invoice_number} to {'Sales (Issued)' if inv.direction == 'sales' else 'Purchase (Received)'}.",
        "info",
    )
    return resp


@router.get("/{invoice_id}/edit", response_class=HTMLResponse)
def edit_invoice_page(
    request: Request,
    invoice_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    inv = _get_user_invoice(db, user.id, invoice_id)
    if not inv:
        return request.app.state.templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    ctx = _builder_context(db, user, invoice=inv)
    ctx["breadcrumbs"] = [
        {"label": "Dashboard", "href": "/dashboard"},
        {"label": "Invoices", "href": "/invoices"},
        {"label": inv.invoice_number, "href": f"/invoices/{inv.id}"},
        {"label": "Edit"},
    ]
    return render_app_page(request, "invoices/form.html", user, active_nav="invoices", context=ctx)


@router.post("/{invoice_id}/edit", response_class=HTMLResponse, dependencies=[Depends(require_csrf)])
async def update_invoice(
    request: Request,
    invoice_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    inv = _get_user_invoice(db, user.id, invoice_id)
    if not inv:
        return request.app.state.templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    form = await request.form()
    cust_raw = str(form.get("customer_id", "")).strip()
    inv_number = str(form.get("invoice_number", "")).strip() or inv.invoice_number
    issue_d = _parse_date(str(form.get("issue_date", "")), inv.issue_date)
    due_d = _parse_date(str(form.get("due_date", "")), inv.due_date)
    discount_paise = parse_rupees_to_paise(str(form.get("discount_rupees", "0")))
    round_off_paise = parse_signed_round_off_to_paise(str(form.get("round_off_rupees", "0")))
    notes = str(form.get("notes", "")).strip() or None
    action = str(form.get("action", "save")).strip()

    descriptions = [str(x) for x in form.getlist("item_description")]
    quantities = [str(x) for x in form.getlist("item_quantity")]
    prices = [str(x) for x in form.getlist("item_price")]
    taxes = [str(x) for x in form.getlist("item_tax")]
    categories = [str(x) for x in form.getlist("item_category")]
    items = build_invoice_items_from_lists(
        descriptions, quantities, prices, taxes, categories, default_tax=user.default_tax_rate
    )

    customer = (
        db.scalar(select(Customer).where(Customer.id == int(cust_raw), Customer.user_id == user.id))
        if cust_raw.isdigit()
        else None
    )
    if not customer or not items:
        ctx = _builder_context(db, user, invoice=inv, error="Customer and at least one item are required.")
        ctx["breadcrumbs"] = [
            {"label": "Dashboard", "href": "/dashboard"},
            {"label": "Invoices", "href": "/invoices"},
            {"label": inv.invoice_number, "href": f"/invoices/{inv.id}"},
            {"label": "Edit"},
        ]
        return render_app_page(request, "invoices/form.html", user, active_nav="invoices", context=ctx, status_code=400)

    if inv_number != inv.invoice_number:
        conflict = db.scalar(select(Invoice.id).where(Invoice.invoice_number == inv_number, Invoice.id != inv.id))
        if conflict:
            ctx = _builder_context(db, user, invoice=inv, error=f"Invoice number '{inv_number}' is already in use.")
            ctx["breadcrumbs"] = [
                {"label": "Dashboard", "href": "/dashboard"},
                {"label": "Invoices", "href": "/invoices"},
                {"label": inv.invoice_number, "href": f"/invoices/{inv.id}"},
                {"label": "Edit"},
            ]
            return render_app_page(request, "invoices/form.html", user, active_nav="invoices", context=ctx, status_code=400)

    inv.customer_id = customer.id
    inv.invoice_number = inv_number
    inv.issue_date = issue_d
    inv.due_date = due_d
    inv.discount_paise = discount_paise
    inv.round_off_paise = round_off_paise
    inv.notes = notes
    if action == "draft":
        inv.is_draft = True
    elif action == "publish":
        inv.is_draft = False

    inv.items.clear()
    for ln in items:
        inv.items.append(ln)

    db.commit()

    resp = RedirectResponse(url=f"/invoices/{inv.id}", status_code=303)
    add_flash(resp, f"Updated invoice {inv.invoice_number}.", "success")
    return resp


@router.post("/{invoice_id}/publish", dependencies=[Depends(require_csrf)])
def publish_invoice(
    invoice_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    inv = _get_user_invoice(db, user.id, invoice_id)
    if not inv:
        return RedirectResponse(url="/invoices", status_code=303)

    inv.is_draft = False
    db.commit()
    resp = RedirectResponse(url=f"/invoices/{inv.id}", status_code=303)
    add_flash(resp, f"Invoice {inv.invoice_number} finalized and ready to share.", "success")
    return resp


@router.post("/{invoice_id}/duplicate", dependencies=[Depends(require_csrf)])
def duplicate_invoice(
    invoice_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    orig = _get_user_invoice(db, user.id, invoice_id)
    if not orig:
        return RedirectResponse(url="/invoices", status_code=303)

    today = date.today()
    copy_inv = Invoice(
        user_id=user.id,
        customer_id=orig.customer_id,
        invoice_number=generate_invoice_number(db, user.id),
        issue_date=today,
        due_date=today + timedelta(days=15),
        discount_paise=orig.discount_paise,
        round_off_paise=orig.round_off_paise,
        notes=orig.notes,
        share_token=secrets.token_urlsafe(16),
        is_draft=True,
    )
    for item in orig.items:
        copy_inv.items.append(
            item.__class__(
                description=item.description,
                quantity=item.quantity,
                unit_price=item.unit_price,
                tax_rate=item.tax_rate,
                category=item.category,
            )
        )
    db.add(copy_inv)
    db.commit()
    db.refresh(copy_inv)

    resp = RedirectResponse(url=f"/invoices/{copy_inv.id}/edit", status_code=303)
    add_flash(resp, f"Duplicated {orig.invoice_number} into new draft {copy_inv.invoice_number}.", "success")
    return resp


@router.post("/{invoice_id}/delete", dependencies=[Depends(require_csrf)])
def delete_invoice(
    invoice_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    inv = _get_user_invoice(db, user.id, invoice_id)
    if not inv:
        resp = RedirectResponse(url="/invoices", status_code=303)
        add_flash(resp, "Invoice not found.", "error")
        return resp

    if inv.captured_paise > 0:
        resp = RedirectResponse(url=f"/invoices/{inv.id}", status_code=303)
        add_flash(resp, "Cannot delete an invoice that already has payments recorded.", "error")
        return resp

    num = inv.invoice_number
    db.delete(inv)
    db.commit()
    resp = RedirectResponse(url="/invoices", status_code=303)
    add_flash(resp, f"Deleted invoice {num}.", "success")
    return resp


@router.post("/{invoice_id}/record-payment", dependencies=[Depends(require_csrf)])
def record_payment_route(
    invoice_id: int,
    amount_rupees: str = Form("0"),
    method: str = Form("manual"),
    reference: str = Form(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    inv = _get_user_invoice(db, user.id, invoice_id)
    if not inv:
        return RedirectResponse(url="/invoices", status_code=303)

    amount_paise = parse_rupees_to_paise(amount_rupees)
    if amount_paise <= 0:
        resp = RedirectResponse(url=f"/invoices/{inv.id}", status_code=303)
        add_flash(resp, "Please enter a payment amount greater than ₹0.", "error")
        return resp

    if inv.is_draft:
        inv.is_draft = False

    record_manual_payment(db, inv, amount_paise, method=method, reference=reference)
    db.commit()

    resp = RedirectResponse(url=f"/invoices/{inv.id}", status_code=303)
    add_flash(resp, f"Recorded payment of ₹{amount_paise / 100:,.2f}.", "success")
    return resp


@router.post("/{invoice_id}/refund", dependencies=[Depends(require_csrf)])
def refund_invoice_route(
    request: Request,
    invoice_id: int,
    payment_attempt_id: int = Form(...),
    amount_rupees: str = Form("0"),
    reason: str = Form(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    inv = _get_user_invoice(db, user.id, invoice_id)
    if not inv:
        return RedirectResponse(url="/invoices", status_code=303)

    target_attempt = None
    for order in inv.payment_orders:
        for attempt in order.attempts:
            if attempt.id == payment_attempt_id:
                target_attempt = attempt
                break

    if not target_attempt or target_attempt.status not in ("captured",):
        resp = RedirectResponse(url=f"/invoices/{inv.id}", status_code=303)
        add_flash(resp, "Selected payment cannot be refunded.", "error")
        return resp

    amount_paise = parse_rupees_to_paise(amount_rupees)
    if amount_paise <= 0:
        resp = RedirectResponse(url=f"/invoices/{inv.id}", status_code=303)
        add_flash(resp, "Refund amount must be greater than ₹0.", "error")
        return resp

    try:
        provider = MockPayProvider(request.app)
        refund_via_provider(db, provider, target_attempt, amount_paise, reason=reason)
    except Exception as exc:
        resp = RedirectResponse(url=f"/invoices/{inv.id}", status_code=303)
        add_flash(resp, f"Refund failed: {exc}", "error")
        return resp

    resp = RedirectResponse(url=f"/invoices/{inv.id}", status_code=303)
    add_flash(resp, f"Processed refund of ₹{amount_paise / 100:,.2f}.", "success")
    return resp


@router.post("/{invoice_id}/expiry", dependencies=[Depends(require_csrf)])
def set_link_expiry(
    invoice_id: int,
    days: int = Form(0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    inv = _get_user_invoice(db, user.id, invoice_id)
    if not inv:
        return RedirectResponse(url="/invoices", status_code=303)

    if days <= 0:
        inv.share_token_expires_at = None
        msg = "Payment link expiry removed."
    else:
        from datetime import timezone
        inv.share_token_expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=days)
        msg = f"Payment link set to expire in {days} day(s)."
    db.commit()
    resp = RedirectResponse(url=f"/invoices/{inv.id}", status_code=303)
    add_flash(resp, msg, "success")
    return resp


@router.get("/{invoice_id}/pdf")
def download_invoice_pdf(
    request: Request,
    invoice_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    inv = _get_user_invoice(db, user.id, invoice_id)
    if not inv:
        return request.app.state.templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    if not inv.share_token:
        inv.share_token = secrets.token_urlsafe(16)
        db.commit()

    pay_url = f"{get_base_url(request)}/pay/{inv.share_token}"
    pdf_bytes = generate_invoice_pdf(inv, user, pay_url)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{inv.invoice_number}.pdf"'},
    )
