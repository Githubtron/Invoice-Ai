"""Merchant-side payment orchestration, webhook verification, and reconciliation."""

import json
import secrets
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.mockpay.provider import PaymentProvider
from app.mockpay.webhook import verify_signature
from app.models import (
    Invoice,
    PaymentAttempt,
    PaymentEvent,
    PaymentOrder,
    Refund,
)

# Monotonic state ranking so out-of-order webhooks never downgrade a finalized payment
STATUS_RANK = {
    "created": 1,
    "authorized": 2,
    "failed": 3,
    "captured": 4,
    "refunded": 5,
}


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def start_online_payment(
    db: Session,
    provider: PaymentProvider,
    invoice: Invoice,
    amount_paise: int,
    callback_url: str,
    webhook_url: str = "/webhooks/mockpay",
) -> PaymentOrder:
    gateway_order = provider.create_order(
        amount_paise=amount_paise,
        currency="INR",
        receipt=invoice.invoice_number,
        callback_url=callback_url,
        webhook_url=webhook_url,
    )

    expires_at = None
    if gateway_order.get("expires_at"):
        expires_at = datetime.fromisoformat(gateway_order["expires_at"])

    order = PaymentOrder(
        invoice_id=invoice.id,
        mockpay_order_id=gateway_order["order_id"],
        amount=gateway_order["amount"],
        currency=gateway_order["currency"],
        receipt=gateway_order.get("receipt"),
        status="created",
        expires_at=expires_at,
    )
    db.add(order)
    db.commit()
    db.refresh(order)
    return order


def _upsert_attempt_from_gateway(db: Session, order: PaymentOrder, pdata: dict) -> PaymentAttempt:
    pid = pdata["payment_id"]
    attempt = db.scalar(
        select(PaymentAttempt)
        .where(PaymentAttempt.mockpay_payment_id == pid)
        .options(selectinload(PaymentAttempt.refunds))
    )
    incoming_status = pdata.get("status", "created")

    if attempt is None:
        attempt = PaymentAttempt(
            order_id=order.id,
            mockpay_payment_id=pid,
            method=pdata.get("method", "upi"),
            amount=int(pdata["amount"]),
            status=incoming_status,
            card_last4=pdata.get("card_last4"),
            card_network=pdata.get("card_network"),
            upi_id=pdata.get("upi_id"),
            bank_name=pdata.get("bank_name"),
            fee_paise=int(pdata.get("fee_paise", 0)),
            tax_on_fee=int(pdata.get("tax_on_fee", 0)),
            error_code=pdata.get("error_code"),
            error_description=pdata.get("error_description"),
        )
        db.add(attempt)
        db.flush()
    else:
        # Prevent out-of-order downgrade (e.g., late payment.authorized after payment.captured)
        current_rank = STATUS_RANK.get(attempt.status, 0)
        new_rank = STATUS_RANK.get(incoming_status, 0)
        if new_rank >= current_rank:
            attempt.status = incoming_status
            attempt.error_code = pdata.get("error_code")
            attempt.error_description = pdata.get("error_description")
        if pdata.get("fee_paise"):
            attempt.fee_paise = int(pdata["fee_paise"])
            attempt.tax_on_fee = int(pdata.get("tax_on_fee", 0))

    return attempt


def apply_webhook_event(db: Session, raw_body: bytes, signature: str) -> dict:
    """Verify HMAC signature, check idempotency, verify amount/currency, and update state."""
    if not verify_signature(raw_body, signature):
        raise ValueError("Invalid webhook signature")

    data = json.loads(raw_body.decode("utf-8"))
    event_id = data.get("event_id")
    event_type = data.get("event_type", "")
    order_data = data.get("order") or {}
    payment_data = data.get("payment")
    refund_data = data.get("refund")

    if not event_id or not order_data.get("order_id"):
        raise ValueError("Malformed webhook payload")

    # Idempotency check
    existing_evt = db.scalar(select(PaymentEvent).where(PaymentEvent.event_id == event_id))
    if existing_evt:
        return {"status": "duplicate_ignored", "event_id": event_id}

    order = db.scalar(
        select(PaymentOrder)
        .where(PaymentOrder.mockpay_order_id == order_data["order_id"])
        .options(selectinload(PaymentOrder.attempts).selectinload(PaymentAttempt.refunds))
    )
    if not order:
        return {"status": "order_not_found", "order_id": order_data["order_id"]}

    # Verify amount and currency match merchant order
    if int(order_data.get("amount", 0)) != order.amount or order_data.get("currency") != order.currency:
        raise ValueError("Amount or currency mismatch on webhook")

    attempt = None
    if payment_data:
        if int(payment_data.get("amount", 0)) != order.amount or payment_data.get("currency") != order.currency:
            raise ValueError("Payment amount or currency mismatch")
        attempt = _upsert_attempt_from_gateway(db, order, payment_data)

    if event_type == "refund.processed" and refund_data and attempt is not None:
        rid = refund_data["refund_id"]
        existing_ref = db.scalar(select(Refund).where(Refund.mockpay_refund_id == rid))
        if not existing_ref:
            db.add(
                Refund(
                    payment_id=attempt.id,
                    amount=int(refund_data["amount"]),
                    reason=refund_data.get("reason") or "Refund processed",
                    status="processed",
                    mockpay_refund_id=rid,
                )
            )
            db.flush()

    # Order status never downgrades from 'paid' back to 'attempted'
    gw_order_status = order_data.get("status")
    if order.status != "paid" and gw_order_status in ("created", "attempted", "paid"):
        order.status = gw_order_status
    if attempt and attempt.status in ("captured", "refunded"):
        order.status = "paid"

    db.add(
        PaymentEvent(
            event_id=event_id,
            event_type=event_type,
            payment_id=attempt.id if attempt else None,
            order_id=order.id,
            payload=raw_body.decode("utf-8"),
            signature=signature,
            processed=True,
        )
    )
    db.commit()
    return {"status": "processed", "event_id": event_id, "event_type": event_type}


