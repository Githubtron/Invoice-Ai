"""Phase 2 tests: Pydantic validation, reconciliation, Vision LLM mock, regex fixes, customer matching, PDF, privacy toggle, offline assets."""

import io
import json
import re
from types import SimpleNamespace

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from reportlab.pdfgen import canvas

from app import create_app
from app.database import Base, SessionLocal, engine
from app.models import Customer, User
from app.services.bill_extractor import (
    BillExtractionResult,
    ExtractedLineItem,
    extract_bill,
    extract_bill_with_vision_llm,
    reconcile_totals,
)
from app.services.customer_matcher import match_customer
from app.services.ocr_service import load_document_pages, parse_bill_text


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m
    return m.group(1)


def _make_bill_png(text: str = "DEMO BILL\nItem 100.00") -> bytes:
    img = Image.new("RGB", (600, 300), color="white")
    ImageDraw.Draw(img).text((20, 20), text, fill="black")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_two_page_pdf() -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(500, 600))
    c.drawString(50, 540, "Sharma Kirana Store")
    c.drawString(50, 510, "Invoice No: SK-PDF-01")
    c.drawString(50, 480, "Rice 5kg 2 x 450.00 900.00")
    c.showPage()
    c.drawString(50, 540, "Grand Total: Rs. 900.00")
    c.showPage()
    c.save()
    return buf.getvalue()


def test_regex_fixes_all_four_diagnosed_bugs():
    # Bug 1, 2, 3: TAX INVOICE header, Subtotal before Grand Total, leading Sr column
    clean_bill = """TAX INVOICE

Sharma Kirana & General Store
42 MG Road, Indiranagar, Bengaluru 560038
Phone: 9845012345 | GSTIN: 27AABCS1429B1Z5

Invoice No: SK-2026-108 Date: 14/11/2026
Due Date: 29/11/2026

Sr Description Qty Rate (Rs) Amount
1 Basmati Rice 5kg 2 450.00 900.00
2 Sunflower Oil 5L 1 750.00 750.00
3 Toor Dal 2kg 3 250.00 750.00
Subtotal: Rs. 2,400.00
GST (18%): Rs. 432.00
Grand Total: Rs. 2,832.00
"""
    p1 = parse_bill_text(clean_bill)
    assert p1["invoice_number"] == "SK-2026-108"
    assert p1["invoice_number"] != "Sharma"
    assert p1["total_paise"] == 283200
    assert p1["subtotal_paise"] == 240000
    assert p1["tax_paise"] == 43200
    assert p1["gstin"] == "27AABCS1429B1Z5"
    assert p1["phone"] == "9845012345"
    assert p1["due_date"] == "2026-11-29"
    assert len(p1["items"]) == 3
    assert p1["items"][0]["description"] == "Basmati Rice 5kg"
    assert p1["items"][0]["quantity"] == 2.0
    assert p1["items"][0]["unit_price"] == "450.00"

    # Bug 4: Multi-column GST table with HSN, CGST, SGST, Total + two-column vendor header
    gst_bill = """TAX INVOICE

Patel Hardware & Electricals Invoice No: PH/26-27/551
Plot 45, GIDC Estate, Ahmedabad 382445
GSTIN: 24AABPP7410D1Z2
Invoice Date: 10-11-2026
Bill To: Aarav Enterprises & Services
GSTIN: 27AABCA1234F1Z5
Sr Description HSN Qty Rate Taxable CGST 9% SGST 9% Total
1 LED Floodlight 50W 9405 4 850.00 3400.00 306.00 306.00 4012.00
2 Copper Cable Roll 8544 1 1600.00 1600.00 144.00 144.00 1888.00
Taxable Value: Rs. 5,000.00
CGST @ 9%: Rs. 450.00
SGST @ 9%: Rs. 450.00
Grand Total: Rs. 5,900.00
"""
    p2 = parse_bill_text(gst_bill)
    assert p2["vendor"] == "Patel Hardware & Electricals"
    assert p2["invoice_number"] == "PH/26-27/551"
    assert p2["gstin"] == "24AABPP7410D1Z2"
    assert p2["total_paise"] == 590000
    assert len(p2["items"]) == 2
    assert p2["items"][0]["description"] == "LED Floodlight 50W"
    assert p2["items"][0]["quantity"] == 4.0
    assert p2["items"][0]["unit_price"] == "850.00"
    assert p2["items"][0]["tax_rate"] == 18.0


