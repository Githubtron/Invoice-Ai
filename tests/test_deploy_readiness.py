"""Tests for Render + Neon deployment readiness: external cron, DB-stored images, BASE_URL, cold start, lazy imports."""

import os
import re
import secrets
import subprocess
import sys
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import numpy as np
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from app import create_app
from app.database import Base, SessionLocal, engine, wait_for_db_ready
from app.mockpay.provider import MockPayProvider
from app.mockpay.store import get_mpay_conn, init_mockpay_db
from app.mockpay.webhook import dispatch_webhook
from app.models import (
    CronRunLog,
    Customer,
    Invoice,
    InvoiceItem,
    PaymentOrder,
    RecurringInvoice,
    ReminderLog,
    ScanRecord,
    User,
)
from app.services.payment_service import start_online_payment
from app.utils import hash_password


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m, "CSRF token not found"
    return m.group(1)


def _reset_db() -> None:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    init_mockpay_db()
    with get_mpay_conn() as conn:
        conn.execute("DELETE FROM mpay_refunds")
        conn.execute("DELETE FROM mpay_payments")
        conn.execute("DELETE FROM mpay_orders")
        conn.execute("DELETE FROM mpay_webhook_logs")


def _signup_and_login(client: TestClient, email: str = "owner@example.com") -> User:
    page = client.get("/signup")
    resp = client.post(
        "/signup",
        data={
            "csrf_token": _csrf(page.text),
            "name": "Owner",
            "business_name": "Owner Traders",
            "email": email,
            "password": "password123",
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == email))
        assert user is not None
        return user


def _make_large_noisy_png() -> bytes:
    """Create a >500KB PNG to verify DB compression enforces <=300KB."""
    rng = np.random.default_rng(42)
    arr = rng.integers(0, 256, size=(1200, 1000, 3), dtype=np.uint8)
    img = Image.fromarray(arr, mode="RGB")
    buf = BytesIO()
    img.save(buf, format="PNG")
    data = buf.getvalue()
    assert len(data) > 500 * 1024
    return data


def _mock_scan_payload(bill_no: str = "DB-IMG-001") -> str:
    import json

    return json.dumps(
        {
            "party_name": "Kaveri Supplies Pvt Ltd",
            "gstin": "29AABCK1234F1Z5",
            "phone": "9880011223",
            "buyer_phone": "",
            "address": "Jayanagar, Bengaluru",
            "buyer_name": "",
            "buyer_gstin": "",
            "bill_number": bill_no,
            "issue_date": "2026-12-15",
            "due_date": "2026-12-30",
            "line_items": [
                {
                    "description": "Printer Toner Cartridge",
                    "qty": 1.0,
                    "rate": 1000.0,
                    "gst_percent": 18.0,
                    "amount": 1000.0,
                    "confidence": 0.96,
                }
            ],
            "subtotal": 1000.0,
            "tax": 180.0,
            "discount": 0.0,
            "round_off": None,
            "total": 1180.0,
            "direction": "purchase",
            "field_confidence": {
                "party_name": 0.96,
                "gstin": 0.95,
                "phone": 0.90,
                "bill_number": 0.95,
                "issue_date": 0.96,
                "due_date": 0.90,
                "line_items": 0.96,
                "tax": 0.96,
                "total": 0.96,
            },
        }
    )


def test_cron_endpoint_auth(monkeypatch):
    _reset_db()
    monkeypatch.setenv("SCHEDULER_MODE", "external")
    monkeypatch.delenv("CRON_SECRET", raising=False)

    app = create_app()
    with TestClient(app) as client:
        assert app.state.scheduler is None
        # Unconfigured CRON_SECRET -> 503
        r_unconf = client.post("/internal/cron")
        assert r_unconf.status_code == 503

        # Configure secret -> missing/wrong returns 401
        monkeypatch.setenv("CRON_SECRET", "super-secret-cron-token")
        assert client.post("/internal/cron").status_code == 401
        assert client.post("/internal/cron", headers={"X-Cron-Secret": "wrong"}).status_code == 401

        # Valid X-Cron-Secret -> 200
        r_ok = client.post("/internal/cron", headers={"X-Cron-Secret": "super-secret-cron-token"})
        assert r_ok.status_code == 200
        assert r_ok.json()["status"] == "ok"

        # Valid Authorization: Bearer -> 200
        r_bearer = client.post(
            "/internal/cron",
            headers={"Authorization": "Bearer super-secret-cron-token"},
        )
        assert r_bearer.status_code == 200
        assert r_bearer.json()["status"] == "ok"


