"""Generate 14 additional diverse synthetic bill samples (07-20) alongside existing 01-06.

All business names, GSTINs, and phone numbers (90000xxxxx) are strictly fictional.
Run: python tests/scan_samples/generate_samples.py
"""

import json
import random
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from reportlab.lib.styles import getSampleStyleSheet

ROOT = Path(__file__).resolve().parent
SYN_DIR = ROOT / "synthetic"
GT_PATH = SYN_DIR / "ground_truth.json"


def _font(size: int, bold: bool = False):
    candidates = [
        r"C:\Windows\Fonts\arialbd.ttf" if bold else r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\calibrib.ttf" if bold else r"C:\Windows\Fonts\calibri.ttf",
        r"C:\Windows\Fonts\DejaVuSans-Bold.ttf" if bold else r"C:\Windows\Fonts\DejaVuSans.ttf",
    ]
    for path in candidates:
        if Path(path).is_file():
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def _mono_font(size: int):
    for path in (r"C:\Windows\Fonts\consola.ttf", r"C:\Windows\Fonts\cour.ttf"):
        if Path(path).is_file():
            return ImageFont.truetype(path, size)
    return _font(size)


def _draw_standard_invoice(
    *,
    party: str,
    address: str,
    phone: str,
    gstin: str,
    inv_no: str,
    inv_date: str,
    buyer: str,
    items: list[tuple[str, float, float, float]],  # (desc, qty, rate, gst%)
    tax_mode: str = "cgst_sgst",  # cgst_sgst | igst | none
    discount: float = 0.0,
    round_off: float | None = None,
    header_color: str = "#1e293b",
    title: str = "TAX INVOICE",
    width: int = 1000,
    height: int = 1280,
) -> tuple[Image.Image, dict]:
    img = Image.new("RGB", (width, height), "#ffffff")
    d = ImageDraw.Draw(img)
    f_title = _font(36, bold=True)
    f_h = _font(24, bold=True)
    f_b = _font(21)
    f_sm = _font(19)

    d.rectangle([0, 0, width, 150], fill=header_color)
    d.text((48, 30), party, fill="#ffffff", font=f_title)
    d.text((48, 82), f"{address}  |  Ph: {phone}", fill="#e2e8f0", font=f_sm)
    if gstin:
        d.text((48, 112), f"GSTIN: {gstin}", fill="#cbd5e1", font=f_sm)

    d.text((48, 180), title, fill="#0f172a", font=f_h)
    d.text((48, 222), f"Invoice No: {inv_no}", fill="#0f172a", font=f_b)
    d.text((620, 222), f"Date: {inv_date}", fill="#0f172a", font=f_b)
    d.text((48, 258), f"Bill To: {buyer}", fill="#334155", font=f_b)

    y = 320
    d.rectangle([48, y, width - 48, y + 48], fill="#0f172a")
    cols = [60, 115, 500, 585, 700, 790]
    headers = ["Sr", "Description", "Qty", "Rate", "GST%", "Amount"]
    for cx, htxt in zip(cols, headers):
        d.text((cx, y + 12), htxt, fill="#ffffff", font=f_sm)
    y += 48

    subtotal = 0.0
    total_tax = 0.0
    gt_items = []
    for idx, (desc, qty, rate, gst_pct) in enumerate(items, start=1):
        taxable = round(qty * rate, 2)
        tax_amt = round(taxable * gst_pct / 100.0, 2)
        subtotal += taxable
        total_tax += tax_amt
        d.rectangle([48, y, width - 48, y + 58], fill="#f8fafc" if idx % 2 == 0 else "#ffffff", outline="#cbd5e1")
        d.text((cols[0], y + 17), str(idx), fill="#0f172a", font=f_b)
        d.text((cols[1], y + 17), desc, fill="#0f172a", font=f_b)
        d.text((cols[2], y + 17), f"{qty:g}", fill="#0f172a", font=f_b)
        d.text((cols[3], y + 17), f"{rate:.2f}", fill="#0f172a", font=f_b)
        d.text((cols[4], y + 17), f"{gst_pct:g}%", fill="#0f172a", font=f_b)
        d.text((cols[5], y + 17), f"{taxable:.2f}", fill="#0f172a", font=f_b)
        gt_items.append({"description": desc, "qty": qty, "rate": rate, "tax_rate": gst_pct, "amount": taxable})
        y += 58

    y += 38
    rx = 560
    vx = 805
    d.text((rx, y), "Subtotal", fill="#334155", font=f_b)
    d.text((vx, y), f"Rs. {subtotal:.2f}", fill="#0f172a", font=f_b)
    y += 40

    if tax_mode == "cgst_sgst" and total_tax > 0:
        half = round(total_tax / 2.0, 2)
        d.text((rx, y), "CGST", fill="#334155", font=f_b)
        d.text((vx, y), f"Rs. {half:.2f}", fill="#0f172a", font=f_b)
        y += 36
        d.text((rx, y), "SGST", fill="#334155", font=f_b)
        d.text((vx, y), f"Rs. {total_tax - half:.2f}", fill="#0f172a", font=f_b)
        y += 40
    elif tax_mode == "igst" and total_tax > 0:
        d.text((rx, y), "IGST", fill="#334155", font=f_b)
        d.text((vx, y), f"Rs. {total_tax:.2f}", fill="#0f172a", font=f_b)
        y += 40

    if discount > 0:
        d.text((rx, y), "Discount", fill="#334155", font=f_b)
        d.text((vx, y), f"-Rs. {discount:.2f}", fill="#0f172a", font=f_b)
        y += 40

    ro_val = round_off if round_off is not None else 0.0
    if round_off is not None:
        sign = "+" if round_off > 0 else ""
        d.text((rx, y), "Round-off", fill="#334155", font=f_b)
        d.text((vx, y), f"{sign}{round_off:.2f}", fill="#0f172a", font=f_b)
        y += 40

    grand = round(subtotal + total_tax - discount + ro_val, 2)
    d.rectangle([rx - 16, y - 6, width - 48, y + 54], fill="#e2e8f0", outline="#0f172a", width=2)
    d.text((rx, y + 10), "GRAND TOTAL", fill="#0f172a", font=f_h)
    d.text((vx - 15, y + 10), f"Rs. {grand:.2f}", fill="#0f172a", font=f_h)

    d.text((48, height - 100), "Thank you for your business!", fill="#475569", font=f_b)

    gt = {
        "party_name": party,
        "gstin": gstin,
        "invoice_number": inv_no,
        "issue_date": inv_date,
        "items": gt_items,
        "subtotal": round(subtotal, 2),
        "tax": round(total_tax, 2),
        "discount": round(discount, 2),
        "total": grand,
    }
    if round_off is not None:
        gt["round_off"] = round_off
    return img, gt


