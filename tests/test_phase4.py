import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import create_app
from app.config import settings
from app.database import Base, SessionLocal, engine
from app.mockpay.provider import MockPayProvider
from app.mockpay.store import get_mpay_conn, init_mockpay_db
from app.mockpay.webhook import sign_payload
from app.models import Invoice, PaymentAttempt, PaymentEvent, PaymentOrder
from app.services.payment_service import reconcile_stale_orders
from seed import main as run_seed


def _reset_dbs():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    init_mockpay_db()
    with get_mpay_conn() as conn:
        conn.execute("DELETE FROM mpay_refunds")
        conn.execute("DELETE FROM mpay_payments")
        conn.execute("DELETE FROM mpay_orders")
        conn.execute("DELETE FROM mpay_webhook_logs")
        conn.execute(
            "UPDATE mpay_control SET forced_outcome='normal', webhook_delay_seconds=0, drop_next_webhook=0, duplicate_next_webhook=0, out_of_order_next=0 WHERE id=1"
        )
    run_seed()


def test_mockpay_api_auth_and_never_stores_card_pan():
    _reset_dbs()
    app = create_app()
    with TestClient(app) as client:
        # Unauthenticated API call fails
        bad = client.post("/mockpay/api/v1/orders", json={"amount": 10000})
        assert bad.status_code == 401

        # Authenticated order creation
        headers = {
            "X-MockPay-Key": settings.mockpay_key_id,
            "X-MockPay-Secret": settings.mockpay_key_secret,
        }
        ord_resp = client.post(
            "/mockpay/api/v1/orders",
            json={"amount": 10000, "currency": "INR", "receipt": "INV-1", "callback_url": "/done"},
            headers=headers,
        )
        assert ord_resp.status_code == 200
        order_id = ord_resp.json()["order_id"]

        # Submit card 4111... -> OTP -> verify
        card_res = client.post(
            f"/mockpay/checkout/{order_id}/card",
            data={"card_number": "4111 1111 1111 1111", "expiry": "12/29", "cvv": "999"},
            follow_redirects=False,
        )
        assert card_res.status_code == 303
        otp_url = card_res.headers["location"]
        payment_id = otp_url.split("/")[-1]

        # Ensure full card number & CVV are NEVER stored in mockpay DB
        with get_mpay_conn() as conn:
            row = dict(conn.execute("SELECT * FROM mpay_payments WHERE payment_id = ?", (payment_id,)).fetchone())
            assert row["card_last4"] == "1111"
            assert row["card_network"] == "Visa"
            assert "4111111111111111" not in json.dumps(row)
            assert "999" not in json.dumps(row)

        # Wrong OTP retry, then correct OTP
        wrong = client.post(otp_url, data={"otp": "000000", "action": "verify"}, follow_redirects=False)
        assert "Incorrect+OTP" in wrong.headers["location"]

        ok = client.post(otp_url, data={"otp": "123456", "action": "verify"}, follow_redirects=False)
        assert ok.status_code == 303

        # Fee simulation: 2% of 10000 = 200; 18% GST on 200 = 36 -> net = 9764
        pay_data = client.get(f"/mockpay/api/v1/payments/{payment_id}", headers=headers).json()
        assert pay_data["status"] == "captured"
        assert pay_data["fee_paise"] == 200
        assert pay_data["tax_on_fee"] == 36
        assert pay_data["net_payout"] == 9764


