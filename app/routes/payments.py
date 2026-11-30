from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.auth import add_flash, get_current_user, require_csrf
from app.database import get_db
from app.mockpay.provider import MockPayProvider
from app.models import Customer, Invoice, PaymentAttempt, PaymentEvent, PaymentOrder, User
from app.routes.dashboard import render_app_page
from app.services.payment_service import apply_webhook_event, reconcile_stale_orders

router = APIRouter(tags=["payments"])


@router.post("/webhooks/mockpay")
async def mockpay_webhook_receiver(
    request: Request,
    x_mockpay_signature: str = Header(default=""),
    db: Session = Depends(get_db),
):
    raw_body = await request.body()
    try:
        result = apply_webhook_event(db, raw_body, x_mockpay_signature)
        return result
    except ValueError as exc:
        return JSONResponse(status_code=401, content={"error": str(exc)})


@router.get("/payments", response_class=HTMLResponse)
def payments_history_page(
    request: Request,
    status: str = "",
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    stmt = (
        select(PaymentAttempt)
        .join(PaymentOrder, PaymentAttempt.order_id == PaymentOrder.id)
        .join(Invoice, PaymentOrder.invoice_id == Invoice.id)
        .where(Invoice.user_id == user.id)
        .options(
            selectinload(PaymentAttempt.order).selectinload(PaymentOrder.invoice).selectinload(Invoice.customer),
            selectinload(PaymentAttempt.events),
            selectinload(PaymentAttempt.refunds),
        )
        .order_by(PaymentAttempt.created_at.desc())
    )
    if status:
        stmt = stmt.where(PaymentAttempt.status == status)

    attempts = db.scalars(stmt).all()
    total_captured = sum(a.amount for a in attempts if a.status in ("captured", "refunded"))
    total_fees = sum(a.fee_paise + a.tax_on_fee for a in attempts if a.status in ("captured", "refunded"))

    return render_app_page(
        request,
        "payments/list.html",
        user,
        active_nav="payments",
        context={
            "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}, {"label": "Payments"}],
            "attempts": attempts,
            "status_filter": status,
            "total_captured": total_captured,
            "total_fees": total_fees,
            "net_settled": max(0, total_captured - total_fees),
        },
    )


@router.post("/payments/reconcile", dependencies=[Depends(require_csrf)])
def trigger_reconciliation(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    provider = MockPayProvider(request.app)
    synced = reconcile_stale_orders(db, provider)
    resp = RedirectResponse(url="/payments", status_code=303)
    add_flash(resp, f"Reconciliation complete. Updated {synced} pending order(s).", "success")
    return resp


@router.get("/payments/{attempt_id}/receipt", response_class=HTMLResponse)
def payment_receipt_page(
    request: Request,
    attempt_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    attempt = db.scalar(
        select(PaymentAttempt)
        .join(PaymentOrder, PaymentAttempt.order_id == PaymentOrder.id)
        .join(Invoice, PaymentOrder.invoice_id == Invoice.id)
        .where(PaymentAttempt.id == attempt_id, Invoice.user_id == user.id)
        .options(
            selectinload(PaymentAttempt.order).selectinload(PaymentOrder.invoice).selectinload(Invoice.customer),
            selectinload(PaymentAttempt.refunds),
        )
    )
    if not attempt:
        return request.app.state.templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    inv = attempt.order.invoice
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="payments/receipt.html",
        context={
            "request": request,
            "attempt": attempt,
            "invoice": inv,
            "owner": user,
            "customer": inv.customer,
            "back_url": "/payments",
        },
    )
