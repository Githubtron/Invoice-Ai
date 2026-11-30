"""MockPay REST API endpoints (authenticated with key_id and key_secret)."""

import base64
import secrets

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field

from app.config import settings
from app.mockpay.store import (
    consume_control_flags,
    default_expiry_iso,
    get_mpay_conn,
    init_mockpay_db,
    row_to_dict,
    utcnow_iso,
)
from app.mockpay.webhook import schedule_webhook

router = APIRouter(prefix="/mockpay/api/v1", tags=["mockpay-api"])


def verify_mockpay_auth(
    authorization: str | None = Header(default=None),
    x_mockpay_key: str | None = Header(default=None),
    x_mockpay_secret: str | None = Header(default=None),
) -> None:
    key_id = x_mockpay_key
    key_secret = x_mockpay_secret

    if authorization and authorization.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(authorization[6:].strip()).decode("utf-8")
            key_id, key_secret = decoded.split(":", 1)
        except Exception:
            pass

    if (
        not key_id
        or not key_secret
        or not secrets.compare_digest(key_id, settings.mockpay_key_id)
        or not secrets.compare_digest(key_secret, settings.mockpay_key_secret)
    ):
        raise HTTPException(status_code=401, detail="Invalid MockPay API key or secret")


class CreateOrderRequest(BaseModel):
    amount: int = Field(..., gt=0, description="Amount in integer paise")
    currency: str = Field(default="INR")
    receipt: str = Field(default="")
    callback_url: str = Field(default="")
    webhook_url: str = Field(default="/webhooks/mockpay")


class RefundRequest(BaseModel):
    amount: int | None = Field(default=None, gt=0)
    reason: str = Field(default="Merchant refund")


def _serialize_payment(row: dict) -> dict:
    return {
        "payment_id": row["payment_id"],
        "order_id": row["order_id"],
        "amount": row["amount"],
        "currency": row["currency"],
        "method": row["method"],
        "status": row["status"],
        "card_last4": row["card_last4"],
        "card_network": row["card_network"],
        "upi_id": row["upi_id"],
        "bank_name": row["bank_name"],
        "fee_paise": row["fee_paise"],
        "tax_on_fee": row["tax_on_fee"],
        "net_payout": row["net_payout"],
        "amount_refunded": row["amount_refunded"],
        "error_code": row["error_code"],
        "error_description": row["error_description"],
        "created_at": row["created_at"],
    }


@router.post("/orders", dependencies=[Depends(verify_mockpay_auth)])
def create_order(payload: CreateOrderRequest, request: Request):
    init_mockpay_db()
    order_id = f"mpay_order_{secrets.token_hex(6)}"
    now = utcnow_iso()
    expires_at = default_expiry_iso(minutes=15)

    with get_mpay_conn() as conn:
        conn.execute(
            """
            INSERT INTO mpay_orders
            (order_id, amount, currency, receipt, callback_url, webhook_url, status, expires_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'created', ?, ?)
            """,
            (
                order_id,
                payload.amount,
                payload.currency.upper(),
                payload.receipt,
                payload.callback_url,
                payload.webhook_url,
                expires_at,
                now,
            ),
        )

    return {
        "order_id": order_id,
        "amount": payload.amount,
        "currency": payload.currency.upper(),
        "receipt": payload.receipt,
        "status": "created",
        "expires_at": expires_at,
        "checkout_path": f"/mockpay/checkout/{order_id}",
    }


@router.get("/orders/{order_id}", dependencies=[Depends(verify_mockpay_auth)])
def fetch_order(order_id: str):
    init_mockpay_db()
    with get_mpay_conn() as conn:
        order = row_to_dict(conn.execute("SELECT * FROM mpay_orders WHERE order_id = ?", (order_id,)).fetchone())
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        payments = [
            _serialize_payment(dict(p))
            for p in conn.execute(
                "SELECT * FROM mpay_payments WHERE order_id = ? ORDER BY created_at DESC",
                (order_id,),
            ).fetchall()
        ]
    order["payments"] = payments
    return order


@router.get("/payments/{payment_id}", dependencies=[Depends(verify_mockpay_auth)])
def fetch_payment(payment_id: str):
    init_mockpay_db()
    with get_mpay_conn() as conn:
        pay = row_to_dict(
            conn.execute("SELECT * FROM mpay_payments WHERE payment_id = ?", (payment_id,)).fetchone()
        )
        if not pay:
            raise HTTPException(status_code=404, detail="Payment not found")
        refunds = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM mpay_refunds WHERE payment_id = ? ORDER BY created_at DESC",
                (payment_id,),
            ).fetchall()
        ]
    out = _serialize_payment(pay)
    out["refunds"] = refunds
    return out


@router.post("/payments/{payment_id}/refund", dependencies=[Depends(verify_mockpay_auth)])
def refund_payment(payment_id: str, payload: RefundRequest):
    init_mockpay_db()
    with get_mpay_conn() as conn:
        pay = row_to_dict(
            conn.execute("SELECT * FROM mpay_payments WHERE payment_id = ?", (payment_id,)).fetchone()
        )
        if not pay:
            raise HTTPException(status_code=404, detail="Payment not found")
        if pay["status"] not in ("captured", "refunded"):
            raise HTTPException(status_code=400, detail="Only captured payments can be refunded")

        refundable = max(0, pay["amount"] - pay["amount_refunded"])
        if refundable <= 0:
            raise HTTPException(status_code=400, detail="Payment is already fully refunded")

        req_amt = payload.amount if payload.amount is not None else refundable
        if req_amt > refundable:
            raise HTTPException(status_code=400, detail=f"Refund amount exceeds refundable balance ({refundable} paise)")

        refund_id = f"mpay_rfnd_{secrets.token_hex(6)}"
        now = utcnow_iso()
        new_refunded = pay["amount_refunded"] + req_amt
        new_status = "refunded" if new_refunded >= pay["amount"] else "captured"

        conn.execute(
            """
            INSERT INTO mpay_refunds (refund_id, payment_id, amount, reason, status, created_at)
            VALUES (?, ?, ?, ?, 'processed', ?)
            """,
            (refund_id, payment_id, req_amt, payload.reason, now),
        )
        conn.execute(
            "UPDATE mpay_payments SET amount_refunded = ?, status = ?, updated_at = ? WHERE payment_id = ?",
            (new_refunded, new_status, now, payment_id),
        )

        order = row_to_dict(conn.execute("SELECT * FROM mpay_orders WHERE order_id = ?", (pay["order_id"],)).fetchone())
        updated_pay = row_to_dict(
            conn.execute("SELECT * FROM mpay_payments WHERE payment_id = ?", (payment_id,)).fetchone()
        )
        refund_row = row_to_dict(
            conn.execute("SELECT * FROM mpay_refunds WHERE refund_id = ?", (refund_id,)).fetchone()
        )

    flags = consume_control_flags()
    if order and updated_pay:
        schedule_webhook(
            "refund.processed",
            order,
            payment=_serialize_payment(updated_pay),
            refund=refund_row,
            delay_seconds=flags["webhook_delay_seconds"],
            drop=bool(flags["drop_next_webhook"]),
            duplicate=bool(flags["duplicate_next_webhook"]),
        )

    return refund_row
