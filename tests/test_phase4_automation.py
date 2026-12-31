"""Phase 4 tests: restart-safe draft-only recurring invoices (APScheduler), Quick-Add preview+confirm,
once-only overdue reminders with SMTP_TEST_RECIPIENT safety redirect, and dashboard activity feed."""

import json
import re
from datetime import date, timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app import create_app
from app.database import Base, SessionLocal, engine
from app.models import (
    ActivityLog,
    Customer,
    Invoice,
    InvoiceItem,
    RecurringInvoice,
    RecurringInvoiceRun,
    ReminderLog,
    User,
)
from app.services.activity_service import log_activity
from app.services.quick_add_service import create_draft_from_text, parse_quick_add_fallback
from app.services.recurring_service import (
    advance_run_date,
    process_due_recurring_invoices,
    run_recurring_invoice,
)
from app.services.reminder_service import process_overdue_reminders, send_invoice_reminder


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m
    return m.group(1)


def _reset_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def _signup_and_login(client: TestClient, name="Phase4 Owner", email="p4@example.com"):
    sp = client.get("/signup")
    client.post(
        "/signup",
        data={"csrf_token": _csrf(sp.text), "name": name, "email": email, "password": "password123"},
        follow_redirects=True,
    )
    with SessionLocal() as db:
        return db.scalar(select(User).where(User.email == email))


def _mock_llm_response(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))]
    )


class _FakeSMTP:
    sent_messages: list = []

    def __init__(self, host, port, timeout=15):
        self.host = host
        self.port = port

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def starttls(self):
        pass

    def login(self, _u, _p):
        pass

    def send_message(self, msg):
        self.__class__.sent_messages.append(msg)