def _apply_perspective_and_shadow(img: Image.Image) -> Image.Image:
    arr = np.array(img)
    h, w = arr.shape[:2]
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    dst = np.float32([[w * 0.05, h * 0.04], [w * 0.96, h * 0.01], [w * 0.93, h * 0.97], [w * 0.02, h * 0.95]])
    mat = cv2.getPerspectiveTransform(src, dst)
    warped = cv2.warpPerspective(arr, mat, (w, h), borderValue=(195, 186, 172))
    # Subtle warm diagonal lighting gradient
    yy, xx = np.mgrid[0:h, 0:w]
    grad = 0.84 + 0.16 * (1.0 - (xx / w * 0.6 + yy / h * 0.4))
    lit = np.clip(warped.astype(np.float32) * grad[..., None], 0, 255).astype(np.uint8)
    return Image.fromarray(lit)


def _apply_shadow_noise(img: Image.Image) -> Image.Image:
    arr = np.array(img).astype(np.float32)
    h, w = arr.shape[:2]
    yy, xx = np.mgrid[0:h, 0:w]
    shadow = 0.72 + 0.28 * np.clip(np.sin(xx / w * 2.4) * 0.5 + 0.65, 0.0, 1.0)
    rng = np.random.default_rng(42)
    noise = rng.normal(0, 6.0, size=arr.shape)
    out = np.clip(arr * shadow[..., None] + noise, 0, 255).astype(np.uint8)
    return Image.fromarray(out)


