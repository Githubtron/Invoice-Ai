from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import create_app
from app.database import Base, SessionLocal, engine
from app.models import Invoice
from seed import main as run_seed


def test_pdf_download_and_public_share_link():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    run_seed()

    with SessionLocal() as db:
        inv = db.scalar(select(Invoice).where(Invoice.is_draft.is_(False)))
        assert inv is not None
        inv_id = inv.id
        inv_num = inv.invoice_number
        token = inv.share_token

    app = create_app()
    with TestClient(app) as client:
        # Public invoice page works WITHOUT login
        pub = client.get(f"/pay/{token}")
        assert pub.status_code == 200
        assert inv_num in pub.text
        assert "Aarav Enterprises" in pub.text

        # Public PDF works WITHOUT login and returns valid PDF bytes
        pdf = client.get(f"/pay/{token}/pdf")
        assert pdf.status_code == 200
        assert pdf.headers["content-type"] == "application/pdf"
        assert pdf.content.startswith(b"%PDF-1.")
        assert len(pdf.content) > 1000

        # Private PDF requires login
        priv_anon = client.get(f"/invoices/{inv_id}/pdf", follow_redirects=False)
        assert priv_anon.status_code == 303
        assert "/login" in priv_anon.headers["location"]

        # Expired token shows expired page and 410 on PDF
        with SessionLocal() as db:
            db_inv = db.scalar(select(Invoice).where(Invoice.id == inv_id))
            db_inv.share_token_expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
            db.commit()

        exp_page = client.get(f"/pay/{token}")
        assert exp_page.status_code == 200
        assert "Link Expired" in exp_page.text
        assert client.get(f"/pay/{token}/pdf").status_code == 410
