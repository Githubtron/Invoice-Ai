"""End-to-end Playwright smoke tests across desktop (1280px) and mobile (390px) viewports."""

import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright
from sqlalchemy import select

from app.database import Base, SessionLocal, engine
from app.mockpay.store import get_mpay_conn, init_mockpay_db
from app.models import Invoice
from seed import main as run_seed

PORT = 8011
BASE_URL = f"http://127.0.0.1:{PORT}"


@pytest.fixture(scope="module")
def live_server():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    init_mockpay_db()
    with get_mpay_conn() as conn:
        conn.execute("DELETE FROM mpay_refunds")
        conn.execute("DELETE FROM mpay_payments")
        conn.execute("DELETE FROM mpay_orders")
        conn.execute("DELETE FROM mpay_webhook_logs")
    run_seed()

    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "run:app", "--host", "127.0.0.1", "--port", str(PORT)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ready = False
    for _ in range(160):
        try:
            urllib.request.urlopen(f"{BASE_URL}/health", timeout=1)
            ready = True
            break
        except Exception:
            time.sleep(0.25)
    assert ready, f"Live server did not start on {BASE_URL} within 40s"
    yield BASE_URL
    proc.terminate()
    proc.wait()


def _assert_no_overflow(page, width: int, label: str):
    overflow = page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth")
    assert not overflow, f"Horizontal overflow on {label} at {width}px"


@pytest.mark.parametrize("width", [1280, 390])
def test_smoke_journeys_desktop_and_mobile(live_server: str, tmp_path: Path, width: int):
    # Create a sample bill image for Journey 4
    bill_img = tmp_path / "bill.png"
    img = Image.new("RGB", (500, 260), color="white")
    ImageDraw.Draw(img).text((20, 20), "DEMO BILL\nItem 100.00", fill="black")
    img.save(bill_img, format="PNG")

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 844})

        # Journey 1: Sign up and create the first invoice (without browser Back button)
        page.goto(f"{live_server}/signup")
        email = f"smoke_{width}_{int(time.time() * 1000)}@example.com"
        page.fill("#name", f"Smoke {width}")
        page.fill("#business_name", f"Smoke Biz {width}")
        page.fill("#email", email)
        page.fill("#password", "password123")
        page.click("button[type=submit]")
        page.wait_for_url("**/dashboard")
        _assert_no_overflow(page, width, "dashboard")

        # Create customer via inline quick-add on New Invoice page
        page.goto(f"{live_server}/invoices/new")
        page.click('button:has-text("+ New customer")')
        page.fill("#qc-name", f"First Customer {width}")
        page.click('button:has-text("Add & Select")')
        page.wait_for_timeout(300)

        page.fill("#desc-0", "Monthly Retainer")
        page.fill("#price-0", "1000")
        page.click('button[value="publish"]')
        page.wait_for_url("**/invoices/**")
        assert "1,180.00" in page.content()
        _assert_no_overflow(page, width, "first-invoice-detail")

        # Log out and sign in as seeded demo user for returning-customer, MockPay, Scan, and Edit journeys
        if width == 1280:
            page.click('aside.sidebar button:has-text("Log out")')
        else:
            page.click("button.mobile-menu-btn")
            page.click('aside.mobile-drawer button:has-text("Log out")')
        page.wait_for_url("**/login")

        page.fill("#email", "demo@example.com")
        page.fill("#password", "password123")
        page.click("button[type=submit]")
        page.wait_for_url("**/dashboard")

        # Journey 2: Bill a returning customer
        page.goto(f"{live_server}/invoices/new")
        page.fill("#customer-search", "Sharma")
        page.locator("button.autocomplete-item:has-text('Sharma')").first.click()
        page.fill("#desc-0", "Thermal")
        page.locator("button.autocomplete-item:has-text('Thermal')").first.click()
        page.click('button[value="publish"]')
        page.wait_for_url("**/invoices/**")
        assert "Sharma Kirana" in page.content()

        # Copy public payment link from the newly created invoice detail page
        pay_url = page.locator("#share-link-input").input_value()

        # Journey 3: Pay through MockPay (failure -> retry -> success)
        page.goto(pay_url)
        _assert_no_overflow(page, width, "public-invoice")
        page.click('button:has-text("Pay Now")')
        page.wait_for_url("**/mockpay/checkout/**")
        _assert_no_overflow(page, width, "mockpay-checkout")

        # Fail with declined card first
        page.click('button:has-text("Card (3DS OTP)")')
        page.fill("#card_number", "4000 0000 0000 0002")
        page.click('button:has-text("Continue to 3-D Secure OTP")')
        page.wait_for_url("**/otp/**")
        page.fill("#otp", "123456")
        page.click('button[value="verify"]')
        page.wait_for_selector("text=Previous attempt failed")

        # Retry with UPI success@upi
        page.click('button:has-text("UPI / QR")')
        page.fill("#upi_id", "success@upi")
        page.click('button:has-text("with UPI")')
        page.wait_for_url("**/pay/**/result**", timeout=10000)
        assert "Payment Confirmed" in page.content()
        page.click('a:has-text("Back to Invoice")')
        assert "paid" in page.content().lower()

        # Journey 4: Scan a bill
        page.goto(f"{live_server}/scan")
        page.set_input_files("#bill_image", str(bill_img))
        page.click('button:has-text("Scan & Extract")')
        page.wait_for_selector('h2:has-text("Original Bill Image")')
        _assert_no_overflow(page, width, "scan-result")
        page.select_option("#scan-customer", index=1)
        page.fill("#s-desc-0", f"Scanned Bill {width}")
        page.fill("#s-rate-0", "350")
        page.click('button[value="publish"]')
        page.wait_for_url("**/invoices/**")
        assert f"Scanned Bill {width}" in page.content()

        # Journey 5: Find and fix an old invoice (no Back button)
        page.goto(f"{live_server}/invoices?status=draft")
        _assert_no_overflow(page, width, "invoices-list")
        page.locator("table a[href^='/invoices/']").first.click()
        page.wait_for_url("**/invoices/**")
        page.click('a:has-text("Edit")')
        page.wait_for_url("**/edit")
        page.fill("#notes", f"Fixed note {width}")
        page.click('button[value="publish"]')
        page.wait_for_url("**/invoices/**")
        assert f"Fixed note {width}" in page.content()

        browser.close()