def test_recurring_draft_only_restart_safe_no_duplicates():
    # Calendar math including month-end clamping
    assert advance_run_date(date(2026, 1, 10), "weekly") == date(2026, 1, 17)
    assert advance_run_date(date(2026, 1, 31), "monthly") == date(2026, 2, 28)
    assert advance_run_date(date(2026, 11, 30), "quarterly") == date(2027, 2, 28)

    _reset_db()
    app = create_app()
    with TestClient(app) as client:
        # APScheduler started with both Phase 4 jobs registered
        job_ids = {j.id for j in app.state.scheduler.get_jobs()}
        assert "recurring_invoices_tick" in job_ids
        assert "overdue_reminders_tick" in job_ids

        user = _signup_and_login(client, email="rec@example.com")
        with SessionLocal() as db:
            cust = Customer(user_id=user.id, name="Mehta Tech", phone="9000011111")
            db.add(cust)
            db.commit()
            db.refresh(cust)
            cust_id = cust.id

        page = client.get("/recurring")
        assert page.status_code == 200
        assert "always saved safely as" in page.text

        # Create monthly recurring template via route (even if auto_finalize=1 posted, forced Draft!)
        start_d = date.today().isoformat()
        end_d = (date.today() + timedelta(days=5)).isoformat()
        resp = client.post(
            "/recurring",
            data={
                "csrf_token": _csrf(page.text),
                "template_name": "Monthly Maintenance",
                "customer_id": str(cust_id),
                "frequency": "monthly",
                "start_date": start_d,
                "end_date": end_d,
                "due_days": "10",
                "discount_rupees": "0.00",
                "auto_finalize": "1",
                "item_description": ["Website Maintenance"],
                "item_quantity": ["1"],
                "item_price": ["15000.00"],
                "item_tax": ["18"],
            },
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert "Monthly Maintenance" in resp.text

        with SessionLocal() as db:
            rec = db.scalar(select(RecurringInvoice).where(RecurringInvoice.user_id == user.id))
            assert rec is not None
            assert rec.auto_finalize is False
            rec_id = rec.id
            orig_period = rec.next_run_date

        # Pause skips scheduled due run
        tog = client.post(f"/recurring/{rec_id}/toggle", data={"csrf_token": _csrf(resp.text)}, follow_redirects=True)
        assert "Paused" in tog.text
        with SessionLocal() as db:
            assert process_due_recurring_invoices(db, today=date.today()) == []

        # Resume and run via route ("Run Now") -> generates DRAFT invoice & deactivates past end_date
        tog2 = client.post(f"/recurring/{rec_id}/toggle", data={"csrf_token": _csrf(tog.text)}, follow_redirects=True)
        ran = client.post(f"/recurring/{rec_id}/run-now", data={"csrf_token": _csrf(tog2.text)}, follow_redirects=True)
        assert ran.status_code == 200

        with SessionLocal() as db:
            rec_after = db.get(RecurringInvoice, rec_id)
            assert rec_after.run_count == 1
            assert rec_after.is_active is False
            inv = db.get(Invoice, rec_after.last_invoice_id)
            assert inv is not None and inv.is_draft is True
            assert inv.subtotal_paise == 1500000
            assert inv.tax_paise == 270000
            assert inv.total_paise == 1770000
            assert db.scalar(select(func.count(RecurringInvoiceRun.id))) == 1

            # Simulate restart where next_run_date was rolled back / stale on same scheduled period:
            rec_after.next_run_date = orig_period
            rec_after.is_active = True
            db.commit()
            assert run_recurring_invoice(db, rec_after, run_date=date.today(), trigger="scheduled") is None
            assert db.scalar(select(func.count(Invoice.id)).where(Invoice.user_id == user.id)) == 1


def test_quick_add_preview_confirm_before_saving(monkeypatch):
    # Offline regex parser handles the exact example prompt
    spec = parse_quick_add_fallback("Bill Mehta Tech 15000 for website maintenance with 18% GST")
    assert spec.customer_name == "Mehta Tech"
    assert spec.line_items[0].rate == 15000.0
    assert spec.line_items[0].gst_percent == 18.0

    # Also handles qty @ rate and "no GST"
    spec2 = parse_quick_add_fallback("Invoice Sharma Store Rs 2,500 for 5 rice bags @ 500 no GST")
    assert spec2.customer_name == "Sharma Store"
    assert spec2.line_items[0].qty == 5.0
    assert spec2.line_items[0].rate == 500.0
    assert spec2.line_items[0].gst_percent == 0.0

    # Mocked LLM service path via Pydantic schema + fuzzy match existing customer + always DRAFT
    _reset_db()
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setattr(
        "app.services.quick_add_service.litellm.completion",
        lambda **_kw: _mock_llm_response(
            {
                "customer_name": "Mehta Tech Solutions",
                "line_items": [
                    {
                        "description": "Website maintenance",
                        "qty": 1.0,
                        "rate": 15000.0,
                        "gst_percent": 18.0,
                        "amount": 15000.0,
                    }
                ],
                "issue_date": None,
                "due_days": 15,
                "discount": 0.0,
                "notes": "",
                "direction": "sales",
            }
        ),
    )

    with SessionLocal() as db:
        u = User(name="Owner", email="qa@example.com", password_hash="x", default_tax_rate=18.0)
        db.add(u)
        db.flush()
        existing = Customer(user_id=u.id, name="Mehta Tech Solutions Pvt Ltd")
        db.add(existing)
        db.commit()
        db.refresh(u)

        inv, parsed_spec, created_new = create_draft_from_text(
            db, u, "Bill Mehta Tech 15000 for website maintenance with 18% GST", allow_llm_in_tests=True
        )
        assert parsed_spec.extractor_used == "llm"
        assert created_new is False
        assert inv.customer_id == existing.id
        assert inv.is_draft is True
        assert inv.total_paise == 1770000

    # HTTP 2-step flow: POST /invoices/quick-add ONLY previews (0 DB writes); confirm saves draft
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    app = create_app()
    with TestClient(app) as client:
        user = _signup_and_login(client, email="qa_http@example.com")
        dash = client.get("/dashboard")
        preview_resp = client.post(
            "/invoices/quick-add",
            data={
                "csrf_token": _csrf(dash.text),
                "prompt_text": "Bill Gupta Catering 4500 for lunch boxes no GST",
            },
        )
        assert preview_resp.status_code == 200
        assert "Preview &amp; Confirm Draft" in preview_resp.text
        assert "Nothing has been saved yet" in preview_resp.text
        assert "Gupta Catering" in preview_resp.text
        assert "₹4,500.00" in preview_resp.text

        # Confirm NOTHING was saved yet!
        with SessionLocal() as db:
            assert db.scalar(select(func.count(Invoice.id)).where(Invoice.user_id == user.id)) == 0
            assert db.scalar(select(func.count(Customer.id)).where(Customer.user_id == user.id)) == 0

        # Now user confirms -> saves as DRAFT
        confirm_resp = client.post(
            "/invoices/quick-add/confirm",
            data={
                "csrf_token": _csrf(preview_resp.text),
                "prompt_text": "Bill Gupta Catering 4500 for lunch boxes no GST",
                "customer_id": "",
                "new_customer_name": "Gupta Catering",
                "issue_date": date.today().isoformat(),
                "due_date": (date.today() + timedelta(days=15)).isoformat(),
                "discount_rupees": "0.00",
                "direction": "sales",
                "item_description": ["Lunch boxes"],
                "item_category": ["Kitchen Supplies"],
                "item_quantity": ["1"],
                "item_price": ["4500.00"],
                "item_tax": ["0"],
                "notes": "Confirmed draft",
            },
            follow_redirects=True,
        )
        assert confirm_resp.status_code == 200
        assert "Gupta Catering" in confirm_resp.text
        assert "₹4,500.00" in confirm_resp.text
        with SessionLocal() as db:
            invs = db.scalars(select(Invoice).where(Invoice.user_id == user.id)).all()
            assert len(invs) == 1
            assert invs[0].is_draft is True
            assert invs[0].total_paise == 450000


def test_overdue_reminders_never_twice_test_redirect_optout_and_log(monkeypatch):
    _reset_db()
    _FakeSMTP.sent_messages = []
    app = create_app()
    with TestClient(app) as client:
        user = _signup_and_login(client, email="rem@example.com")
        with SessionLocal() as db:
            c_on = Customer(
                user_id=user.id,
                name="Gupta Catering",
                email="real_customer@example.com",
                phone="9000012345",
                auto_reminders_enabled=True,
            )
            c_off = Customer(
                user_id=user.id,
                name="No Remind Co",
                email="off@example.com",
                phone="9000099999",
                auto_reminders_enabled=False,
            )
            db.add_all([c_on, c_off])
            db.flush()

            inv_on = Invoice(
                user_id=user.id,
                customer_id=c_on.id,
                invoice_number="REM-101",
                issue_date=date.today() - timedelta(days=20),
                due_date=date.today() - timedelta(days=5),
                is_draft=False,
                share_token="tok_rem_101",
            )
            inv_on.items.append(InvoiceItem(description="Catering", quantity=1, unit_price=500000, tax_rate=0.0))

            inv_off = Invoice(
                user_id=user.id,
                customer_id=c_off.id,
                invoice_number="REM-102",
                issue_date=date.today() - timedelta(days=20),
                due_date=date.today() - timedelta(days=5),
                is_draft=False,
                share_token="tok_rem_102",
            )
            inv_off.items.append(InvoiceItem(description="Supply", quantity=1, unit_price=200000, tax_rate=0.0))
            db.add_all([inv_on, inv_off])
            db.commit()
            c_on_id = c_on.id
            inv_on_id = inv_on.id

        # SMTP configured WITH SMTP_TEST_RECIPIENT -> email redirects ONLY to owner's test address!
        monkeypatch.setenv("SMTP_HOST", "smtp.example.local")
        monkeypatch.setenv("SMTP_FROM", "billing@example.local")
        monkeypatch.setenv("SMTP_TEST_RECIPIENT", "owner_test@example.local")
        with SessionLocal() as db:
            sent1 = process_overdue_reminders(
                db, user_id=user.id, base_url="http://test.local", cooldown_days=0, smtp_factory=_FakeSMTP
            )
            assert len(sent1) == 1
            assert sent1[0].invoice_id == inv_on_id
            assert sent1[0].status == "sent"
            assert sent1[0].recipient == "owner_test@example.local"
            assert "https://wa.me/919000012345?text=" in sent1[0].whatsapp_url
            assert len(_FakeSMTP.sent_messages) == 1
            assert _FakeSMTP.sent_messages[0]["To"] == "owner_test@example.local"
            assert "[TEST -> real_customer@example.com]" in _FakeSMTP.sent_messages[0]["Subject"]

            # Even with cooldown_days=0, the same overdue reminder is NEVER sent twice!
            sent2 = process_overdue_reminders(
                db, user_id=user.id, base_url="http://test.local", cooldown_days=0, smtp_factory=_FakeSMTP
            )
            assert sent2 == []
            assert len(_FakeSMTP.sent_messages) == 1

            inv_full = db.get(Invoice, inv_on_id)
            _ = inv_full.customer
            assert send_invoice_reminder(db, db.get(User, user.id), inv_full, smtp_factory=_FakeSMTP) is None

        # Per-customer toggle route + sent log visible on /reminders
        rem_page = client.get("/reminders")
        assert rem_page.status_code == 200
        assert "Gupta Catering" in rem_page.text
        assert "REM-101" in rem_page.text
        assert "Safety redirect active:" in rem_page.text
        assert "owner_test@example.local" in rem_page.text
        assert "Sent Reminder Log" in rem_page.text

        # Re-POSTing manual send skips duplicate cleanly
        dup_post = client.post(
            f"/reminders/send/{inv_on_id}",
            data={"csrf_token": _csrf(rem_page.text)},
            follow_redirects=True,
        )
        assert dup_post.status_code == 200
        with SessionLocal() as db:
            assert db.scalar(select(func.count(ReminderLog.id)).where(ReminderLog.invoice_id == inv_on_id)) == 1

        toggled = client.post(
            f"/customers/{c_on_id}/toggle-reminders",
            data={"csrf_token": _csrf(rem_page.text), "next": "/reminders"},
            follow_redirects=True,
        )
        assert toggled.status_code == 200
        with SessionLocal() as db:
            assert db.get(Customer, c_on_id).auto_reminders_enabled is False


def test_dashboard_activity_feed_renders_daily_summary_and_events():
    _reset_db()
    app = create_app()
    with TestClient(app) as client:
        user = _signup_and_login(client, email="feed@example.com")
        with SessionLocal() as db:
            for idx in range(1, 4):
                log_activity(db, user.id, "scan_auto_created", f"Auto-created draft SCAN-{idx} for Demo Store", link_url="/invoices")
            log_activity(db, user.id, "reminder_sent", "Reminder sent to Gupta Catering", detail="Invoice REM-101 (sent)")
            db.commit()

        dash = client.get("/dashboard")
        assert dash.status_code == 200
        assert "Activity Feed" in dash.text
        assert "3 invoices auto-created today" in dash.text
        assert "Reminder sent to Gupta Catering" in dash.text
        assert "Quick-Add:" in dash.text
        assert "Preview Draft" in dash.text
