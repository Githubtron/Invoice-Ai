import io
import re
from PIL import Image, ImageDraw
from fastapi.testclient import TestClient

from app import create_app
from app.database import Base, engine
from app.services.ocr_service import parse_bill_text, preprocess_bill_image


def _make_bill_png() -> bytes:
    img = Image.new("RGB", (600, 400), color="white")
    draw = ImageDraw.Draw(img)
    draw.text((20, 20), "SHARMA KIRANA STORE\nInvoice No: SK-1042\nDate: 15/11/2026\nBasmati Rice 2 x 120.00\nGrand Total: Rs. 240.00", fill="black")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m
    return m.group(1)


def test_ocr_parse_three_sample_bills():
    bill_1 = """
    SHARMA KIRANA & GENERAL STORE
    Invoice No: SK-2026-88
    Date: 15/11/2026
    Basmati Rice 5kg 2 x 450.00
    Cooking Oil 1L 3 160.00 480.00
    Grand Total: Rs. 1,380.00
    """
    p1 = parse_bill_text(bill_1)
    assert "SHARMA KIRANA" in p1["vendor"]
    assert p1["invoice_number"] == "SK-2026-88"
    assert p1["issue_date"] == "2026-11-15"
    assert p1["total_paise"] == 138000
    assert len(p1["items"]) == 2

    bill_2 = """
    Mehta Tech Solutions Pvt Ltd
    Bill # MT-901
    Date: 2026-11-20
    Cloud Hosting Monthly 1500.00
    Domain Renewal 899.00
    Total Payable: INR 2399.00
    """
    p2 = parse_bill_text(bill_2)
    assert "Mehta Tech" in p2["vendor"]
    assert p2["invoice_number"] == "MT-901"
    assert p2["issue_date"] == "2026-11-20"
    assert len(p2["items"]) == 2

    bill_3 = """
    Patel Hardware & Electricals
    Invoice: PH/551
    Date: 10-11-2026
    LED Floodlight 50W 4 x 850.00
    Grand Total: ₹3,400.00
    """
    p3 = parse_bill_text(bill_3)
    assert "Patel Hardware" in p3["vendor"]
    assert p3["invoice_number"] == "PH/551"
    assert p3["issue_date"] == "2026-11-10"
    assert p3["total_paise"] == 340000
    assert len(p3["items"]) == 1


def test_pillow_preprocessing_and_bad_image_error():
    png = _make_bill_png()
    out = preprocess_bill_image(png)
    assert out.mode == "L"
    assert out.size[0] >= 1000

    try:
        preprocess_bill_image(b"not-an-image")
        assert False, "Expected ValueError on invalid image"
    except ValueError as exc:
        assert "valid PNG, JPG, or WEBP" in str(exc)


def test_scan_route_handles_missing_tesseract_and_parsed_upload(monkeypatch):
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    app = create_app()

    with TestClient(app) as client:
        sp = client.get("/signup")
        client.post(
            "/signup",
            data={"csrf_token": _csrf(sp.text), "name": "Scan User", "email": "scan@example.com", "password": "password123"},
            follow_redirects=True,
        )

        scan_page = client.get("/scan")
        csrf = _csrf(scan_page.text)

        # 1. Corrupt image shows clear error
        bad = client.post(
            "/scan",
            data={"csrf_token": csrf},
            files={"bill_image": ("bad.png", b"corrupt-bytes", "image/png")},
        )
        assert bad.status_code == 400
        assert "Could not read this file as an image" in bad.text

        # 2. Missing Tesseract binary shows clear Windows install/TESSERACT_CMD message + keeps preview
        import app.services.ocr_service as ocr_mod
        monkeypatch.setattr(ocr_mod, "_configure_tesseract", lambda: None)
        missing_tess = client.post(
            "/scan",
            data={"csrf_token": csrf},
            files={"bill_image": ("bill.png", _make_bill_png(), "image/png")},
        )
        assert missing_tess.status_code == 200
        assert "TESSERACT_CMD" in missing_tess.text
        assert "Original Bill Image" in missing_tess.text

        # 3. Successful OCR extraction pre-fills editable invoice form
        monkeypatch.setattr(
            "app.routes.scan.extract_text_from_image",
            lambda _b: "SHARMA KIRANA\nInvoice No: SK-1042\nDate: 15/11/2026\nBasmati Rice 2 x 120.00\nGrand Total: 240.00",
        )
        ok_scan = client.post(
            "/scan",
            data={"csrf_token": csrf},
            files={"bill_image": ("bill.png", _make_bill_png(), "image/png")},
        )
        assert ok_scan.status_code == 200
        assert "SK-1042" in ok_scan.text
        assert "SHARMA KIRANA" in ok_scan.text
        assert "Basmati Rice" in ok_scan.text
