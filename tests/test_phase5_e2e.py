"""Phase 5 Playwright E2E journey: upload photo -> auto-create draft -> share -> MockPay -> dashboard updates.

Runs at both desktop (1280px) and mobile (390px) viewports against isolated temporary DBs.
"""

import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

PORT = 8015
BASE_URL = f"http://127.0.0.1:{PORT}"
SAMPLE_BILL = Path(__file__).resolve().parent / "scan_samples" / "synthetic" / "01_clean_printed.png"


@pytest.fixture(scope="module")
def e2e_server(tmp_path_factory):
    tmp_dir = tmp_path_factory.mktemp("phase5_e2e")
    inv_db = tmp_dir / "e2e_invoiceai.db"
    mpay_db = tmp_dir / "e2e_mockpay.db"
    env = os.environ.copy()
    env.pop("PYTEST_CURRENT_TEST", None)
    env["DATABASE_URL"] = f"sqlite:///{inv_db.as_posix()}"
    env["MOCKPAY_DB_PATH"] = str(mpay_db)
    env["E2E_UPLOADS_ROOT"] = str(tmp_dir / "uploads")
    env["NO_PROXY"] = "127.0.0.1,localhost"
    env["GROQ_API_KEY"] = "e2e-test-key"

    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "tests.e2e_scan_app:app", "--host", "127.0.0.1", "--port", str(PORT)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    os.environ["NO_PROXY"] = "127.0.0.1,localhost"
    ready = False
    for _ in range(180):
        try:
            urllib.request.urlopen(f"{BASE_URL}/health", timeout=1)
            ready = True
            break
        except Exception:
            time.sleep(0.25)
    assert ready, f"E2E server did not start on {BASE_URL} within 45s"
    yield BASE_URL
    proc.terminate()
    proc.wait()


def _assert_no_overflow(page, width: int, label: str):
    overflow = page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth")
    assert not overflow, f"Horizontal overflow on {label} at {width}px"


@pytest.mark.parametrize("width", [1280, 390])
def test_auto_create_share_mockpay_dashboard_journey(e2e_server: str, width: int):
    assert SAMPLE_BILL.is_file()
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 844})

        # 1. Sign up & verify clean dashboard
        page.goto(f"{e2e_server}/signup")
        email = f"p5_e2e_{width}_{int(time.time() * 1000)}@example.com"
        page.fill("#name", f"E2E User {width}")
        page.fill("#business_name", f"E2E Biz {width}")
        page.fill("#email", email)
        page.fill("#password", "password123")
        page.click("button[type=submit]")
        page.wait_for_url("**/dashboard")
        assert "₹0.00" in page.content()
        _assert_no_overflow(page, width, "dashboard-initial")

        # 2. Upload bill photo on /scan -> auto-created DRAFT invoice redirect
        page.goto(f"{e2e_server}/scan")
        _assert_no_overflow(page, width, "scan-page")
        page.set_input_files("#bill_image", str(SAMPLE_BILL))
        page.click('button:has-text("Scan & Extract")')
        page.wait_for_url("**/invoices/**", timeout=20000)

        content = page.content()
        assert "Auto-created from scan" in content
        assert "Sharma Kirana" in content
        assert "2,832.00" in content
        assert "View Source Bill" in content
        assert "Undo" in content
        _assert_no_overflow(page, width, "auto-created-invoice-detail")

        # 3. Finalize invoice so public share link accepts payment
        page.click('button:has-text("Finalize Invoice")')
        page.wait_for_url("**/invoices/**")
        pay_url = page.locator("#share-link-input").input_value()
        assert "/pay/" in pay_url

        # 4. Open public share link & pay through MockPay (UPI success@upi)
        page.goto(pay_url)
        _assert_no_overflow(page, width, "public-share-invoice")
        page.click('button:has-text("Pay Now")')
        page.wait_for_url("**/mockpay/checkout/**")
        _assert_no_overflow(page, width, "mockpay-checkout")

        page.click('button:has-text("UPI / QR")')
        page.fill("#upi_id", "success@upi")
        page.click('button:has-text("with UPI")')
        page.wait_for_url("**/pay/**/result**", timeout=15000)
        assert "Payment Confirmed" in page.content()
        page.click('a:has-text("Back to Invoice")')
        assert "paid" in page.content().lower()

        # 5. Dashboard updates: Paid This Month = ₹2,832.00 & Activity Feed shows auto-created count
        page.goto(f"{e2e_server}/dashboard")
        dash = page.content()
        assert "2,832.00" in dash
        assert "1 invoice auto-created today" in dash
        _assert_no_overflow(page, width, "dashboard-updated")

        browser.close()