def test_webhook_signature_idempotency_out_of_order_and_mismatch():
    _reset_dbs()
    app = create_app()
    with SessionLocal() as db:
        inv = db.scalar(select(Invoice).where(Invoice.is_draft.is_(False)))
        # Ensure we pick an unpaid invoice
        for cand in db.scalars(select(Invoice).where(Invoice.is_draft.is_(False))).all():
            if cand.status == "unpaid":
                inv = cand
                break
        inv_id = inv.id
        token = inv.share_token
        total = inv.total_paise

    with TestClient(app) as client:
        # Start checkout for full amount
        res = client.post(f"/pay/{token}/checkout", data={"amount_rupees": f"{total / 100:.2f}"}, follow_redirects=False)
        assert res.status_code == 303
        order_id = res.headers["location"].split("/")[-1]

        # Forged redirect without paying does NOT mark invoice paid
        fake_res = client.get(f"/pay/{token}/result?order_id={order_id}&status=success")
        assert "Pending" in fake_res.text

        # Invalid webhook signature is rejected with 401
        bad_wh = client.post(
            "/webhooks/mockpay",
            content=b'{"event_id":"e1","order":{"order_id":"x"}}',
            headers={"X-MockPay-Signature": "bad_sig"},
        )
        assert bad_wh.status_code == 401

        # Out-of-order webhook delivery: payment.captured arrives BEFORE payment.authorized
        cap_payload = json.dumps(
            {
                "event_id": "evt_ooo_cap_1",
                "event_type": "payment.captured",
                "order": {"order_id": order_id, "amount": total, "currency": "INR", "status": "paid"},
                "payment": {
                    "payment_id": "mpay_pay_ooo1",
                    "amount": total,
                    "currency": "INR",
                    "method": "upi",
                    "status": "captured",
                    "upi_id": "success@upi",
                    "fee_paise": 100,
                    "tax_on_fee": 18,
                },
            }
        ).encode("utf-8")
        wh1 = client.post("/webhooks/mockpay", content=cap_payload, headers={"X-MockPay-Signature": sign_payload(cap_payload)})
        assert wh1.status_code == 200
        assert wh1.json()["status"] == "processed"

        # Duplicate webhook with same event_id is ignored idempotently
        dup = client.post("/webhooks/mockpay", content=cap_payload, headers={"X-MockPay-Signature": sign_payload(cap_payload)})
        assert dup.status_code == 200
        assert dup.json()["status"] == "duplicate_ignored"

        # Late payment.authorized event does NOT downgrade captured -> authorized
        auth_payload = json.dumps(
            {
                "event_id": "evt_ooo_auth_1",
                "event_type": "payment.authorized",
                "order": {"order_id": order_id, "amount": total, "currency": "INR", "status": "attempted"},
                "payment": {
                    "payment_id": "mpay_pay_ooo1",
                    "amount": total,
                    "currency": "INR",
                    "method": "upi",
                    "status": "authorized",
                },
            }
        ).encode("utf-8")
        wh2 = client.post("/webhooks/mockpay", content=auth_payload, headers={"X-MockPay-Signature": sign_payload(auth_payload)})
        assert wh2.status_code == 200

        # Mismatched amount webhook rejected
        bad_amt = json.dumps(
            {
                "event_id": "evt_bad_amt",
                "event_type": "payment.captured",
                "order": {"order_id": order_id, "amount": total + 500, "currency": "INR", "status": "paid"},
            }
        ).encode("utf-8")
        wh3 = client.post("/webhooks/mockpay", content=bad_amt, headers={"X-MockPay-Signature": sign_payload(bad_amt)})
        assert wh3.status_code == 401

    with SessionLocal() as db:
        inv_after = db.scalar(select(Invoice).where(Invoice.id == inv_id))
        assert inv_after.status == "paid"
        att = db.scalar(select(PaymentAttempt).where(PaymentAttempt.mockpay_payment_id == "mpay_pay_ooo1"))
        assert att.status == "captured"


def test_reconciliation_recovers_dropped_webhook_and_partial_refund():
    _reset_dbs()
    app = create_app()
    with SessionLocal() as db:
        unpaid = next(i for i in db.scalars(select(Invoice)).all() if i.status == "unpaid")
        token = unpaid.share_token
        inv_id = unpaid.id
        total = unpaid.total_paise
        half = total // 2

    with TestClient(app) as client:
        # Drop next webhook via Control Panel
        client.post(
            "/mockpay/control",
            data={"forced_outcome": "normal", "webhook_delay_seconds": "0", "drop_next_webhook": "true"},
        )

        # Partial payment checkout
        res = client.post(f"/pay/{token}/checkout", data={"amount_rupees": f"{half / 100:.2f}"}, follow_redirects=False)
        order_id = res.headers["location"].split("/")[-1]

        # Pay by Netbanking (Approve) -> webhook was dropped!
        nb = client.post(f"/mockpay/checkout/{order_id}/netbanking", data={"bank_name": "HDFC Bank"}, follow_redirects=False)
        bank_url = nb.headers["location"]
        client.post(bank_url, data={"decision": "approve"}, follow_redirects=False)

        # Before reconciliation, local DB order is still 'created'
        with SessionLocal() as db:
            ord_row = db.scalar(select(PaymentOrder).where(PaymentOrder.mockpay_order_id == order_id))
            assert ord_row.status == "created"

            # Reconcile stale orders using PaymentProvider
            synced = reconcile_stale_orders(db, MockPayProvider(app))
            assert synced >= 1

        with SessionLocal() as db:
            inv_after = db.scalar(select(Invoice).where(Invoice.id == inv_id))
            assert inv_after.status == "partially_paid"
            assert inv_after.paid_paise == half

            # Partial refund via provider
            att = db.scalar(select(PaymentAttempt).where(PaymentAttempt.order_id == ord_row.id))
            from app.services.payment_service import refund_via_provider
            rf = refund_via_provider(db, MockPayProvider(app), att, half // 2, reason="Partial adjustment")
            assert rf.status == "processed"
            db.refresh(inv_after)
            assert inv_after.refunded_paise == half // 2