def _make_thermal_receipt() -> tuple[Image.Image, dict]:
    w, h = 540, 860
    img = Image.new("RGB", (w, h), "#faf9f5")
    d = ImageDraw.Draw(img)
    f_h = _mono_font(24)
    f_b = _mono_font(19)
    lines = [
        "     FRESH MART GROCERY",
        "   22 Anna Nagar, Chennai",
        "     Ph: 9000011223",
        "  GSTIN: 33AABCF1234K1Z2",
        "------------------------------",
        "Bill No: FM-2026-219",
        "Date: 2026-12-03",
        "------------------------------",
        "Item          Qty  Rate    Amt",
        "------------------------------",
        "Whole Wheat 5  1  280.00 280.00",
        "Fresh Milk 1L  2   60.00 120.00",
        "Brown Sugar    1   95.20  95.20",
        "------------------------------",
        "Subtotal                 495.20",
        "GST                        0.00",
        "Round-off                 -0.20",
        "------------------------------",
        "GRAND TOTAL              495.00",
        "------------------------------",
        "      THANK YOU VISIT AGAIN",
    ]
    y = 32
    for idx, ln in enumerate(lines):
        d.text((28, y), ln, fill="#1f2937", font=f_h if idx == 0 else f_b)
        y += 37
    gt = {
        "party_name": "Fresh Mart Grocery",
        "gstin": "33AABCF1234K1Z2",
        "invoice_number": "FM-2026-219",
        "issue_date": "2026-12-03",
        "items": [
            {"description": "Whole Wheat 5", "qty": 1, "rate": 280.0, "tax_rate": 0.0, "amount": 280.0},
            {"description": "Fresh Milk 1L", "qty": 2, "rate": 60.0, "tax_rate": 0.0, "amount": 120.0},
            {"description": "Brown Sugar", "qty": 1, "rate": 95.2, "tax_rate": 0.0, "amount": 95.2},
        ],
        "subtotal": 495.2,
        "tax": 0.0,
        "round_off": -0.2,
        "total": 495.0,
    }
    return img, gt


def _make_multislab_roundoff() -> tuple[Image.Image, dict]:
    img = Image.new("RGB", (1020, 1340), "#ffffff")
    d = ImageDraw.Draw(img)
    f_title = _font(36, bold=True)
    f_h = _font(24, bold=True)
    f_b = _font(21)
    f_sm = _font(19)

    d.text((48, 36), "KAVERI STATIONERY & SUPPLIES", fill="#0f172a", font=f_title)
    d.text((48, 86), "14 Sayyaji Rao Rd, Mysuru, KA - 570001 | Ph: 9000055511", fill="#475569", font=f_sm)
    d.text((48, 114), "GSTIN: 29AABCK5678L1Z4", fill="#475569", font=f_sm)
    d.line([(48, 154), (972, 154)], fill="#0f172a", width=2)

    d.text((48, 174), "Invoice No: KSS/2026/308", fill="#0f172a", font=f_b)
    d.text((620, 174), "Date: 2026-12-20", fill="#0f172a", font=f_b)
    d.text((48, 210), "Bill To: Demo Office Hub", fill="#334155", font=f_b)

    y = 270
    d.rectangle([48, y, 972, y + 48], fill="#0f172a")
    for cx, ht in [(64, "Description"), (450, "Qty"), (540, "Rate"), (670, "GST"), (785, "Taxable")]:
        d.text((cx, y + 12), ht, fill="#ffffff", font=f_sm)
    y += 48

    rows = [
        ("A4 Notebook", 2, 55.0, 12.0, 110.0),
        ("Ball Pen (Blue)", 3, 10.0, 12.0, 30.0),
        ("USB Cable", 1, 180.0, 18.0, 180.0),
        ("Tea Pack 250 g", 1, 145.0, 5.0, 145.0),
    ]
    for idx, (desc, qty, rate, gst_pct, taxable) in enumerate(rows):
        d.rectangle([48, y, 972, y + 54], fill="#f8fafc" if idx % 2 else "#ffffff", outline="#cbd5e1")
        d.text((64, y + 15), desc, fill="#0f172a", font=f_b)
        d.text((450, y + 15), f"{qty}", fill="#0f172a", font=f_b)
        d.text((540, y + 15), f"{rate:.2f}", fill="#0f172a", font=f_b)
        d.text((670, y + 15), f"{gst_pct:g}%", fill="#0f172a", font=f_b)
        d.text((785, y + 15), f"{taxable:.2f}", fill="#0f172a", font=f_b)
        y += 54

    y += 30
    totals = [
        ("Subtotal", "Rs. 465.00"),
        ("CGST @ 2.5% on 145.00", "Rs. 3.62"),
        ("SGST @ 2.5% on 145.00", "Rs. 3.62"),
        ("CGST @ 6% on 140.00", "Rs. 8.40"),
        ("SGST @ 6% on 140.00", "Rs. 8.40"),
        ("CGST @ 9% on 180.00", "Rs. 16.20"),
        ("SGST @ 9% on 180.00", "Rs. 16.20"),
        ("Total GST", "Rs. 56.44"),
        ("Discount", "-Rs. 20.00"),
        ("Round-off", "-0.44"),
    ]
    for lbl, val in totals:
        d.text((470, y), lbl, fill="#334155", font=f_b)
        d.text((800, y), val, fill="#0f172a", font=f_b)
        y += 38

    y += 14
    d.rectangle([450, y - 6, 972, y + 54], fill="#e2e8f0", outline="#0f172a", width=2)
    d.text((470, y + 10), "GRAND TOTAL", fill="#0f172a", font=f_h)
    d.text((795, y + 10), "Rs. 501.00", fill="#0f172a", font=f_h)

    gt = {
        "party_name": "Kaveri Stationery & Supplies",
        "gstin": "29AABCK5678L1Z4",
        "invoice_number": "KSS/2026/308",
        "issue_date": "2026-12-20",
        "items": [
            {"description": "A4 Notebook", "qty": 2, "rate": 55.0, "tax_rate": 12.0, "amount": 110.0},
            {"description": "Ball Pen (Blue)", "qty": 3, "rate": 10.0, "tax_rate": 12.0, "amount": 30.0},
            {"description": "USB Cable", "qty": 1, "rate": 180.0, "tax_rate": 18.0, "amount": 180.0},
            {"description": "Tea Pack 250 g", "qty": 1, "rate": 145.0, "tax_rate": 5.0, "amount": 145.0},
        ],
        "subtotal": 465.0,
        "tax": 56.44,
        "discount": 20.0,
        "round_off": -0.44,
        "total": 501.0,
    }
    return img, gt