def test_totals_reconciliation_flags_mismatch_and_lowers_confidence():
    ok = BillExtractionResult(
        party_name="Test Vendor",
        line_items=[ExtractedLineItem(description="Item A", qty=2, rate=500, gst_percent=18, amount=1000)],
        tax=180.0,
        discount=30.0,
        total=1150.0,
        field_confidence={"total": 0.95, "line_items": 0.92},
    )
    ok = reconcile_totals(ok)
    assert ok.totals_reconciled is True
    assert ok.field_confidence["total"] == 0.95

    bad = BillExtractionResult(
        party_name="Test Vendor",
        line_items=[ExtractedLineItem(description="Item A", qty=2, rate=500, gst_percent=18, amount=1000)],
        tax=180.0,
        discount=0.0,
        total=1500.0,
        field_confidence={"total": 0.95, "line_items": 0.92},
    )
    bad = reconcile_totals(bad)
    assert bad.totals_reconciled is False
    assert "Totals mismatch" in bad.totals_mismatch_note
    assert bad.field_confidence["total"] <= 0.45
    assert bad.field_confidence["line_items"] <= 0.45


def test_vision_llm_strips_think_tags_and_falls_back_on_error(monkeypatch):
    fake_payload = {
        "party_name": "Sharma Kirana Store",
        "gstin": "27AABCS1429B1Z5",
        "phone": "9845012345",
        "address": "MG Road",
        "bill_number": "SK-999",
        "issue_date": "2026-11-14",
        "due_date": None,
        "line_items": [
            {"description": "Rice 5kg", "qty": 2, "rate": 450, "gst_percent": 0, "amount": 900, "confidence": 0.96}
        ],
        "subtotal": 900.0,
        "tax": 0.0,
        "discount": 0.0,
        "total": 900.0,
        "field_confidence": {"party_name": 0.95, "total": 0.97, "bill_number": 0.95},
    }
    monkeypatch.setattr(
        "app.services.bill_extractor.litellm.completion",
        lambda **_kw: SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=f"<think>checking bill</think>\n```json\n{json.dumps(fake_payload)}\n```"
                    )
                )
            ]
        ),
    )
    pages = load_document_pages(_make_bill_png())
    res = extract_bill_with_vision_llm(pages, model="fake-vision", api_key="test-key")
    assert res.extractor_used == "vision_llm"
    assert res.party_name == "Sharma Kirana Store"
    assert res.bill_number == "SK-999"
    assert res.totals_reconciled is True

    # Failure falls back cleanly to Tesseract + reduced-accuracy warning
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    def _boom(**_kw):
        raise RuntimeError("API down")
    monkeypatch.setattr("app.services.bill_extractor.litellm.completion", _boom)
    fb = extract_bill(
        _make_bill_png(),
        allow_cloud=True,
        allow_llm_in_tests=True,
        ocr_fn=lambda _b: "Sharma Kirana\nInvoice No: SK-101\nRice 2 x 100.00\nGrand Total: 200.00",
    )
    assert fb.extractor_used == "tesseract_fallback"
    assert fb.bill_number == "SK-101"
    assert any("reduced" in w.lower() for w in fb.warnings)


