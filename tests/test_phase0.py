from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app import create_app
from app.database import Base, SessionLocal, engine
from app.models import Customer, Invoice, PaymentAttempt, User
from seed import main as run_seed


def test_health_and_404():
    app = create_app()
    with TestClient(app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

        missing = client.get("/does-not-exist")
        assert missing.status_code == 404
        assert "Page not found" in missing.text


def test_seed_creates_mixed_invoice_states():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    run_seed()

    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "demo@example.com"))
        assert user is not None

        customer_count = db.scalar(select(func.count(Customer.id)).where(Customer.user_id == user.id))
        assert customer_count == 6

        invoices = db.scalars(select(Invoice).where(Invoice.user_id == user.id)).all()
        assert len(invoices) == 20

        statuses = {inv.status for inv in invoices}
        assert statuses == {"draft", "unpaid", "partially_paid", "paid", "overdue", "refunded"}

        payment_count = db.scalar(select(func.count(PaymentAttempt.id)))
        assert payment_count >= 10