def test_cron_catchup_and_idempotency(monkeypatch):
    import asyncio

    _reset_db()
    monkeypatch.setenv("SCHEDULER_MODE", "external")
    monkeypatch.setenv("CRON_SECRET", "cron-secret-123")
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.setenv("BASE_URL", "https://invoiceai.example.com")

    today = date.today()
    app = create_app()
    with TestClient(app) as client:
        with SessionLocal() as db:
            user = User(
                name="Cron Owner",
                business_name="Cron Biz",
                email="cron@example.com",
                password_hash=hash_password("password123"),
            )
            db.add(user)
            db.flush()
            cust = Customer(
                user_id=user.id,
                name="Gupta Catering",
                email="gupta@example.com",
                phone="9876500001",
                auto_reminders_enabled=True,
            )
            db.add(cust)
            db.flush()

            # (a) Weekly recurring template missed 3 runs (18 days ago -> -18, -11, -4)
            rec = RecurringInvoice(
                user_id=user.id,
                customer_id=cust.id,
                template_name="Weekly Tiffin Supply",
                frequency="weekly",
                start_date=today - timedelta(days=18),
                next_run_date=today - timedelta(days=18),
                due_days=7,
                items_json='[{"description":"Tiffin Pack","quantity":1,"unit_price":"500.00","tax_rate":5}]',
                is_active=True,
            )
            db.add(rec)

            # (b) Overdue unpaid invoice due 10 days ago
            overdue_inv = Invoice(
                user_id=user.id,
                customer_id=cust.id,
                invoice_number="INV-CRON-OVR",
                issue_date=today - timedelta(days=25),
                due_date=today - timedelta(days=10),
                is_draft=False,
                share_token=secrets.token_urlsafe(12),
            )
            overdue_inv.items.append(
                InvoiceItem(description="Catering Service", quantity=1, unit_price=100000, tax_rate=18.0)
            )
            db.add(overdue_inv)

            # (c) Invoice with a dropped MockPay webhook waiting in mpay_webhook_logs
            pay_inv = Invoice(
                user_id=user.id,
                customer_id=cust.id,
                invoice_number="INV-CRON-WH",
                issue_date=today,
                due_date=today + timedelta(days=15),
                is_draft=False,
                share_token=secrets.token_urlsafe(12),
            )
            pay_inv.items.append(
                InvoiceItem(description="Online Order", quantity=1, unit_price=50000, tax_rate=0.0)
            )
            db.add(pay_inv)
            db.flush()

            provider = MockPayProvider(app)
            order = start_online_payment(
                db=db,
                provider=provider,
                invoice=pay_inv,
                amount_paise=50000,
                callback_url="/pay/test/result",
                webhook_url="https://invoiceai.example.com/webhooks/mockpay",
            )
            mpay_order_id = order.mockpay_order_id
            pay_inv_id = pay_inv.id
            user_id = user.id

        # Enqueue a dropped (undelivered) payment.captured webhook
        asyncio.run(
            dispatch_webhook(
                "payment.captured",
                {
                    "order_id": mpay_order_id,
                    "amount": 50000,
                    "currency": "INR",
                    "receipt": "INV-CRON-WH",
                    "status": "paid",
                    "webhook_url": "https://invoiceai.example.com/webhooks/mockpay",
                },
                payment={
                    "payment_id": "mpay_pay_cron01",
                    "amount": 50000,
                    "currency": "INR",
                    "method": "upi",
                    "status": "captured",
                    "upi_id": "success@upi",
                    "fee_paise": 1000,
                    "tax_on_fee": 180,
                },
                drop=True,
            )
        )

        # First cron run catches up everything
        r1 = client.post("/internal/cron", headers={"X-Cron-Secret": "cron-secret-123"})
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["recurring_created"] == 3
        assert d1["reminders_sent"] == 1
        assert d1["webhooks_retried"] == 1

        with SessionLocal() as db:
            # Verify catch-up drafts
            drafts = db.scalars(
                select(Invoice).where(Invoice.user_id == user_id, Invoice.is_draft.is_(True))
            ).all()
            assert len(drafts) == 3

            # Verify reminder logged using BASE_URL
            rem = db.scalar(select(ReminderLog).where(ReminderLog.user_id == user_id))
            assert rem is not None
            assert "https://invoiceai.example.com/pay/" in rem.message

            # Verify webhook was delivered & invoice is now paid
            paid_inv = db.get(Invoice, pay_inv_id)
            assert paid_inv is not None and paid_inv.captured_paise == 50000

            # Verify CronRunLog persisted
            logs = db.scalars(select(CronRunLog).order_by(CronRunLog.id.asc())).all()
            assert len(logs) == 1
            assert logs[0].recurring_created == 3
            assert logs[0].reminders_sent == 1
            assert logs[0].webhooks_retried == 1

        # Second cron run is completely idempotent (zero duplicates)
        r2 = client.post("/internal/cron", headers={"X-Cron-Secret": "cron-secret-123"})
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["recurring_created"] == 0
        assert d2["reminders_sent"] == 0
        assert d2["webhooks_retried"] == 0

        with SessionLocal() as db:
            assert db.scalar(select(func.count(CronRunLog.id))) == 2
            assert db.scalar(select(func.count(ReminderLog.id))) == 1