def _make_handwritten_memo() -> tuple[Image.Image, dict]:
    w, h = 900, 980
    img = Image.new("RGB", (w, h), "#fefdf5")
    d = ImageDraw.Draw(img)
    for y in range(110, h - 40, 56):
        d.line([(36, y), (w - 36, y)], fill="#cfe2f3", width=2)
    f_h = _font(32, bold=True)
    f_b = _font(26)
    ink = "#1e3a8a"
    d.text((64, 52), "Rao Hardware Cash Memo", fill=ink, font=f_h)
    d.text((64, 118), "Bill No: RH-518     Date: 2026-12-09", fill=ink, font=f_b)
    d.text((64, 174), "To: Kiran Builders", fill=ink, font=f_b)
    d.text((64, 286), "1. Cement Bag 50kg   4 x 380 = 1520.00", fill=ink, font=f_b)
    d.text((64, 342), "2. Steel Nails 1kg   3 x 120 =  360.00", fill=ink, font=f_b)
    d.text((64, 454), "Subtotal: Rs. 1880.00", fill=ink, font=f_b)
    d.text((64, 510), "Tax: Rs. 0.00", fill=ink, font=f_b)
    d.text((64, 566), "Grand Total: Rs. 1880.00", fill=ink, font=f_h)
    arr = np.array(img)
    rng = np.random.default_rng(7)
    arr = np.clip(arr.astype(np.int16) + rng.integers(-6, 7, size=arr.shape), 0, 255).astype(np.uint8)
    gt = {
        "party_name": "Rao Hardware",
        "gstin": "",
        "invoice_number": "RH-518",
        "issue_date": "2026-12-09",
        "items": [
            {"description": "Cement Bag 50kg", "qty": 4, "rate": 380.0, "tax_rate": 0.0, "amount": 1520.0},
            {"description": "Steel Nails 1kg", "qty": 3, "rate": 120.0, "tax_rate": 0.0, "amount": 360.0},
        ],
        "subtotal": 1880.0,
        "tax": 0.0,
        "total": 1880.0,
    }
    return Image.fromarray(arr), gt


