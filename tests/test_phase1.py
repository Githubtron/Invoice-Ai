import re
import time
from fastapi.testclient import TestClient

from app import create_app
from app.auth import SESSION_COOKIE, _session_serializer
from app.database import Base, engine


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert match, "CSRF token input not found in form HTML"
    return match.group(1)


def _setup_fresh_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def test_signup_dashboard_load_sample_data_and_search():
    _setup_fresh_db()
    app = create_app()
    with TestClient(app) as client:
        # Unauthenticated dashboard redirects to login with ?next=/dashboard
        r = client.get("/dashboard", follow_redirects=False)
        assert r.status_code == 303
        assert "/login?next=/dashboard" in r.headers["location"]

        # Signup page & POST signup
        signup_page = client.get("/signup")
        assert signup_page.status_code == 200
        csrf = _extract_csrf(signup_page.text)

        res = client.post(
            "/signup",
            data={
                "csrf_token": csrf,
                "name": "Meera Nair",
                "business_name": "",
                "email": "meera@example.com",
                "password": "secret123",
            },
            follow_redirects=False,
        )
        assert res.status_code == 303
        assert res.headers["location"] == "/dashboard"

        # Dashboard shows onboarding checklist with 0 of 4 done
        dash = client.get("/dashboard")
        assert dash.status_code == 200
        assert "0 of 4 steps complete" in dash.text
        assert "Load sample data" in dash.text

        # Update business settings -> checklist step 1 completes
        settings_page = client.get("/settings")
        csrf = _extract_csrf(settings_page.text)
        client.post(
            "/settings",
            data={
                "csrf_token": csrf,
                "name": "Meera Nair",
                "business_name": "Nair Enterprises",
                "gst_number": "32AABCN1234F1Z5",
                "phone": "9847011223",
                "address": "Kochi, Kerala",
                "default_tax_rate": "18",
            },
            follow_redirects=True,
        )

        # Load sample data
        dash2 = client.get("/dashboard")
        assert "Nair Enterprises" in dash2.text
        csrf = _extract_csrf(dash2.text)
        loaded = client.post("/dashboard/load-sample-data", data={"csrf_token": csrf}, follow_redirects=True)
        assert loaded.status_code == 200
        assert "3 of 4 steps complete" in loaded.text

        # Global search works
        search_res = client.get("/search?q=Sharma")
        assert search_res.status_code == 200
        assert "Sharma Kirana" in search_res.text

        # All nav pages load cleanly
        for path in ["/invoices", "/invoices/new", "/customers", "/items", "/payments", "/scan", "/assistant", "/settings"]:
            resp = client.get(path)
            assert resp.status_code == 200, f"{path} failed with {resp.status_code}"


def test_csrf_protection_and_session_expiry_returns_user():
    _setup_fresh_db()
    app = create_app()
    with TestClient(app) as client:
        # Missing CSRF token fails with 403
        bad = client.post("/signup", data={"name": "X", "email": "x@example.com", "password": "password123"})
        assert bad.status_code == 403

        # Sign up cleanly
        sp = client.get("/signup")
        csrf = _extract_csrf(sp.text)
        client.post(
            "/signup",
            data={"csrf_token": csrf, "name": "Dev", "email": "dev@example.com", "password": "password123"},
            follow_redirects=False,
        )

        # Simulate expired session cookie (timestamp 2 days in the past)
        expired_token = _session_serializer.dumps({"uid": 1})
        # Monkeypatch signer timestamp check by setting a cookie signed in the past via serializer internals
        import app.auth as auth_mod
        orig_max_age = auth_mod.SESSION_MAX_AGE
        try:
            # Force immediate expiration check by setting cookie and testing with 0s max_age or patching read_session_user_id
            old_read = auth_mod.read_session_user_id

            def fake_expired_read(req, max_age=orig_max_age):
                if req.cookies.get(SESSION_COOKIE) == expired_token:
                    return None, True
                return old_read(req, max_age=max_age)

            auth_mod.read_session_user_id = fake_expired_read
            client.cookies.set(SESSION_COOKIE, expired_token)

            r = client.get("/invoices?status=overdue", follow_redirects=False)
            assert r.status_code == 303
            assert "/login?next=/invoices%3Fstatus%3Doverdue" in r.headers["location"]

            # Follow redirect to login page and verify expiry message + next preservation
            login_page = client.get(r.headers["location"])
            assert "session expired" in login_page.text.lower()
            login_csrf = _extract_csrf(login_page.text)
        finally:
            auth_mod.read_session_user_id = old_read

        # Logging back in returns user to /invoices?status=overdue
        logged_in = client.post(
            "/login",
            data={
                "csrf_token": login_csrf,
                "email": "dev@example.com",
                "password": "password123",
                "next": "/invoices?status=overdue",
            },
            follow_redirects=False,
        )
        assert logged_in.status_code == 303
        assert logged_in.headers["location"] == "/invoices?status=overdue"