def test_db_stored_bill_images_compressed_and_authenticated(monkeypatch):
    _reset_db()
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setattr(
        "app.services.bill_extractor.litellm.completion",
        lambda **_kw: SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=_mock_scan_payload()))]
        ),
    )
    # Bypass PYTEST_CURRENT_TEST skip inside extract_bill by patching allow flag in route call via helper
    from app.services import bill_extractor

    orig_extract = bill_extractor.extract_bill

    def _extract_with_llm(raw_bytes, **kw):
        kw["allow_llm_in_tests"] = True
        return orig_extract(raw_bytes, **kw)

    monkeypatch.setattr("app.services.scan_automation.extract_bill", _extract_with_llm)

    large_png = _make_large_noisy_png()
    uploads_dir = Path("uploads")
    before_files = set(uploads_dir.rglob("*")) if uploads_dir.exists() else set()

    app = create_app()
    with TestClient(app) as client:
        owner = _signup_and_login(client, email="scanowner@example.com")
        scan_page = client.get("/scan")
        resp = client.post(
            "/scan",
            data={"csrf_token": _csrf(scan_page.text)},
            files={"bill_image": ("big_bill.png", large_png, "image/png")},
            follow_redirects=True,
        )
        assert resp.status_code == 200

        with SessionLocal() as db:
            sr = db.scalar(select(ScanRecord).where(ScanRecord.user_id == owner.id))
            assert sr is not None
            assert sr.stored_path == ""
            assert sr.image_data is not None
            assert 0 < len(sr.image_data) <= 300 * 1024
            assert sr.image_size_bytes == len(sr.image_data)
            assert sr.image_data[:2] == b"\xff\xd8"  # Valid JPEG header
            sr_id = sr.id
            inv_id = sr.invoice_id
            assert inv_id is not None

        # Zero new files written to uploads/
        after_files = set(uploads_dir.rglob("*")) if uploads_dir.exists() else set()
        assert after_files == before_files

        # Invoice detail links to authenticated source image route
        detail = client.get(f"/invoices/{inv_id}")
        assert detail.status_code == 200
        assert f"/scan/records/{sr_id}/source" in detail.text

        # Review page renders preview from DB bytes
        review = client.get(f"/scan/review/{sr_id}")
        assert review.status_code == 200
        assert "data:image/jpeg;base64," in review.text

        # Owner can download source image
        src_ok = client.get(f"/scan/records/{sr_id}/source")
        assert src_ok.status_code == 200
        assert src_ok.headers["content-type"].startswith("image/jpeg")
        assert src_ok.content[:2] == b"\xff\xd8"

    # Unauthenticated request redirects to /login
    with TestClient(app) as anon:
        src_anon = anon.get(f"/scan/records/{sr_id}/source", follow_redirects=False)
        assert src_anon.status_code in (302, 303)
        assert "/login" in src_anon.headers["location"]

    # Another user gets 404 (data isolation)
    with TestClient(app) as other:
        _signup_and_login(other, email="other@example.com")
        src_other = other.get(f"/scan/records/{sr_id}/source")
        assert src_other.status_code == 404


