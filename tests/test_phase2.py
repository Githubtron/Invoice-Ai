import re
from datetime import date, timedelta
from fastapi.testclient import TestClient

from app import create_app
from app.database import Base, SessionLocal, engine
from app.models import Customer, Invoice, Item, User
from app.services.invoice_service import parse_rupees_to_paise


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m, "Missing csrf_token"
    return m.group(1)


def _signup_and_login(client: TestClient, email: str, name: str = "Owner"):
    sp = client.get("/signup")
    csrf = _csrf(sp.text)
    r = client.post(
        "/signup",
        data={
            "csrf_token": csrf,
            "name": name,
            "business_name": f"{name} Biz",
            "email": email,
            "password": "password123",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303


def test_parse_rupees_to_paise_precision():
    assert parse_rupees_to_paise("1250.50") == 125050
    assert parse_rupees_to_paise("₹1,000.05") == 100005
    assert parse_rupees_to_paise("19.99") == 1999
    assert parse_rupees_to_paise("") == 0


def test_customers_items_and_invoice_lifecycle():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    app = create_app()

    with TestClient(app) as client:
        _signup_and_login(client, "owner1@example.com", "Owner One")

        # Create customer via form
        new_c = client.get("/customers/new")
        csrf = _csrf(new_c.text)
        res = client.post(
            "/customers",
            data={
                "csrf_token": csrf,
                "name": "Alpha Stores",
                "phone": "9811112222",
                "email": "alpha@example.com",
                "gst_number": "27AABCA1111B1Z1",
                "address": "Mumbai",
            },
            follow_redirects=False,
        )
        assert res.status_code == 303
        cust_url = res.headers["location"]

        # Create catalogue item
        items_page = client.get("/items")
        csrf = _csrf(items_page.text)
        client.post(
            "/items",
            data={
                "csrf_token": csrf,
                "name": "Consulting Hour",
                "description": "Tech consulting",
                "default_price": "1000.00",
                "tax_rate": "18",
                "unit": "hour",
            },
            follow_redirects=True,
        )

        # Quick-create a second customer
        res_qc = client.post(
            "/customers/quick-create",
            data={"name": "Beta Traders", "phone": "9922334455"},
            headers={"X-CSRF-Token": csrf},
        )
        assert res_qc.status_code == 200
        beta_id = res_qc.json()["id"]

        # Autosave draft invoice, then finalize via POST /invoices
        auto = client.post(
            "/invoices/autosave",
            data={
                "customer_id": str(beta_id),
                "invoice_number": "INV-TEST-001",
                "issue_date": date.today().isoformat(),
                "due_date": (date.today() + timedelta(days=10)).isoformat(),
                "discount_rupees": "100.00",
                "item_description": ["Consulting Hour"],
                "item_quantity": ["2"],
                "item_price": ["1000.00"],
                "item_tax": ["18"],
                "item_category": [""],
            },
            headers={"X-CSRF-Token": csrf},
        )
        assert auto.status_code == 200
        assert auto.json()["saved"] is True
        draft_id = auto.json()["draft_id"]

        # Publish the autosaved draft
        pub = client.post(
            "/invoices",
            data={
                "csrf_token": csrf,
                "draft_id": str(draft_id),
                "customer_id": str(beta_id),
                "invoice_number": "INV-TEST-001",
                "issue_date": date.today().isoformat(),
                "due_date": (date.today() + timedelta(days=10)).isoformat(),
                "discount_rupees": "100.00",
                "notes": "Pay quickly",
                "action": "publish",
                "item_description": ["Consulting Hour"],
                "item_quantity": ["2"],
                "item_price": ["1000.00"],
                "item_tax": ["18"],
                "item_category": [""],
            },
            follow_redirects=False,
        )
        assert pub.status_code == 303
        assert pub.headers["location"] == f"/invoices/{draft_id}"

        # Subtotal = 2000.00 (200000), Tax = 360.00 (36000), Discount = 100.00 (10000) -> Total = 2260.00
        detail = client.get(f"/invoices/{draft_id}")
        assert "2,260.00" in detail.text
        assert "unpaid" in detail.text.lower()

        # Partial payment of 1000.00 -> status partially_paid, balance 1,260.00
        client.post(
            f"/invoices/{draft_id}/record-payment",
            data={"csrf_token": csrf, "amount_rupees": "1000.00", "method": "upi", "reference": "UTR123"},
            follow_redirects=True,
        )
        detail2 = client.get(f"/invoices/{draft_id}")
        assert "partially paid" in detail2.text.lower()
        assert "1,260.00" in detail2.text

        # Remaining payment -> paid
        client.post(
            f"/invoices/{draft_id}/record-payment",
            data={"csrf_token": csrf, "amount_rupees": "1260.00", "method": "manual", "reference": "Cash"},
            follow_redirects=True,
        )
        detail3 = client.get(f"/invoices/{draft_id}")
        assert "paid" in detail3.text.lower()

        # Duplicate creates a draft
        dup = client.post(f"/invoices/{draft_id}/duplicate", data={"csrf_token": csrf}, follow_redirects=False)
        assert dup.status_code == 303
        assert "/edit" in dup.headers["location"]

        # Filter survival: filter by status=paid, open detail, verify Back to Invoices preserves filter
        filtered = client.get("/invoices?status=paid")
        assert "INV-TEST-001" in filtered.text
        detail_with_cookie = client.get(f"/invoices/{draft_id}")
        assert '/invoices?status=paid' in detail_with_cookie.text

        # Customer detail shows totals
        cust_detail = client.get(f"/customers/{beta_id}")
        assert "Beta Traders" in cust_detail.text
        assert "2,260.00" in cust_detail.text

        # Dashboard shows Paid This Month
        dash = client.get("/dashboard")
        assert "2,260.00" in dash.text


def test_user_data_isolation_on_customers_and_invoices():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    app = create_app()

    with TestClient(app) as client_a, TestClient(app) as client_b:
        _signup_and_login(client_a, "a@example.com", "User A")
        _signup_and_login(client_b, "b@example.com", "User B")

        dash_a = client_a.get("/dashboard")
        client_a.post("/dashboard/load-sample-data", data={"csrf_token": _csrf(dash_a.text)}, follow_redirects=True)

        # User B must NOT see User A's invoice #1 or customer #1
        assert client_b.get("/invoices/1").status_code == 404
        assert client_b.get("/customers/1").status_code == 404
