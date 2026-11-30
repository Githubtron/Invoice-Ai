from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import (
    add_flash,
    get_current_user,
    get_or_create_csrf_token,
    pop_flashes,
    require_csrf,
)
from app.database import get_db
from app.models import Customer, Invoice, Item, User
from seed import seed_for_user

router = APIRouter(tags=["app"])


def render_app_page(
    request: Request,
    template_name: str,
    user: User,
    active_nav: str,
    context: dict | None = None,
    status_code: int = 200,
):
    templates = request.app.state.templates
    ctx = {
        "request": request,
        "user": user,
        "active_nav": active_nav,
        "csrf_token": get_or_create_csrf_token(request),
        "flashes": pop_flashes(request),
    }
    if context:
        ctx.update(context)
    return templates.TemplateResponse(request=request, name=template_name, context=ctx, status_code=status_code)


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard_page(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    customer_count = db.scalar(select(func.count(Customer.id)).where(Customer.user_id == user.id)) or 0
    invoice_count = db.scalar(select(func.count(Invoice.id)).where(Invoice.user_id == user.id)) or 0
    item_count = db.scalar(select(func.count(Item.id)).where(Item.user_id == user.id)) or 0

    has_business = bool(user.business_name and user.business_name.strip())
    has_customer = customer_count > 0
    has_invoice = invoice_count > 0
    has_scan = bool(user.onboarding_done)

    checklist = [
        {
            "title": "Add your business details (name, GSTIN, address)",
            "done": has_business,
            "href": "/settings",
            "cta": "Update" if has_business else "Add details",
        },
        {
            "title": "Add your first customer",
            "done": has_customer,
            "href": "/customers",
            "cta": "View customers" if has_customer else "Add customer",
        },
        {
            "title": "Create your first invoice",
            "done": has_invoice,
            "href": "/invoices/new",
            "cta": "New invoice",
        },
        {
            "title": "Try Scan Bill (extract bill photo into an invoice)",
            "done": has_scan,
            "href": "/scan",
            "cta": "Open Scan Bill",
        },
    ]

    completed_steps = sum(1 for step in checklist if step["done"])
    return render_app_page(
        request,
        "dashboard.html",
        user,
        active_nav="dashboard",
        context={
            "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}],
            "checklist": checklist,
            "completed_steps": completed_steps,
            "total_steps": len(checklist),
            "customer_count": customer_count,
            "invoice_count": invoice_count,
            "item_count": item_count,
        },
    )


@router.post("/dashboard/load-sample-data", dependencies=[Depends(require_csrf)])
def load_sample_data(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    existing_invoices = db.scalar(select(func.count(Invoice.id)).where(Invoice.user_id == user.id)) or 0
    if existing_invoices > 0:
        resp = RedirectResponse(url="/dashboard", status_code=303)
        add_flash(resp, "Sample data is already loaded in your workspace.", "info")
        return resp

    if not user.business_name:
        user.business_name = f"{user.name} Enterprises"
    counts = seed_for_user(db, user)
    resp = RedirectResponse(url="/dashboard", status_code=303)
    add_flash(
        resp,
        f"Loaded sample data: {counts['customers']} customers, {counts['items']} items, {counts['invoices']} invoices.",
        "success",
    )
    return resp


@router.get("/settings", response_class=HTMLResponse)
def settings_page(
    request: Request,
    user: User = Depends(get_current_user),
):
    return render_app_page(
        request,
        "settings.html",
        user,
        active_nav="settings",
        context={
            "breadcrumbs": [
                {"label": "Dashboard", "href": "/dashboard"},
                {"label": "Business Settings", "href": "/settings"},
            ],
        },
    )


@router.post("/settings", dependencies=[Depends(require_csrf)])
def settings_save(
    name: str = Form(""),
    business_name: str = Form(""),
    gst_number: str = Form(""),
    phone: str = Form(""),
    address: str = Form(""),
    default_tax_rate: float = Form(18.0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if name.strip():
        user.name = name.strip()
    user.business_name = business_name.strip() or None
    user.gst_number = gst_number.strip().upper() or None
    user.phone = phone.strip() or None
    user.address = address.strip() or None
    user.default_tax_rate = max(0.0, min(100.0, float(default_tax_rate)))
    db.commit()

    resp = RedirectResponse(url="/dashboard", status_code=303)
    add_flash(resp, "Business details saved.", "success")
    return resp


@router.get("/search", response_class=HTMLResponse)
def global_search(
    request: Request,
    q: str = "",
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    query = q.strip()
    if not query:
        return HTMLResponse("")

    q_lower = query.lower()
    invoices = db.scalars(
        select(Invoice)
        .where(Invoice.user_id == user.id)
        .order_by(Invoice.created_at.desc())
        .limit(100)
    ).all()

    matched_invoices = []
    for inv in invoices:
        cust_name = inv.customer.name.lower() if inv.customer else ""
        num_match = q_lower in inv.invoice_number.lower()
        cust_match = q_lower in cust_name
        rupees_str = str(inv.total_paise // 100)
        amt_match = q_lower.replace(",", "").replace("₹", "") in rupees_str
        if num_match or cust_match or amt_match:
            matched_invoices.append(inv)
        if len(matched_invoices) >= 5:
            break

    matched_customers = db.scalars(
        select(Customer)
        .where(Customer.user_id == user.id)
        .where(Customer.name.ilike(f"%{query}%"))
        .limit(5)
    ).all()

    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="partials/search_results.html",
        context={
            "query": query,
            "invoices": matched_invoices,
            "customers": matched_customers,
        },
    )


# --- Shell Placeholder Routes (replaced in Phases 2-7) ---


@router.get("/invoices", response_class=HTMLResponse)
def invoices_placeholder(request: Request, user: User = Depends(get_current_user)):
    return render_app_page(
        request,
        "placeholder.html",
        user,
        active_nav="invoices",
        context={
            "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}, {"label": "Invoices"}],
            "title": "Invoices",
            "subtitle": "Track bills, statuses, and payments in one place.",
            "empty_title": "Invoice workspace ready for Phase 2",
            "empty_body": "Full invoice list, filters, bulk actions, and fast creation will be enabled in the next phase.",
            "cta_label": "New Invoice",
            "cta_href": "/invoices/new",
        },
    )


@router.get("/invoices/new", response_class=HTMLResponse)
def new_invoice_placeholder(request: Request, user: User = Depends(get_current_user)):
    return render_app_page(
        request,
        "placeholder.html",
        user,
        active_nav="invoices",
        context={
            "breadcrumbs": [
                {"label": "Dashboard", "href": "/dashboard"},
                {"label": "Invoices", "href": "/invoices"},
                {"label": "New Invoice"},
            ],
            "title": "New Invoice",
            "subtitle": "Create an invoice in under 30 seconds.",
            "empty_title": "Invoice builder coming in Phase 2",
            "empty_body": "Fast customer autocomplete, item catalogue lookup, and live totals will live here.",
            "cta_label": "Back to Dashboard",
            "cta_href": "/dashboard",
        },
    )


@router.get("/customers", response_class=HTMLResponse)
def customers_placeholder(request: Request, user: User = Depends(get_current_user)):
    return render_app_page(
        request,
        "placeholder.html",
        user,
        active_nav="customers",
        context={
            "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}, {"label": "Customers"}],
            "title": "Customers",
            "subtitle": "Manage your buyers, GST numbers, and outstanding balances.",
            "empty_title": "Customer directory coming in Phase 2",
            "empty_body": "Add, search, edit, and view per-customer billing history here.",
            "cta_label": "Back to Dashboard",
            "cta_href": "/dashboard",
        },
    )


@router.get("/items", response_class=HTMLResponse)
def items_placeholder(request: Request, user: User = Depends(get_current_user)):
    return render_app_page(
        request,
        "placeholder.html",
        user,
        active_nav="items",
        context={
            "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}, {"label": "Catalogue"}],
            "title": "Items Catalogue",
            "subtitle": "Save common products & services with default prices and GST rates.",
            "empty_title": "Items catalogue coming in Phase 2",
            "empty_body": "Quick-add products and services so billing takes seconds.",
            "cta_label": "Back to Dashboard",
            "cta_href": "/dashboard",
        },
    )


@router.get("/payments", response_class=HTMLResponse)
def payments_placeholder(request: Request, user: User = Depends(get_current_user)):
    return render_app_page(
        request,
        "placeholder.html",
        user,
        active_nav="payments",
        context={
            "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}, {"label": "Payments"}],
            "title": "Payments",
            "subtitle": "Monitor MockPay orders, webhooks, refunds, and settlements.",
            "empty_title": "Payments & MockPay coming in Phase 4",
            "empty_body": "View transaction history, gateway fees, and event timelines once payments are wired up.",
            "cta_label": "Back to Dashboard",
            "cta_href": "/dashboard",
        },
    )


@router.get("/scan", response_class=HTMLResponse)
def scan_placeholder(request: Request, user: User = Depends(get_current_user)):
    return render_app_page(
        request,
        "placeholder.html",
        user,
        active_nav="scan",
        context={
            "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}, {"label": "Scan Bill"}],
            "title": "Scan Bill (OCR)",
            "subtitle": "Snap or upload a bill to turn it into an editable invoice.",
            "empty_title": "Bill scanner coming in Phase 5",
            "empty_body": "Upload a bill image from phone or desktop to auto-extract line items and totals.",
            "cta_label": "Back to Dashboard",
            "cta_href": "/dashboard",
        },
    )


@router.get("/assistant", response_class=HTMLResponse)
def assistant_placeholder(request: Request, user: User = Depends(get_current_user)):
    return render_app_page(
        request,
        "placeholder.html",
        user,
        active_nav="assistant",
        context={
            "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}, {"label": "Assistant"}],
            "title": "AI Assistant",
            "subtitle": "Ask plain-English questions about your invoices and payments.",
            "empty_title": "AI Assistant coming in Phase 7",
            "empty_body": "Ask things like 'Who owes me money?' or 'Total unpaid this month?' with instant links.",
            "cta_label": "Back to Dashboard",
            "cta_href": "/dashboard",
        },
    )