def sync_order_from_gateway(db: Session, provider: PaymentProvider, order: PaymentOrder) -> PaymentOrder:
    """Authoritatively fetch order & payments from MockPay API (never trust redirect URL)."""
    if not order.mockpay_order_id.startswith("mpay_order_"):
        return order

    gw_order = provider.fetch_order(order.mockpay_order_id)
    if int(gw_order.get("amount", 0)) != order.amount or gw_order.get("currency") != order.currency:
        return order

    for pdata in gw_order.get("payments", []):
        attempt = _upsert_attempt_from_gateway(db, order, pdata)
        # Sync refunds too if refunded/partially refunded
        if pdata.get("amount_refunded", 0) > 0:
            gw_pay = provider.fetch_payment(pdata["payment_id"])
            for rdata in gw_pay.get("refunds", []):
                existing_ref = db.scalar(select(Refund).where(Refund.mockpay_refund_id == rdata["refund_id"]))
                if not existing_ref:
                    db.add(
                        Refund(
                            payment_id=attempt.id,
                            amount=int(rdata["amount"]),
                            reason=rdata.get("reason"),
                            status="processed",
                            mockpay_refund_id=rdata["refund_id"],
                        )
                    )

    if order.status != "paid" and gw_order.get("status") in ("created", "attempted", "paid"):
        order.status = gw_order["status"]

    db.commit()
    db.refresh(order)
    return order


def reconcile_stale_orders(db: Session, provider: PaymentProvider) -> int:
    """Fetch any pending/attempted MockPay orders and correct local state."""
    stale_orders = db.scalars(
        select(PaymentOrder).where(
            PaymentOrder.status.in_(("created", "attempted")),
            PaymentOrder.mockpay_order_id.like("mpay_order_%"),
        )
    ).all()

    synced = 0
    for order in stale_orders:
        prev_status = order.status
        sync_order_from_gateway(db, provider, order)
        if order.status != prev_status or order.attempts:
            synced += 1
    return synced


def refund_via_provider(
    db: Session,
    provider: PaymentProvider,
    attempt: PaymentAttempt,
    amount_paise: int,
    reason: str = "",
) -> Refund:
    """Issue full or partial refund through MockPay API (or local manual refund)."""
    already_refunded = sum(r.amount for r in attempt.refunds if r.status == "processed")
    refundable = max(0, attempt.amount - already_refunded)
    if refundable <= 0:
        raise ValueError("This payment is already fully refunded.")
    req_amt = min(amount_paise, refundable)

    if attempt.mockpay_payment_id.startswith("mpay_pay_"):
        gw_refund = provider.refund_payment(attempt.mockpay_payment_id, req_amt, reason=reason)
        refund_id = gw_refund["refund_id"]
    else:
        refund_id = f"manual_rfnd_{secrets.token_hex(6)}"

    # The webhook from MockPay may have already created the Refund row synchronously
    existing_ref = db.scalar(select(Refund).where(Refund.mockpay_refund_id == refund_id))
    if existing_ref:
        return existing_ref

    refund = Refund(
        payment_id=attempt.id,
        amount=req_amt,
        reason=reason.strip() or "Merchant refund",
        status="processed",
        mockpay_refund_id=refund_id,
    )
    db.add(refund)

    if already_refunded + req_amt >= attempt.amount:
        attempt.status = "refunded"

    db.add(
        PaymentEvent(
            event_id=f"evt_merchant_rfnd_{secrets.token_hex(8)}",
            event_type="refund.processed",
            payment_id=attempt.id,
            order_id=attempt.order_id,
            payload=json.dumps({"payment_id": attempt.mockpay_payment_id, "refund_amount": req_amt}),
            signature="merchant_api",
            processed=True,
        )
    )
    db.commit()
    db.refresh(refund)
    return refund
