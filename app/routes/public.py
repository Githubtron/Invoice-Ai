from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import get_base_url, get_configured_base_url
from app.database import get_db
from app.mockpay.provider import MockPayProvider
from app.models import Invoice, PaymentAttempt, PaymentOrder
from app.services.invoice_service import parse_rupees_to_paise
from app.services.payment_service import start_online_payment, sync_order_from_gateway
from app.services.pdf_service import generate_invoice_pdf

router = APIRouter(tags=["public"])


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _get_public_invoice(db: Session, token: str) -> Invoice | None:
    return db.scalar(
        select(Invoice)
        .where(Invoice.share_token == token)
        .options(
            selectinload(Invoice.user),
            selectinload(Invoice.customer),
            selectinload(Invoice.items),
            selectinload(Invoice.payment_orders)
            .selectinload(PaymentOrder.attempts)
            .selectinload(PaymentAttempt.refunds),
        )
    )


@router.get("/pay/{token}", response_class=HTMLResponse)
def public_invoice_page(
    request: Request,
    token: str,
    error: str | None = None,
    db: Session = Depends(get_db),
):
    templates = request.app.state.templates
    inv = _get_public_invoice(db, token)
    if not inv:
        return templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    expired = bool(inv.share_token_expires_at and inv.share_token_expires_at < _utcnow_naive())
    return templates.TemplateResponse(
        request=request,
        name="public/invoice.html",
        context={
            "request": request,
            "invoice": inv,
            "owner": inv.user,
            "customer": inv.customer,
            "expired": expired,
            "token": token,
            "error": error,
        },
    )


@router.post("/pay/{token}/checkout")
def start_public_checkout(
    request: Request,
    token: str,
    amount_rupees: str = Form(""),
    db: Session = Depends(get_db),
):
    inv = _get_public_invoice(db, token)
    if not inv:
        return request.app.state.templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    if inv.share_token_expires_at and inv.share_token_expires_at < _utcnow_naive():
        return RedirectResponse(url=f"/pay/{token}", status_code=303)

    if inv.is_draft or inv.balance_due_paise <= 0:
        return RedirectResponse(url=f"/pay/{token}", status_code=303)

    req_paise = parse_rupees_to_paise(amount_rupees) if amount_rupees.strip() else inv.balance_due_paise
    if req_paise < 100:
        return RedirectResponse(url=f"/pay/{token}?error=Minimum+online+payment+is+₹1.00", status_code=303)
    amount_to_pay = min(req_paise, inv.balance_due_paise)

    configured_base = get_configured_base_url()
    callback_url = f"{configured_base}/pay/{token}/result" if configured_base else f"/pay/{token}/result"
    webhook_url = f"{configured_base}/webhooks/mockpay" if configured_base else "/webhooks/mockpay"

    provider = MockPayProvider(request.app)
    order = start_online_payment(
        db=db,
        provider=provider,
        invoice=inv,
        amount_paise=amount_to_pay,
        callback_url=callback_url,
        webhook_url=webhook_url,
    )
    return RedirectResponse(url=f"/mockpay/checkout/{order.mockpay_order_id}", status_code=303)


@router.get("/pay/{token}/result", response_class=HTMLResponse)
def public_payment_result(
    request: Request,
    token: str,
    order_id: str = "",
    payment_id: str = "",
    db: Session = Depends(get_db),
):
    templates = request.app.state.templates
    inv = _get_public_invoice(db, token)
    if not inv:
        return templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    # IMPORTANT: Browser redirect is NEVER trusted as proof of payment.
    # Always verify server-side via PaymentProvider.fetch_order / webhook state.
    order = db.scalar(
        select(PaymentOrder)
        .where(PaymentOrder.invoice_id == inv.id, PaymentOrder.mockpay_order_id == order_id)
        .options(selectinload(PaymentOrder.attempts).selectinload(PaymentAttempt.refunds))
    )

    verified_attempt = None
    outcome = "pending"
    if order:
        provider = MockPayProvider(request.app)
        order = sync_order_from_gateway(db, provider, order)
        db.refresh(inv)
        for att in order.attempts:
            if payment_id and att.mockpay_payment_id == payment_id:
                verified_attempt = att
                break
        if not verified_attempt and order.attempts:
            verified_attempt = order.attempts[0]

        if verified_attempt:
            if verified_attempt.status in ("captured", "refunded"):
                outcome = "success"
            elif verified_attempt.status == "failed":
                outcome = "failed"
            else:
                outcome = "pending"
    else:
        outcome = "unknown"

    return templates.TemplateResponse(
        request=request,
        name="public/result.html",
        context={
            "request": request,
            "invoice": inv,
            "owner": inv.user,
            "token": token,
            "order": order,
            "attempt": verified_attempt,
            "outcome": outcome,
        },
    )


@router.get("/pay/{token}/receipt/{attempt_id}", response_class=HTMLResponse)
def public_payment_receipt(
    request: Request,
    token: str,
    attempt_id: int,
    db: Session = Depends(get_db),
):
    inv = _get_public_invoice(db, token)
    if not inv:
        return request.app.state.templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    target = None
    for order in inv.payment_orders:
        for att in order.attempts:
            if att.id == attempt_id:
                target = att
                break

    if not target:
        return request.app.state.templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    return request.app.state.templates.TemplateResponse(
        request=request,
        name="payments/receipt.html",
        context={
            "request": request,
            "attempt": target,
            "invoice": inv,
            "owner": inv.user,
            "customer": inv.customer,
            "back_url": f"/pay/{token}",
        },
    )


@router.get("/pay/{token}/pdf")
def public_invoice_pdf(
    request: Request,
    token: str,
    db: Session = Depends(get_db),
):
    inv = _get_public_invoice(db, token)
    if not inv:
        return request.app.state.templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    if inv.share_token_expires_at and inv.share_token_expires_at < _utcnow_naive():
        return Response(content="This invoice link has expired.", status_code=410)

    pay_url = f"{get_base_url(request)}/pay/{token}"
    pdf_bytes = generate_invoice_pdf(inv, inv.user, pay_url)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{inv.invoice_number}.pdf"'},
    )
