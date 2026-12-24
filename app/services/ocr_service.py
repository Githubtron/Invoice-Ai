"""Bill OCR preprocessing (Pillow), Tesseract extraction, and regex bill parser."""

import os
import re
import shutil
from datetime import date, datetime
from io import BytesIO

import pytesseract
from dotenv import load_dotenv
from PIL import Image, ImageEnhance, ImageOps, UnidentifiedImageError

from app.config import settings
from app.services.invoice_service import parse_rupees_to_paise


def _configure_tesseract() -> str | None:
    """Locate tesseract binary: TESSERACT_CMD -> default Windows install paths -> PATH."""
    if "PYTEST_CURRENT_TEST" not in os.environ:
        load_dotenv(override=True)
    env_cmd = os.getenv("TESSERACT_CMD", settings.tesseract_cmd).strip()
    local_app_data = os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe")
    candidates = [
        env_cmd,
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        local_app_data,
        shutil.which("tesseract") or "",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            pytesseract.pytesseract.tesseract_cmd = path
            return path
    return None


def preprocess_bill_image(image_bytes: bytes) -> Image.Image:
    """Open, auto-orient, upscale if small, convert to grayscale, and boost contrast."""
    try:
        img = Image.open(BytesIO(image_bytes))
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError("Could not read this file as an image. Please upload a valid PNG, JPG, or WEBP photo.") from exc

    img = ImageOps.exif_transpose(img)
    gray = img.convert("L")
    w, h = gray.size
    if w < 1000:
        scale = max(2, int(1200 / max(1, w)))
        gray = gray.resize((w * scale, h * scale), Image.Resampling.LANCZOS)

    gray = ImageOps.autocontrast(gray)
    gray = ImageEnhance.Contrast(gray).enhance(1.5)
    return gray


def extract_text_from_image(image_bytes: bytes) -> str:
    """Run Pillow preprocessing and Tesseract OCR. Raises RuntimeError if Tesseract is missing."""
    processed = preprocess_bill_image(image_bytes)
    tesseract_path = _configure_tesseract()
    if not tesseract_path:
        raise RuntimeError(
            "Tesseract OCR is not installed or not found. "
            "Install Tesseract on Windows and set TESSERACT_CMD in your .env file "
            "(e.g., C:\\Program Files\\Tesseract-OCR\\tesseract.exe)."
        )
    try:
        return pytesseract.image_to_string(processed)
    except pytesseract.TesseractNotFoundError as exc:
        raise RuntimeError(
            "Tesseract executable could not be started. Check TESSERACT_CMD in your .env file."
        ) from exc


def _parse_bill_date(text: str) -> str:
    patterns = [
        r"\b(\d{4}-\d{2}-\d{2})\b",
        r"\b(\d{2}[/-]\d{2}[/-]\d{4})\b",
        r"\b(\d{2}[/-]\d{2}[/-]\d{2})\b",
        r"\b(\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4})\b",
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            raw = m.group(1)
            for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y", "%d %b %Y", "%d %B %Y"):
                try:
                    return datetime.strptime(raw, fmt).date().isoformat()
                except ValueError:
                    continue
    return date.today().isoformat()


def parse_bill_text(text: str, default_tax_rate: float = 18.0) -> dict:
    """Extract vendor, invoice number, date, line items, and total from raw OCR text."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

    # Vendor: first meaningful non-header text line
    vendor = ""
    skip_words = ("tax invoice", "invoice", "bill of supply", "cash memo", "receipt", "gstin")
    for ln in lines[:6]:
        low = ln.lower()
        if any(low == w or low.startswith(w + ":") for w in skip_words):
            continue
        if len(ln) >= 3 and re.search(r"[A-Za-z]", ln):
            vendor = re.sub(r"[^A-Za-z0-9 &.,'-]", "", ln).strip()
            break

    # Invoice number
    inv_num = ""
    inv_match = re.search(
        r"(?:inv(?:oice)?\s*(?:no\.?|#|number)?|bill\s*(?:no\.?|#))\s*[:\-]?\s*([A-Z0-9\-/]{3,24})",
        text,
        re.IGNORECASE,
    )
    if inv_match:
        inv_num = inv_match.group(1).strip()

    # Date
    issue_date = _parse_bill_date(text)

    # Grand total heuristic
    total_paise = 0
    total_match = re.search(
        r"(?:grand\s*total|net\s*amount|total\s*payable|total)\s*[:\-]?\s*(?:rs\.?|inr|₹)?\s*([\d,]+\.\d{1,2}|\d[\d,]*)",
        text,
        re.IGNORECASE,
    )
    if total_match:
        total_paise = parse_rupees_to_paise(total_match.group(1))

    # Line items heuristic: look for lines like "<description> <qty> x <rate>" or "<description> <qty> <rate> <amount>"
    parsed_items: list[dict] = []
    ignore_line = re.compile(r"\b(subtotal|sub\s*total|cgst|sgst|igst|gst|tax|discount|grand\s*total|total|balance|round\s*off)\b", re.I)

    for ln in lines:
        if ignore_line.search(ln):
            continue
        # Pattern 1: "Item Name   2   500.00   1000.00" or "Item Name   2 x 500.00"
        m1 = re.match(
            r"^([A-Za-z][A-Za-z0-9 &/(),.\-]{2,60}?)\s+(\d+(?:\.\d+)?)\s*[xX*]?\s*(?:rs\.?|₹)?\s*([\d,]+(?:\.\d{1,2})?)(?:\s+(?:rs\.?|₹)?\s*([\d,]+(?:\.\d{1,2})?))?$",
            ln,
        )
        if m1:
            desc = m1.group(1).strip()
            qty = float(m1.group(2))
            rate_paise = parse_rupees_to_paise(m1.group(3))
            if rate_paise > 0 and qty <= 10000:
                parsed_items.append(
                    {
                        "description": desc,
                        "quantity": qty,
                        "unit_price": f"{rate_paise / 100:.2f}",
                        "tax_rate": default_tax_rate,
                    }
                )
                continue

        # Pattern 2: "Item Name .... 450.00"
        m2 = re.match(
            r"^([A-Za-z][A-Za-z0-9 &/(),.\-]{2,60}?)\s+(?:rs\.?|₹)?\s*([\d,]+\.\d{2})$",
            ln,
        )
        if m2:
            desc = m2.group(1).strip()
            rate_paise = parse_rupees_to_paise(m2.group(2))
            if rate_paise > 0:
                parsed_items.append(
                    {
                        "description": desc,
                        "quantity": 1,
                        "unit_price": f"{rate_paise / 100:.2f}",
                        "tax_rate": default_tax_rate,
                    }
                )

    if not parsed_items and total_paise > 0:
        parsed_items.append(
            {
                "description": f"Scanned Bill ({vendor or 'Expense'})",
                "quantity": 1,
                "unit_price": f"{total_paise / 100:.2f}",
                "tax_rate": 0.0,
            }
        )

    return {
        "vendor": vendor,
        "invoice_number": inv_num,
        "issue_date": issue_date,
        "items": parsed_items,
        "total_paise": total_paise,
        "raw_text": text,
    }