def _make_digital_recharge() -> tuple[Image.Image, dict]:
    w, h = 720, 960
    img = Image.new("RGB", (w, h), "#f8fafc")
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, w, 128], fill="#5b21b6")
    d.text((36, 28), "Recharge successful", fill="#ffffff", font=_font(32, bold=True))
    d.text((36, 74), "06:15 pm on 14 Dec 2026", fill="#e9d5ff", font=_font(21))

    d.rounded_rectangle([28, 160, w - 28, 880], radius=16, fill="#ffffff", outline="#e2e8f0", width=2)
    d.text((56, 192), "Mobile recharged", fill="#0f172a", font=_font(24, bold=True))
    d.text((56, 240), "DemoTel Prepaid", fill="#0f172a", font=_font(28, bold=True))
    d.text((56, 282), "9000012345", fill="#64748b", font=_font(22))
    d.text((555, 246), "Rs. 458", fill="#0f172a", font=_font(28, bold=True))

    d.line([(56, 336), (w - 56, 336)], fill="#e2e8f0", width=2)
    d.text((56, 366), "Payment details", fill="#0f172a", font=_font(22, bold=True))
    d.text((56, 422), "Recharge Amount", fill="#475569", font=_font(22))
    d.text((555, 422), "Rs. 455", fill="#0f172a", font=_font(22))
    d.text((56, 470), "Platform fee (inclusive of GST)", fill="#475569", font=_font(22))
    d.text((555, 470), "+ Rs. 3", fill="#0f172a", font=_font(22))
    d.line([(56, 522), (w - 56, 522)], fill="#cbd5e1", width=2)
    d.text((56, 548), "Total Amount", fill="#0f172a", font=_font(25, bold=True))
    d.text((555, 548), "Rs. 458", fill="#0f172a", font=_font(25, bold=True))

    d.text((56, 640), "Transaction ID", fill="#64748b", font=_font(19))
    d.text((56, 672), "TXN261214181500999888", fill="#0f172a", font=_font(23, bold=True))
    d.text((56, 740), "Debited from", fill="#64748b", font=_font(19))
    d.text((56, 774), "UPI XXXX1234", fill="#0f172a", font=_font(22))

    gt = {
        "party_name": "DemoTel Prepaid",
        "gstin": "",
        "invoice_number": "TXN261214181500999888",
        "issue_date": "2026-12-14",
        "items": [
            {"description": "Recharge Amount", "qty": 1, "rate": 455.0, "tax_rate": 0.0, "amount": 455.0},
            {"description": "Platform fee (inclusive of GST)", "qty": 1, "rate": 3.0, "tax_rate": 0.0, "amount": 3.0},
        ],
        "subtotal": 458.0,
        "tax": 0.0,
        "total": 458.0,
    }
    return img, gt


def _make_pdf_single(path: Path) -> dict:
    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=18 * mm)
    elems = [
        Paragraph("<b>APEX CLOUD SYSTEMS PVT LTD</b>", styles["Title"]),
        Paragraph("45 Indiranagar, Bengaluru, KA - 560038 | Phone: 9000044332 | GSTIN: 29AAECA9988D1Z1", styles["Normal"]),
        Spacer(1, 10),
        Paragraph("<b>TAX INVOICE</b> | Invoice No: ACS/2026/091 | Date: 2026-12-11 | Bill To: BrightRetail Co", styles["Normal"]),
        Spacer(1, 12),
    ]
    tbl = Table(
        [
            ["Sr", "Description", "Qty", "Rate (Rs.)", "GST%", "Taxable (Rs.)"],
            ["1", "Cloud Hosting (Monthly)", "1", "8000.00", "18%", "8000.00"],
            ["2", "Daily Backup Add-on", "2", "1000.00", "18%", "2000.00"],
        ],
        colWidths=[12 * mm, 76 * mm, 16 * mm, 26 * mm, 18 * mm, 28 * mm],
    )
    tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e293b")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                ("ALIGN", (2, 0), (-1, -1), "RIGHT"),
            ]
        )
    )
    elems.append(tbl)
    elems.append(Spacer(1, 14))
    t2 = Table(
        [
            ["Subtotal", "Rs. 10000.00"],
            ["CGST (9%)", "Rs. 900.00"],
            ["SGST (9%)", "Rs. 900.00"],
            ["Total GST", "Rs. 1800.00"],
            ["GRAND TOTAL", "Rs. 11800.00"],
        ],
        colWidths=[50 * mm, 40 * mm],
        hAlign="RIGHT",
    )
    t2.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.grey), ("ALIGN", (1, 0), (1, -1), "RIGHT"), ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold")]))
    elems.append(t2)
    doc.build(elems)
    return {
        "party_name": "Apex Cloud Systems Pvt Ltd",
        "gstin": "29AAECA9988D1Z1",
        "invoice_number": "ACS/2026/091",
        "issue_date": "2026-12-11",
        "items": [
            {"description": "Cloud Hosting (Monthly)", "qty": 1, "rate": 8000.0, "tax_rate": 18.0, "amount": 8000.0},
            {"description": "Daily Backup Add-on", "qty": 2, "rate": 1000.0, "tax_rate": 18.0, "amount": 2000.0},
        ],
        "subtotal": 10000.0,
        "tax": 1800.0,
        "total": 11800.0,
    }


