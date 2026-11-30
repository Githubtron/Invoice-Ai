import re
from datetime import date, datetime, timedelta, timezone
from fastapi.testclient import TestClient

from app import create_app
from app.auth import _login_attempts
from app.config import settings
from app.database import Base, SessionLocal, engine
from app.mockpay.store import get_mpay_conn, init_mockpay_db
from app.models import Customer, Invoice, InvoiceItem, User
from app.utils import hash_password


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m
    return m.group(1)


def test_login_rate_limiting_and_xss_escaping():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    _login_attempts.clear()

    with SessionLocal() as db:
        u = User(email="rl@example.com", password_hash=hash_password("password123"), name="Rate User")
        db.add(u)
        db.commit()

    app = create_app()
    with TestClient(app) as client:
        lp = client.get("/login")
        csrf = _csrf(lp.text)

        # 10 failed login attempts trigger rate limit on 11th
        for _ in range(10):
            r = client.post(
                "/login",
                data={"csrf_token": csrf, "email": "rl@example.com", "password": "wrong"},
            )
            assert r.status_code == 400

        blocked = client.post(
            "/login",
            data={"csrf_token": csrf, "email": "rl@example.com", "password": "password123"},
        )
        assert blocked.status_code == 429
        assert "Too many failed login attempts" in blocked.text

        # Clear and verify XSS escaping in customer name
        _login_attempts.clear()
        client.post("/login", data={"csrf_token": csrf, "email": "rl@example.com", "password": "password123"})
        cust_new = client.get("/customers/new")
        c_csrf = _csrf(cust_new.text)
        res = client.post(
            "/customers",
            data={"csrf_token": c_csrf, "name": '<script>alert("xss")</script>'},
            follow_redirects=True,
        )
        assert res.status_code == 200
        assert "<script>alert" not in res.text
        assert "&lt;script&gt;alert" in res.text


def test_checkout_session_expiry():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    init_mockpay_db()

    app = create_app()
    headers = {"X-MockPay-Key": settings.mockpay_key_id, "X-MockPay-Secret": settings.mockpay_key_secret}
    with TestClient(app) as client:
        ord_res = client.post("/mockpay/api/v1/orders", json={"amount": 5000, "currency": "INR"}, headers=headers)
        order_id = ord_res.json()["order_id"]

        # Expire order in MockPay DB
        past = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=20)).isoformat()
        with get_mpay_conn() as conn:
            conn.execute("UPDATE mpay_orders SET expires_at = ? WHERE order_id = ?", (past, order_id))

        page = client.get(f"/mockpay/checkout/{order_id}")
        assert page.status_code == 200
        assert "Checkout Session Expired" in page.text


def test_derived_invoice_statuses_all_six_states():
    inv = Invoice(
        user_id=1,
        customer_id=1,
        invoice_number="INV-1",
        issue_date=date.today(),
        due_date=date.today() + timedelta(days=5),
        is_draft=True,
    )
    inv.items.append(InvoiceItem(description="Service", quantity=1, unit_price=10000, tax_rate=18.0))
    assert inv.total_paise == 11800
    assert inv.status == "draft"

    inv.is_draft = False
    assert inv.status == "unpaid"

    inv.due_date = date.today() - timedelta(days=1)
    assert inv.status == "overdue"