def test_customer_matcher_priority_gstin_phone_fuzzy_name():
    c1 = Customer(id=1, user_id=1, name="Alpha Traders", gst_number="27AABCS1429B1Z5", phone="9845011111")
    c2 = Customer(id=2, user_id=1, name="Beta Logistics", gst_number=None, phone="+91 98200-45698")
    c3 = Customer(id=3, user_id=1, name="Mehta Tech Solutions Pvt Ltd", gst_number=None, phone=None)

    m, reason, score = match_customer([c1, c2, c3], party_name="Unknown", gstin="27aabcs1429b1z5")
    assert m.id == 1 and reason == "gstin" and score == 1.0

    m, reason, _ = match_customer([c1, c2, c3], party_name="Something Else", phone="9820045698")
    assert m.id == 2 and reason == "phone"

    m, reason, score = match_customer([c1, c2, c3], party_name="Mehta Tech Solutions pyt Ltd")
    assert m.id == 3 and reason == "name" and score >= 0.72

    m, reason, _ = match_customer([c1, c2, c3], party_name="Totally Different Corp")
    assert m is None and reason == ""


def test_multipage_pdf_loading():
    pdf_bytes = _make_two_page_pdf()
    pages = load_document_pages(pdf_bytes, max_pages=5)
    assert len(pages) == 2
    assert pages[0].mode == "RGB"
    assert pages[0].size[0] > 500


def test_scan_ui_privacy_toggle_empty_state_customer_match_and_vendor_assets(monkeypatch):
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    app = create_app()

    with TestClient(app) as client:
        # Vendored offline JS assets serve cleanly with 200
        assert client.get("/static/vendor/alpine.min.js").status_code == 200
        assert client.get("/static/vendor/htmx.min.js").status_code == 200

        sp = client.get("/signup")
        client.post(
            "/signup",
            data={"csrf_token": _csrf(sp.text), "name": "P2 User", "email": "p2@example.com", "password": "password123"},
            follow_redirects=True,
        )
        # Add matching customer
        with SessionLocal() as db:
            u = db.query(User).filter_by(email="p2@example.com").first()
            c = Customer(user_id=u.id, name="Sharma Kirana & General Store", gst_number="27AABCS1429B1Z5")
            db.add(c)
            db.commit()
            cid = c.id

        # Check privacy notice on /scan when cloud enabled
        scan_pg = client.get("/scan")
        assert "Privacy notice" in scan_pg.text
        assert "/static/vendor/alpine.min.js" in scan_pg.text
        assert "unpkg.com" not in scan_pg.text
        csrf = _csrf(scan_pg.text)

        # Toggle off cloud extraction in /settings
        set_pg = client.get("/settings")
        assert 'name="allow_cloud_extraction"' in set_pg.text
        client.post(
            "/settings",
            data={
                "csrf_token": _csrf(set_pg.text),
                "name": "P2 User",
                "default_tax_rate": "18.0",
            },
            follow_redirects=True,
        )
        scan_pg2 = client.get("/scan")
        assert "Cloud extraction is turned off" in scan_pg2.text

        # Empty OCR result produces [] (NO blank line item row!)
        monkeypatch.setattr("app.routes.scan.extract_text_from_image", lambda _b: "Mystery Cafe\nUnreadable lines")
        empty_res = client.post(
            "/scan",
            data={"csrf_token": csrf},
            files={"bill_image": ("blank.png", _make_bill_png(), "image/png")},
        )
        assert empty_res.status_code == 200
        assert "No line items were extracted from this bill." in empty_res.text
        m_lines = re.search(r'<script id="scan-lines-data" type="application/json">(.*?)</script>', empty_res.text, re.S)
        assert m_lines and json.loads(m_lines.group(1)) == []

        # Matching customer auto-selected by GSTIN
        monkeypatch.setattr(
            "app.routes.scan.extract_text_from_image",
            lambda _b: "TAX INVOICE\nSharma Kirana\nGSTIN: 27AABCS1429B1Z5\nInvoice No: SK-77\nRice 2 x 100.00\nGrand Total: 200.00",
        )
        matched_res = client.post(
            "/scan",
            data={"csrf_token": csrf},
            files={"bill_image": ("ok.png", _make_bill_png("SHARMA GSTIN SK-77"), "image/png")},
        )
        assert matched_res.status_code == 200
        assert "Matched by gstin" in matched_res.text
        assert f'customerId: "{cid}"' in matched_res.text