def _make_pdf_multipage(path: Path) -> dict:
    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=18 * mm)
    elems = [
        Paragraph("<b>METRO OFFICE INTERIORS</b>", styles["Title"]),
        Paragraph("88 Jubilee Hills, Hyderabad, TS - 500033 | Phone: 9000077665 | GSTIN: 36AABCM4422R1Z6", styles["Normal"]),
        Spacer(1, 10),
        Paragraph("<b>TAX INVOICE (Page 1 of 2)</b> | Invoice No: MOI-2026-602 | Date: 2026-12-15 | Bill To: Horizon Tech", styles["Normal"]),
        Spacer(1, 12),
    ]
    tbl1 = Table(
        [
            ["Sr", "Description", "Qty", "Rate (Rs.)", "GST%", "Taxable (Rs.)"],
            ["1", "Ergonomic Mesh Chair", "2", "6500.00", "18%", "13000.00"],
            ["2", "Standing Desk Frame", "1", "12000.00", "18%", "12000.00"],
        ],
        colWidths=[12 * mm, 76 * mm, 16 * mm, 26 * mm, 18 * mm, 28 * mm],
    )
    tbl1.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f172a")), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("GRID", (0, 0), (-1, -1), 0.5, colors.grey), ("ALIGN", (2, 0), (-1, -1), "RIGHT")]))
    elems.append(tbl1)
    elems.append(PageBreak())
    elems.append(Paragraph("<b>METRO OFFICE INTERIORS — Continued (Page 2 of 2)</b> | Invoice No: MOI-2026-602", styles["Heading3"]))
    elems.append(Spacer(1, 10))
    tbl2 = Table(
        [
            ["Sr", "Description", "Qty", "Rate (Rs.)", "GST%", "Taxable (Rs.)"],
            ["3", "Monitor Arm Dual", "2", "2500.00", "18%", "5000.00"],
        ],
        colWidths=[12 * mm, 76 * mm, 16 * mm, 26 * mm, 18 * mm, 28 * mm],
    )
    tbl2.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f172a")), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("GRID", (0, 0), (-1, -1), 0.5, colors.grey), ("ALIGN", (2, 0), (-1, -1), "RIGHT")]))
    elems.append(tbl2)
    elems.append(Spacer(1, 16))
    t_tot = Table(
        [
            ["Subtotal", "Rs. 30000.00"],
            ["CGST (9%)", "Rs. 2700.00"],
            ["SGST (9%)", "Rs. 2700.00"],
            ["Total GST", "Rs. 5400.00"],
            ["GRAND TOTAL", "Rs. 35400.00"],
        ],
        colWidths=[50 * mm, 40 * mm],
        hAlign="RIGHT",
    )
    t_tot.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.grey), ("ALIGN", (1, 0), (1, -1), "RIGHT"), ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold")]))
    elems.append(t_tot)
    doc.build(elems)
    return {
        "party_name": "Metro Office Interiors",
        "gstin": "36AABCM4422R1Z6",
        "invoice_number": "MOI-2026-602",
        "issue_date": "2026-12-15",
        "items": [
            {"description": "Ergonomic Mesh Chair", "qty": 2, "rate": 6500.0, "tax_rate": 18.0, "amount": 13000.0},
            {"description": "Standing Desk Frame", "qty": 1, "rate": 12000.0, "tax_rate": 18.0, "amount": 12000.0},
            {"description": "Monitor Arm Dual", "qty": 2, "rate": 2500.0, "tax_rate": 18.0, "amount": 5000.0},
        ],
        "subtotal": 30000.0,
        "tax": 5400.0,
        "total": 35400.0,
    }