def test_healthz_base_url_and_cold_start_resilience(monkeypatch):
    _reset_db()
    monkeypatch.setenv("BASE_URL", "https://live-invoice.example.com")

    app = create_app()
    with TestClient(app) as client:
        hz = client.get("/healthz")
        assert hz.status_code == 200
        assert hz.json()["status"] == "ok"

        user = _signup_and_login(client, email="urlcheck@example.com")
        with SessionLocal() as db:
            cust = Customer(user_id=user.id, name="Test Co", phone="9000000001")
            db.add(cust)
            db.flush()
            inv = Invoice(
                user_id=user.id,
                customer_id=cust.id,
                invoice_number="INV-BASE-01",
                issue_date=date.today(),
                due_date=date.today() + timedelta(days=7),
                is_draft=False,
                share_token="tok-base-check",
            )
            inv.items.append(InvoiceItem(description="Service", quantity=1, unit_price=10000, tax_rate=18.0))
            db.add(inv)
            db.commit()
            inv_id = inv.id

        detail = client.get(f"/invoices/{inv_id}")
        assert detail.status_code == 200
        assert "https://live-invoice.example.com/pay/tok-base-check" in detail.text

        # Test wait_for_db_ready exponential backoff retries
        calls = {"n": 0}
        sleeps: list[float] = []

        class _FakeConn:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def execute(self, _q):
                calls["n"] += 1
                if calls["n"] < 3:
                    raise OperationalError("SELECT 1", {}, Exception("database system is starting up"))
                return 1

        class _FakeEng:
            def connect(self):
                return _FakeConn()

        wait_for_db_ready(_FakeEng(), max_attempts=4, base_delay=0.2, sleep_fn=sleeps.append)
        assert calls["n"] == 3
        assert sleeps == [0.2, 0.4]

    # Friendly "waking up" page & JSON 503 for transient DB errors
    test_app = create_app()

    @test_app.get("/_test_wake_html")
    def _boom_html():
        raise OperationalError("SELECT 1", {}, Exception("server closed the connection unexpectedly"))

    @test_app.get("/internal/_test_wake_json")
    def _boom_json():
        raise OperationalError("SELECT 1", {}, Exception("server closed the connection unexpectedly"))

    with TestClient(test_app, raise_server_exceptions=False) as c:
        r_html = c.get("/_test_wake_html")
        assert r_html.status_code == 503
        assert r_html.headers.get("retry-after") == "3"
        assert "Waking up" in r_html.text

        r_json = c.get("/internal/_test_wake_json")
        assert r_json.status_code == 503
        assert r_json.headers.get("retry-after") == "3"
        assert r_json.json()["status"] == "waking_up"


def test_lazy_loading_opencv_and_sklearn_not_imported_on_boot():
    env = os.environ.copy()
    env["SCHEDULER_MODE"] = "external"
    out = subprocess.check_output(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "from app import create_app; "
                "create_app(); "
                "print('cv2=' + str('cv2' in sys.modules)); "
                "print('sklearn=' + str('sklearn' in sys.modules))"
            ),
        ],
        env=env,
        text=True,
    )
    assert "cv2=False" in out
    assert "sklearn=False" in out
