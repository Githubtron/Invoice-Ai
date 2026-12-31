from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.auth import add_flash, get_current_user, require_csrf
from app.database import get_db
from app.models import Customer, Invoice, PaymentAttempt, PaymentOrder, User
from app.routes.dashboard import render_app_page

router = APIRouter(prefix="/customers", tags=["customers"])


@router.get("", response_class=HTMLResponse)
def list_customers(
    request: Request,
    q: str = "",
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    stmt = (
        select(Customer)
        .where(Customer.user_id == user.id)
        .options(
            selectinload(Customer.invoices)
            .selectinload(Invoice.items),
            selectinload(Customer.invoices)
            .selectinload(Invoice.payment_orders)
            .selectinload(PaymentOrder.attempts)
            .selectinload(PaymentAttempt.refunds),
        )
        .order_by(Customer.name.asc())
    )
    query = q.strip()
    if query:
        stmt = stmt.where(
            Customer.name.ilike(f"%{query}%")
            | Customer.phone.ilike(f"%{query}%")
            | Customer.email.ilike(f"%{query}%")
        )

    customers = db.scalars(stmt).all()
    rows = []
    for c in customers:
        non_draft = [inv for inv in c.invoices if not inv.is_draft]
        billed = sum(inv.total_paise for inv in non_draft)
        outstanding = sum(inv.balance_due_paise for inv in non_draft)
        rows.append(
            {
                "customer": c,
                "invoice_count": len(c.invoices),
                "billed_paise": billed,
                "outstanding_paise": outstanding,
            }
        )

    return render_app_page(
        request,
        "customers/list.html",
        user,
        active_nav="customers",
        context={
            "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}, {"label": "Customers"}],
            "rows": rows,
            "q": query,
        },
    )


@router.get("/new", response_class=HTMLResponse)
def new_customer_page(request: Request, user: User = Depends(get_current_user)):
    return render_app_page(
        request,
        "customers/form.html",
        user,
        active_nav="customers",
        context={
            "breadcrumbs": [
                {"label": "Dashboard", "href": "/dashboard"},
                {"label": "Customers", "href": "/customers"},
                {"label": "Add Customer"},
            ],
            "customer": None,
            "error": None,
        },
    )


@router.post("", response_class=HTMLResponse, dependencies=[Depends(require_csrf)])
def create_customer(
    request: Request,
    name: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
    gst_number: str = Form(""),
    address: str = Form(""),
    auto_reminders_enabled: str = Form(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    clean_name = name.strip()
    if not clean_name:
        return render_app_page(
            request,
            "customers/form.html",
            user,
            active_nav="customers",
            context={
                "breadcrumbs": [
                    {"label": "Dashboard", "href": "/dashboard"},
                    {"label": "Customers", "href": "/customers"},
                    {"label": "Add Customer"},
                ],
                "customer": None,
                "error": "Customer name is required.",
            },
            status_code=400,
        )

    cust = Customer(
        user_id=user.id,
        name=clean_name,
        email=email.strip() or None,
        phone=phone.strip() or None,
        gst_number=gst_number.strip().upper() or None,
        address=address.strip() or None,
        auto_reminders_enabled=(auto_reminders_enabled.lower() in ("1", "true", "on", "yes")) if auto_reminders_enabled else True,
    )
    db.add(cust)
    db.commit()
    db.refresh(cust)

    resp = RedirectResponse(url=f"/customers/{cust.id}", status_code=303)
    add_flash(resp, f"Customer '{cust.name}' added.", "success")
    return resp


@router.post("/quick-create", dependencies=[Depends(require_csrf)])
def quick_create_customer(
    name: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    gst_number: str = Form(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Inline customer creation used inside the invoice builder."""
    clean_name = name.strip()
    if not clean_name:
        return JSONResponse(status_code=400, content={"error": "Customer name is required."})

    cust = Customer(
        user_id=user.id,
        name=clean_name,
        phone=phone.strip() or None,
        email=email.strip() or None,
        gst_number=gst_number.strip().upper() or None,
    )
    db.add(cust)
    db.commit()
    db.refresh(cust)
    return {"id": cust.id, "name": cust.name, "phone": cust.phone or "", "gst_number": cust.gst_number or ""}


@router.get("/{customer_id}", response_class=HTMLResponse)
def customer_detail(
    request: Request,
    customer_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    cust = db.scalar(
        select(Customer)
        .where(Customer.id == customer_id, Customer.user_id == user.id)
        .options(
            selectinload(Customer.invoices).selectinload(Invoice.items),
            selectinload(Customer.invoices)
            .selectinload(Invoice.payment_orders)
            .selectinload(PaymentOrder.attempts)
            .selectinload(PaymentAttempt.refunds),
        )
    )
    if not cust:
        return request.app.state.templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    invoices = sorted(cust.invoices, key=lambda i: (i.issue_date, i.id), reverse=True)
    non_draft = [i for i in invoices if not i.is_draft]
    total_billed = sum(i.total_paise for i in non_draft)
    total_paid = sum(i.paid_paise for i in non_draft)
    total_outstanding = sum(i.balance_due_paise for i in non_draft)

    return render_app_page(
        request,
        "customers/detail.html",
        user,
        active_nav="customers",
        context={
            "breadcrumbs": [
                {"label": "Dashboard", "href": "/dashboard"},
                {"label": "Customers", "href": "/customers"},
                {"label": cust.name},
            ],
            "customer": cust,
            "invoices": invoices,
            "total_billed": total_billed,
            "total_paid": total_paid,
            "total_outstanding": total_outstanding,
        },
    )


@router.get("/{customer_id}/edit", response_class=HTMLResponse)
def edit_customer_page(
    request: Request,
    customer_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    cust = db.scalar(select(Customer).where(Customer.id == customer_id, Customer.user_id == user.id))
    if not cust:
        return request.app.state.templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    return render_app_page(
        request,
        "customers/form.html",
        user,
        active_nav="customers",
        context={
            "breadcrumbs": [
                {"label": "Dashboard", "href": "/dashboard"},
                {"label": "Customers", "href": "/customers"},
                {"label": cust.name, "href": f"/customers/{cust.id}"},
                {"label": "Edit"},
            ],
            "customer": cust,
            "error": None,
        },
    )


@router.post("/{customer_id}", response_class=HTMLResponse, dependencies=[Depends(require_csrf)])
def update_customer(
    request: Request,
    customer_id: int,
    name: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
    gst_number: str = Form(""),
    address: str = Form(""),
    auto_reminders_enabled: str = Form(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    cust = db.scalar(select(Customer).where(Customer.id == customer_id, Customer.user_id == user.id))
    if not cust:
        return request.app.state.templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    clean_name = name.strip()
    if not clean_name:
        return render_app_page(
            request,
            "customers/form.html",
            user,
            active_nav="customers",
            context={
                "breadcrumbs": [
                    {"label": "Dashboard", "href": "/dashboard"},
                    {"label": "Customers", "href": "/customers"},
                    {"label": cust.name, "href": f"/customers/{cust.id}"},
                    {"label": "Edit"},
                ],
                "customer": cust,
                "error": "Customer name cannot be empty.",
            },
            status_code=400,
        )

    cust.name = clean_name
    cust.email = email.strip() or None
    cust.phone = phone.strip() or None
    cust.gst_number = gst_number.strip().upper() or None
    cust.address = address.strip() or None
    cust.auto_reminders_enabled = auto_reminders_enabled.lower() in ("1", "true", "on", "yes")
    db.commit()

    resp = RedirectResponse(url=f"/customers/{cust.id}", status_code=303)
    add_flash(resp, "Customer updated.", "success")
    return resp


@router.post("/{customer_id}/toggle-reminders", dependencies=[Depends(require_csrf)])
def toggle_customer_reminders(
    customer_id: int,
    next: str = Form(""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    cust = db.scalar(select(Customer).where(Customer.id == customer_id, Customer.user_id == user.id))
    target = next if next.startswith("/") and not next.startswith("//") else f"/customers/{customer_id}"
    if not cust:
        resp = RedirectResponse(url="/customers", status_code=303)
        add_flash(resp, "Customer not found.", "error")
        return resp
    cust.auto_reminders_enabled = not bool(cust.auto_reminders_enabled)
    db.commit()
    state = "enabled" if cust.auto_reminders_enabled else "disabled"
    resp = RedirectResponse(url=target, status_code=303)
    add_flash(resp, f"Auto-reminders {state} for {cust.name}.", "info")
    return resp


@router.post("/{customer_id}/delete", dependencies=[Depends(require_csrf)])
def delete_customer(
    customer_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    cust = db.scalar(
        select(Customer)
        .where(Customer.id == customer_id, Customer.user_id == user.id)
        .options(selectinload(Customer.invoices))
    )
    if not cust:
        resp = RedirectResponse(url="/customers", status_code=303)
        add_flash(resp, "Customer not found.", "error")
        return resp

    if cust.invoices:
        resp = RedirectResponse(url=f"/customers/{cust.id}", status_code=303)
        add_flash(
            resp,
            f"Cannot delete '{cust.name}' because they have {len(cust.invoices)} invoice(s). Delete their invoices first.",
            "error",
        )
        return resp

    db.delete(cust)
    db.commit()
    resp = RedirectResponse(url="/customers", status_code=303)
    add_flash(resp, f"Customer '{cust.name}' deleted.", "success")
    return resp