def main():
    existing_gt = json.loads(GT_PATH.read_text(encoding="utf-8"))
    base_gt = [g for g in existing_gt if g["file"].startswith(("01_", "02_", "03_", "04_", "05_", "06_"))]
    new_gt: list[dict] = []

    # 07: Clean printed pharmacy GST invoice (12% + discount)
    img07, gt07 = _draw_standard_invoice(
        party="CityCare Pharmacy",
        address="19 Brigade Road, Bengaluru",
        phone="9000022110",
        gstin="29AABCC1122G1Z3",
        inv_no="CCP-2026-712",
        inv_date="2026-12-01",
        buyer="Arjun Rao",
        items=[
            ("Vitamin D3 Pack", 2, 250.0, 12.0),
            ("Digital Thermometer", 1, 400.0, 12.0),
            ("Hand Sanitizer 500ml", 2, 150.0, 12.0),
        ],
        discount=50.0,
        header_color="#0f766e",
    )
    img07.save(SYN_DIR / "07_printed_medical_gst.png")
    new_gt.append({"file": "07_printed_medical_gst.png", "type": "Printed pharmacy GST bill (12% + discount)", **gt07})

    # 08: Phone photo perspective tilt + warm lighting
    img08, gt08 = _draw_standard_invoice(
        party="Highway Auto Workshop",
        address="72 NH-48, Pune, MH",
        phone="9000033445",
        gstin="27AABCH3344P1Z9",
        inv_no="HAW-2026-089",
        inv_date="2026-12-02",
        buyer="Vikram Joshi",
        items=[
            ("Engine Oil Change 4L", 1, 2400.0, 18.0),
            ("Air Filter Replacement", 1, 600.0, 18.0),
        ],
        header_color="#334155",
    )
    _apply_perspective_and_shadow(img08).save(SYN_DIR / "08_phone_tilted_perspective.jpg", quality=88)
    new_gt.append({"file": "08_phone_tilted_perspective.jpg", "type": "Phone photo (perspective tilt + shadow)", **gt08})

    # 09: Narrow thermal grocery receipt with printed round-off
    img09, gt09 = _make_thermal_receipt()
    img09.save(SYN_DIR / "09_thermal_grocery_narrow.png")
    new_gt.append({"file": "09_thermal_grocery_narrow.png", "type": "Thermal grocery receipt (round-off -0.20)", **gt09})

    # 10: Inter-state GST invoice (IGST 18%)
    img10, gt10 = _draw_standard_invoice(
        party="Deccan Industrial Tools",
        address="9 Peenya Industrial Area, Bengaluru",
        phone="9000044556",
        gstin="29AABCD7788M1Z1",
        inv_no="DIT/26-27/104",
        inv_date="2026-12-04",
        buyer="Apex Manufacturing (MH)",
        items=[
            ("Cordless Drill Kit", 1, 4500.0, 18.0),
            ("Torque Wrench Set", 2, 1250.0, 18.0),
        ],
        tax_mode="igst",
        header_color="#1d4ed8",
    )
    img10.save(SYN_DIR / "10_gst_igst_interstate.png")
    new_gt.append({"file": "10_gst_igst_interstate.png", "type": "Inter-state GST invoice (IGST 18%)", **gt10})

    # 11: Multi-slab CGST+SGST invoice with discount and Round-off -0.44
    img11, gt11 = _make_multislab_roundoff()
    img11.save(SYN_DIR / "11_gst_multislab_roundoff.png")
    new_gt.append({"file": "11_gst_multislab_roundoff.png", "type": "Multi-slab GST (5/12/18% + discount + round-off)", **gt11})

    # 12: Handwritten hardware memo
    img12, gt12 = _make_handwritten_memo()
    img12.save(SYN_DIR / "12_handwritten_hardware.jpg", quality=88)
    new_gt.append({"file": "12_handwritten_hardware.jpg", "type": "Handwritten cash memo (lined pad)", **gt12})

    # 13: Upside-down (180° rotated) printed bill
    img13, gt13 = _draw_standard_invoice(
        party="Sunrise Book House",
        address="11 College Street, Kolkata",
        phone="9000066778",
        gstin="",
        inv_no="SBH-302",
        inv_date="2026-12-05",
        buyer="Neha Sen",
        items=[
            ("Python Handbook", 2, 650.0, 0.0),
            ("Data Structures Guide", 1, 800.0, 0.0),
        ],
        tax_mode="none",
        header_color="#7c2d12",
    )
    img13.rotate(180, expand=True).save(SYN_DIR / "13_rotated_180_clean.jpg", quality=88)
    new_gt.append({"file": "13_rotated_180_clean.jpg", "type": "Rotated 180 deg (no EXIF)", **gt13})

    # 14: 270° rotated (90° CCW) courier invoice
    img14, gt14 = _draw_standard_invoice(
        party="SwiftLine Couriers",
        address="5 FC Road, Pune",
        phone="9000088990",
        gstin="27AABCS8899N1Z0",
        inv_no="SLC-2026-445",
        inv_date="2026-12-06",
        buyer="Riya Traders",
        items=[
            ("Overnight Parcel BLR-DEL", 3, 400.0, 18.0),
            ("Insurance Cover", 1, 300.0, 18.0),
        ],
        header_color="#0369a1",
    )
    img14.rotate(90, expand=True).save(SYN_DIR / "14_rotated_270_courier.jpg", quality=88)
    new_gt.append({"file": "14_rotated_270_courier.jpg", "type": "Rotated 90 deg CCW (no EXIF)", **gt14})

    # 15: Blurry, dim cafe bill
    img15, gt15 = _draw_standard_invoice(
        party="Banyan Tree Cafe",
        address="41 Koramangala, Bengaluru",
        phone="9000010101",
        gstin="",
        inv_no="BTC-118",
        inv_date="2026-12-07",
        buyer="Walk-in Customer",
        items=[
            ("Cappuccino", 2, 180.0, 5.0),
            ("Veg Sandwich", 2, 220.0, 5.0),
        ],
        header_color="#44403c",
    )
    dim15 = Image.eval(img15.filter(ImageFilter.GaussianBlur(radius=1.8)), lambda px: int(px * 0.78))
    dim15.save(SYN_DIR / "15_blurry_lowlight_cafe.jpg", quality=75)
    new_gt.append({"file": "15_blurry_lowlight_cafe.jpg", "type": "Blurry low-light cafe bill (5% GST)", **gt15})

    # 16: Digital UPI recharge receipt (inclusive GST, dummy subscriber mobile)
    img16, gt16 = _make_digital_recharge()
    img16.save(SYN_DIR / "16_digital_upi_recharge.png")
    new_gt.append({"file": "16_digital_upi_recharge.png", "type": "Digital prepaid recharge receipt (inclusive GST)", **gt16})

    # 17: Single-page PDF GST invoice
    gt17 = _make_pdf_single(SYN_DIR / "17_pdf_single_page_gst.pdf")
    new_gt.append({"file": "17_pdf_single_page_gst.pdf", "type": "Single-page PDF GST invoice", **gt17})

    # 18: 2-page PDF invoice
    gt18 = _make_pdf_multipage(SYN_DIR / "18_pdf_multipage_invoice.pdf")
    new_gt.append({"file": "18_pdf_multipage_invoice.pdf", "type": "Multi-page (2-page) PDF GST invoice", **gt18})

    # 19: Shadowed noisy phone photo
    img19, gt19 = _draw_standard_invoice(
        party="GreenLeaf Organics",
        address="33 Jayanagar, Bengaluru",
        phone="9000090909",
        gstin="29AABCG9090F1Z5",
        inv_no="GLO-2026-512",
        inv_date="2026-12-16",
        buyer="Suresh Nair",
        items=[
            ("Organic Honey 500g", 2, 350.0, 5.0),
            ("Cold Pressed Coconut Oil", 1, 500.0, 5.0),
        ],
        header_color="#166534",
    )
    _apply_shadow_noise(img19).save(SYN_DIR / "19_phone_crumpled_shadow.jpg", quality=82)
    new_gt.append({"file": "19_phone_crumpled_shadow.jpg", "type": "Low-contrast shadowed/noisy phone photo", **gt19})

    # 20: WEBP consulting invoice
    img20, gt20 = _draw_standard_invoice(
        party="PixelCraft Design Studio",
        address="27 HSR Layout, Bengaluru",
        phone="9000020202",
        gstin="29AABCP2020K1Z7",
        inv_no="PCS/2026/019",
        inv_date="2026-12-18",
        buyer="Nova Foods Pvt Ltd",
        items=[
            ("Brand Identity Package", 1, 20000.0, 18.0),
            ("Landing Page Design", 1, 10000.0, 18.0),
        ],
        header_color="#4338ca",
    )
    img20.save(SYN_DIR / "20_webp_service_invoice.webp", format="WEBP", quality=90)
    new_gt.append({"file": "20_webp_service_invoice.webp", "type": "WEBP format consulting GST invoice", **gt20})

    full_gt = base_gt + new_gt
    GT_PATH.write_text(json.dumps(full_gt, indent=2), encoding="utf-8")
    print(f"Generated 14 new samples; total ground-truth entries: {len(full_gt)}")


if __name__ == "__main__":
    main()
