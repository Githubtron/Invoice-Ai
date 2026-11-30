from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.models import Invoice, PaymentAttempt, PaymentOrder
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

    pay_url = f"{str(request.base_url).rstrip('/')}/pay/{token}"
    pdf_bytes = generate_invoice_pdf(inv, inv.user, pay_url)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{inv.invoice_number}.pdf"'},
    )
