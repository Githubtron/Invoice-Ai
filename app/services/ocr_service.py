"""Bill preprocessing (Pillow + OpenCV), multi-page PDF rendering, Tesseract OCR, and regex parser."""

from __future__ import annotations

import os
import re
import shutil
from datetime import date, datetime
from io import BytesIO

from dotenv import load_dotenv
from PIL import Image, ImageOps, UnidentifiedImageError

from app.config import settings
from app.services.invoice_service import parse_rupees_to_paise

_GSTIN_RE = re.compile(r"\b(\d{2}[A-Z]{5}\d{4}[A-Z][A-Z0-9]Z[A-Z0-9])\b", re.IGNORECASE)
_PHONE_RE = re.compile(r"(?:\+91[\s\-]?)?([6-9]\d{9})\b")
_BAD_INV_TOKENS = {
    "DATE", "TAX", "INVOICE", "BILL", "NO", "NUM", "NUMBER", "RECEIPT",
    "AMOUNT", "TOTAL", "GST", "GSTIN", "DUE", "PHONE", "TEL", "CASH", "MEMO",
}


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
            import pytesseract

            pytesseract.pytesseract.tesseract_cmd = path
            return path
    return None


def is_pdf_bytes(file_bytes: bytes) -> bool:
    return file_bytes[:4] == b"%PDF"


def load_document_pages(file_bytes: bytes, max_pages: int = 5) -> list[Image.Image]:
    """Load an image (with EXIF auto-orient) or render up to max_pages of a PDF to RGB PIL Images."""
    if is_pdf_bytes(file_bytes):
        import pypdfium2 as pdfium

        try:
            pdf = pdfium.PdfDocument(file_bytes)
        except Exception as exc:
            raise ValueError("Could not read this PDF file. Please upload a valid PDF or image.") from exc
        pages: list[Image.Image] = []
        try:
            count = min(len(pdf), max_pages)
            if count == 0:
                raise ValueError("This PDF appears to have no pages.")
            for i in range(count):
                page = pdf[i]
                bitmap = page.render(scale=200 / 72)
                pil_img = bitmap.to_pil().convert("RGB")
                pages.append(pil_img)
        finally:
            pdf.close()
        return pages

    try:
        img = Image.open(BytesIO(file_bytes))
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError(
            "Could not read this file as an image. Please upload a valid PNG, JPG, or WEBP photo."
        ) from exc

    img = ImageOps.exif_transpose(img)
    return [img.convert("RGB")]


def _detect_osd_rotation(img: Image.Image) -> int:
    """Detect 90/180/270 clockwise rotation needed using Tesseract OSD. Returns 0 if unsure."""
    if not _configure_tesseract():
        return 0
    import pytesseract

    try:
        osd = pytesseract.image_to_osd(img, config="--psm 0")
    except (pytesseract.TesseractError, pytesseract.TesseractNotFoundError, RuntimeError):
        return 0
    m_rot = re.search(r"Rotate:\s*(\d+)", osd)
    m_conf = re.search(r"Orientation confidence:\s*([0-9.]+)", osd)
    if not m_rot or not m_conf:
        return 0
    rot = int(m_rot.group(1))
    conf = float(m_conf.group(1))
    if rot in (90, 180, 270) and conf >= 1.5:
        return rot
    return 0


def _deskew_cv(gray: "np.ndarray") -> "np.ndarray":
    """Estimate and correct small skew angles (-15 to +15 deg) using OpenCV."""
    import cv2
    import numpy as np

    h, w = gray.shape[:2]
    if h < 100 or w < 100:
        return gray
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    _, thresh = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    coords = np.column_stack(np.where(thresh > 0))
    if coords.shape[0] < 50:
        return gray
    # Avoid running minAreaRect on extreme background noise (>60% dark pixels)
    if coords.shape[0] > 0.60 * h * w:
        return gray

    # Use probabilistic Hough lines on text edges for more stable bill skew than minAreaRect
    edges = cv2.Canny(blur, 50, 150, apertureSize=3)
    lines = cv2.HoughLinesP(edges, 1, np.pi / 180.0, threshold=100, minLineLength=max(40, w // 6), maxLineGap=15)
    angles: list[float] = []
    if lines is not None:
        for x1, y1, x2, y2 in np.asarray(lines).reshape(-1, 4):
            ang = float(np.degrees(np.arctan2(y2 - y1, x2 - x1)))
            if -15.0 <= ang <= 15.0:
                angles.append(ang)
    if not angles:
        return gray

    median_angle = float(np.median(angles))
    if abs(median_angle) < 0.5 or abs(median_angle) > 15.0:
        return gray

    center = (w // 2, h // 2)
    rot_mat = cv2.getRotationMatrix2D(center, median_angle, 1.0)
    rotated = cv2.warpAffine(
        gray,
        rot_mat,
        (w, h),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=255,
    )
    return rotated


def _enhance_color_for_llm(img: Image.Image) -> Image.Image:
    """Gentle OpenCV contrast enhancement on luminance channel for vision LLM readability."""
    import cv2
    import numpy as np

    rgb = np.array(img.convert("RGB"))
    lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB)
    l_ch, a_ch, b_ch = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(8, 8))
    l_eq = clahe.apply(l_ch)
    merged = cv2.merge((l_eq, a_ch, b_ch))
    out_rgb = cv2.cvtColor(merged, cv2.COLOR_LAB2RGB)
    return Image.fromarray(out_rgb)


def preprocess_for_llm(img: Image.Image, max_dim: int = 1152) -> bytes:
    """Preprocess a single bill page for vision LLM: OSD rotation, gentle contrast, downscale, JPEG."""
    rot = _detect_osd_rotation(img)
    if rot:
        img = img.rotate(-rot, expand=True)

    # Deskew in RGB when clear horizontal lines exist (preserve color cues for handwritten ink)
    w, h = img.size
    if max(w, h) > max_dim:
        scale = max_dim / float(max(w, h))
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)

    img = _enhance_color_for_llm(img)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=86)
    return buf.getvalue()


def _preprocess_pil_for_tesseract(img: Image.Image) -> Image.Image:
    """OSD rotation -> grayscale -> upscale if small -> deskew -> light denoise -> CLAHE contrast."""
    import cv2
    import numpy as np

    rot = _detect_osd_rotation(img)
    if rot:
        img = img.rotate(-rot, expand=True)

    rgb = np.array(img.convert("RGB"))
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)

    h, w = gray.shape[:2]
    if w < 1000:
        scale = max(2.0, min(3.0, 1200.0 / max(1, w)))
        gray = cv2.resize(gray, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_CUBIC)

    gray = _deskew_cv(gray)
    # Fast edge-preserving denoise + gentle CLAHE (preserves thin strokes on blurry/thermal bills)
    denoised = cv2.bilateralFilter(gray, d=5, sigmaColor=35, sigmaSpace=35)
    clahe = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(8, 8))
    enhanced = clahe.apply(denoised)
    # Linear stretch (mild autocontrast) without harsh binary speckling
    norm = cv2.normalize(enhanced, None, 0, 255, cv2.NORM_MINMAX)
    return Image.fromarray(norm, mode="L")


def _preprocess_adaptive_backup(gray_img: Image.Image) -> Image.Image:
    """Adaptive threshold backup for uneven-lighting or faded thermal receipts."""
    import cv2
    import numpy as np

    arr = np.array(gray_img.convert("L"))
    adapt = cv2.adaptiveThreshold(
        arr, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 12
    )
    return Image.fromarray(adapt, mode="L")


def preprocess_bill_image(image_bytes: bytes) -> Image.Image:
    """Open (EXIF auto-orient), OSD-rotate, upscale, deskew, denoise, and boost contrast."""
    pages = load_document_pages(image_bytes, max_pages=1)
    return _preprocess_pil_for_tesseract(pages[0])


def extract_text_from_image(image_bytes: bytes) -> str:
    """Run Pillow + OpenCV preprocessing and Tesseract OCR across image or multi-page PDF."""
    pages = load_document_pages(image_bytes, max_pages=5)
    tesseract_path = _configure_tesseract()
    if not tesseract_path:
        raise RuntimeError(
            "Tesseract OCR is not installed or not found. "
            "Install Tesseract on Windows and set TESSERACT_CMD in your .env file "
            "(e.g., C:\\Program Files\\Tesseract-OCR\\tesseract.exe)."
        )
    import pytesseract

    texts: list[str] = []
    for page in pages:
        processed = _preprocess_pil_for_tesseract(page)
        try:
            txt = pytesseract.image_to_string(processed, config="--psm 3")
            # If output looks sparse or low-signal (e.g. heavily faded thermal/shadow photo), retry with adaptive threshold
            if len(re.findall(r"[A-Za-z0-9]", txt)) < 40:
                txt2 = pytesseract.image_to_string(_preprocess_adaptive_backup(processed), config="--psm 3")
                if len(re.findall(r"[A-Za-z0-9]", txt2)) > len(re.findall(r"[A-Za-z0-9]", txt)):
                    txt = txt2
        except pytesseract.TesseractNotFoundError as exc:
            raise RuntimeError(
                "Tesseract executable could not be started. Check TESSERACT_CMD in your .env file."
            ) from exc
        if txt.strip():
            texts.append(txt.strip())
    return "\n\n".join(texts)


def _parse_bill_date(text: str, label_re: str | None = None) -> str:
    search_text = text
    if label_re:
        m_lbl = re.search(label_re + r"[^\n]{0,40}", text, re.IGNORECASE)
        if m_lbl:
            search_text = m_lbl.group(0)
        else:
            return ""

    patterns = [
        r"\b(\d{4}-\d{2}-\d{2})\b",
        r"\b(\d{1,2}[/-]\d{1,2}[/-]\d{4})\b",
        r"\b(\d{1,2}[/-]\d{1,2}[/-]\d{2})\b",
        r"\b(\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4})\b",
    ]
    for pat in patterns:
        m = re.search(pat, search_text, re.IGNORECASE)
        if m:
            raw = m.group(1)
            for fmt in (
                "%Y-%m-%d",
                "%d/%m/%Y",
                "%d-%m-%Y",
                "%d/%m/%y",
                "%d-%m-%y",
                "%d %b %Y",
                "%d %B %Y",
            ):
                try:
                    return datetime.strptime(raw, fmt).date().isoformat()
                except ValueError:
                    continue
    return ""


def _parse_money_rupees(raw: str) -> int:
    """Parse rupee string tolerating OCR quirks (trailing /-, commas, trailing dot)."""
    cleaned = raw.strip().rstrip("/-").rstrip(".").replace(",", "")
    if not cleaned:
        return 0
    return parse_rupees_to_paise(cleaned)


def _extract_invoice_number(text: str) -> str:
    """Extract bill/invoice number strictly on the same line, rejecting header words like TAX INVOICE."""
    patterns = [
        r"(?:tax[ \t]+)?(?:invoice|inv|bill|receipt)[ \t]*(?:no\.?|number|num|#)[ \t]*[:=\-#]?[ \t]*([A-Z0-9][A-Z0-9\-/.]{1,24})",
        r"(?:invoice|bill)[ \t]*[:#][ \t]*([A-Z0-9][A-Z0-9\-/.]{1,24})",
    ]
    for pat in patterns:
        for m in re.finditer(pat, text, re.IGNORECASE):
            cand = m.group(1).strip().rstrip(".,;:")
            if cand.upper() in _BAD_INV_TOKENS:
                continue
            if len(cand) < 2 or not re.search(r"\d", cand):
                continue
            return cand
    return ""


def _extract_labeled_amount(text: str, tier_patterns: list[str], take_last: bool = True) -> int:
    amt_pat = r"(?:rs\.?,?|re\.?,?|inr|₹|=)?[ \t]*([\d,]+(?:\.\d{1,2})?)[ \t]*(?:/-)?"
    for label in tier_patterns:
        regex = rf"(?:{label})[ \t]*[:\-=]?[ \t]*{amt_pat}"
        matches = list(re.finditer(regex, text, re.IGNORECASE))
        if matches:
            chosen = matches[-1] if take_last else matches[0]
            paise = _parse_money_rupees(chosen.group(1))
            if paise > 0:
                return paise
    return 0


def _clean_vendor_line(line: str) -> str:
    # Strip right-column metadata merged by two-column OCR layouts
    cleaned = re.split(
        r"\s+(?:invoice\s*no\.?|inv\s*no\.?|bill\s*no\.?|date\s*:|gstin\s*:|phone\s*:|tel\s*:|ph\s*:)",
        line,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    cleaned = re.sub(r"[^A-Za-z0-9 &.,'()-]", "", cleaned).strip(" -|:,")
    return cleaned


def _parse_gst_table_row(line: str) -> dict | None:
    """Parse multi-column GST invoice rows: desc [HSN] qty rate taxable cgst sgst total (or igst)."""
    # Extract description prefix + trailing numeric tokens
    m = re.match(r"^([A-Za-z][A-Za-z0-9 &/(),.\-]{1,60}?)\s+((?:\d[\d,]*\.?\d*\s*){5,8})$", line)
    if not m:
        return None
    desc = m.group(1).strip()
    raw_nums = re.findall(r"\d[\d,]*(?:\.\d{1,2})?", m.group(2))
    if len(raw_nums) < 5:
        return None
    vals = [float(v.replace(",", "")) for v in raw_nums]

    # Try offset 0 (no HSN) and offset 1 (4-8 digit integer HSN code)
    candidate_offsets = [0]
    if len(raw_nums) >= 6 and raw_nums[0].isdigit() and 4 <= len(raw_nums[0]) <= 8:
        candidate_offsets.insert(0, 1)

    for off in candidate_offsets:
        rem = vals[off:]
        # 6 values: qty, rate, taxable, cgst, sgst, total
        if len(rem) == 6:
            qty, rate, taxable, cgst, sgst, total = rem
            if qty <= 0 or rate <= 0 or taxable <= 0 or total <= 0:
                continue
            if abs(qty * rate - taxable) <= max(2.0, 0.03 * taxable) and abs(
                taxable + cgst + sgst - total
            ) <= max(2.5, 0.02 * total):
                tax_pct = round(((cgst + sgst) / taxable) * 100.0, 1)
                return {
                    "description": desc,
                    "quantity": qty,
                    "unit_price": f"{rate:.2f}",
                    "tax_rate": tax_pct,
                    "amount": round(total, 2),
                }
        # 5 values: qty, rate, taxable, igst, total
        if len(rem) == 5:
            qty, rate, taxable, igst, total = rem
            if qty <= 0 or rate <= 0 or taxable <= 0 or total <= 0:
                continue
            if abs(qty * rate - taxable) <= max(2.0, 0.03 * taxable) and abs(
                taxable + igst - total
            ) <= max(2.5, 0.02 * total):
                tax_pct = round((igst / taxable) * 100.0, 1)
                return {
                    "description": desc,
                    "quantity": qty,
                    "unit_price": f"{rate:.2f}",
                    "tax_rate": tax_pct,
                    "amount": round(total, 2),
                }
    return None


def parse_bill_text(text: str, default_tax_rate: float = 18.0) -> dict:
    """Extract vendor, GSTIN, phone, address, bill number, dates, line items, and totals from OCR text."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

    # Seller section ends before "Bill To" / "Ship To"
    seller_split = re.split(r"\b(?:bill\s*to|ship\s*to|buyer)\s*:", text, maxsplit=1, flags=re.IGNORECASE)
    seller_text = seller_split[0]

    # Vendor: first meaningful non-header text line
    vendor = ""
    skip_words = (
        "tax invoice", "invoice", "bill of supply", "cash memo", "receipt",
        "gstin", "original for", "duplicate for", "page ", "sr ",
    )
    vendor_idx = -1
    for idx, ln in enumerate(lines[:8]):
        low = ln.lower()
        if any(low == w or low.startswith(w + ":") or low.startswith(w + " ") for w in skip_words):
            continue
        if len(ln) >= 3 and re.search(r"[A-Za-z]{2,}", ln):
            cleaned = _clean_vendor_line(ln)
            if len(cleaned) >= 3:
                vendor = cleaned
                vendor_idx = idx
                break

    # Address heuristic: line directly below vendor if it looks like a street/city/PIN
    address = ""
    if 0 <= vendor_idx < len(lines) - 1:
        next_ln = lines[vendor_idx + 1]
        if not re.search(r"\b(gstin|invoice\s*no|bill\s*no|date\s*:)\b", next_ln, re.I) and (
            re.search(r"\b\d{6}\b", next_ln) or "," in next_ln or re.search(r"\b(road|rd|street|st|park|nagar|block|estate|plot)\b", next_ln, re.I)
        ):
            address = re.sub(r"\s*\|\s*(?:phone|tel|ph|gstin).*$", "", next_ln, flags=re.I).strip()

    # GSTIN & Phone (prefer seller section)
    gstin_match = _GSTIN_RE.search(seller_text) or _GSTIN_RE.search(text)
    gstin = gstin_match.group(1).upper() if gstin_match else ""

    phone_match = _PHONE_RE.search(seller_text) or _PHONE_RE.search(text)
    phone = phone_match.group(1) if phone_match else ""

    # Invoice number (strictly same-line, rejects header words)
    inv_num = _extract_invoice_number(text)

    # Dates (prefer labeled invoice date, then any date; separate due date)
    issue_date = (
        _parse_bill_date(text, r"(?:invoice|bill|inv)\s*date|date")
        or _parse_bill_date(text)
        or date.today().isoformat()
    )
    due_date = _parse_bill_date(text, r"due\s*date")

    # Totals (strict tier priority: Grand/Net Total BEFORE generic Total; exclude Subtotal)
    total_paise = _extract_labeled_amount(
        text,
        [
            r"grand\s*total|net\s*total|net\s*payable|total\s*payable|amount\s*payable|balance\s*due|net\s*amount",
            r"(?<!sub)(?<!sub\s)(?<!taxable\s)\btotal\b",
        ],
        take_last=True,
    )
    subtotal_paise = _extract_labeled_amount(
        text,
        [r"sub\s*total|subtotal|taxable\s*value|taxable\s*amount"],
        take_last=True,
    )
    discount_paise = _extract_labeled_amount(text, [r"\bdiscount\b"], take_last=True)

    # Explicit printed Round-off (ONLY if explicitly present and within ±₹1.00; never derived)
    round_off: float | None = None
    ro_match = re.search(
        r"\bround[\s\-]*off\b[ \t]*[:\-=]?[ \t]*([+\-\u2212]?)[ \t]*(?:rs\.?,?|inr|₹|■)?[ \t]*([0-9]+(?:\.[0-9]{1,2})?)",
        text,
        re.IGNORECASE,
    )
    if ro_match:
        sign = -1.0 if ro_match.group(1) in ("-", "\u2212") else 1.0
        val = round(sign * float(ro_match.group(2)), 2)
        if abs(val) <= 1.0:
            round_off = val

    # Tax: check explicit GST total or sum CGST + SGST + IGST
    tax_paise = 0
    cgst_p = _extract_labeled_amount(text, [r"\bcgst(?:\s*@?\s*\d+(?:\.\d+)?%?)?"], take_last=True)
    sgst_p = _extract_labeled_amount(text, [r"\bsgst(?:\s*@?\s*\d+(?:\.\d+)?%?)?"], take_last=True)
    igst_p = _extract_labeled_amount(text, [r"\bigst(?:\s*@?\s*\d+(?:\.\d+)?%?)?"], take_last=True)
    if cgst_p or sgst_p or igst_p:
        tax_paise = cgst_p + sgst_p + igst_p
    else:
        tax_paise = _extract_labeled_amount(text, [r"\bgst(?:\s*\(\d+(?:\.\d+)?%\)|\s*@?\s*\d+(?:\.\d+)?%)?"], take_last=True)

    # Line items parsing
    parsed_items: list[dict] = []
    ignore_line = re.compile(
        r"\b(subtotal|sub\s*total|cgst|sgst|igst|gstin|taxable\s*value|tax\s*invoice|discount|grand\s*total|net\s*total|total\s*payable|total|balance|round\s*off|thank\s*you|description|qty|hsn)\b",
        re.IGNORECASE,
    )
    header_or_meta_line = re.compile(
        r"\b(invoice\s*no|bill\s*no|due\s*date|invoice\s*date|place\s*of\s*supply|bill\s*to|phone|tel|ph\s*:)\b",
        re.IGNORECASE,
    )

    for raw_ln in lines:
        if ignore_line.search(raw_ln) or header_or_meta_line.search(raw_ln):
            continue
        # Strip leading serial number column ("1 ", "2. ", "3) ")
        ln = re.sub(r"^\s*\d{1,2}[.)|:\s]+(?=[A-Za-z])", "", raw_ln).strip()
        if not ln:
            continue

        # Pattern 0: Multi-column GST table row (with optional HSN, CGST, SGST/IGST, Total)
        gst_item = _parse_gst_table_row(ln)
        if gst_item:
            parsed_items.append(gst_item)
            continue

        # Pattern 1: "Item Name   2 x 500.00 [= 1000.00]" or "Item Name   2   500.00   1000.00"
        m1 = re.match(
            r"^([A-Za-z][A-Za-z0-9 &/(),.\-]{2,60}?)\s+(\d+(?:\.\d+)?)\s*(?:[xX*×«]|x»)?\s*(?:rs\.?|₹)?\s*([\d,]+(?:\.\d{1,2})?)(?:\s*[=]?\s*(?:rs\.?|₹)?\s*([\d,]+(?:\.\d{1,2})?))?$",
            ln,
        )
        if m1:
            desc = m1.group(1).strip()
            qty = float(m1.group(2))
            rate_paise = _parse_money_rupees(m1.group(3))
            amt_paise = _parse_money_rupees(m1.group(4)) if m1.group(4) else 0
            if rate_paise > 0 and 0 < qty <= 10000:
                if amt_paise == 0:
                    amt_paise = int(round(qty * rate_paise))
                parsed_items.append(
                    {
                        "description": desc,
                        "quantity": qty,
                        "unit_price": f"{rate_paise / 100:.2f}",
                        "tax_rate": default_tax_rate,
                        "amount": round(amt_paise / 100.0, 2),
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
            rate_paise = _parse_money_rupees(m2.group(2))
            if rate_paise > 0:
                parsed_items.append(
                    {
                        "description": desc,
                        "quantity": 1,
                        "unit_price": f"{rate_paise / 100:.2f}",
                        "tax_rate": default_tax_rate,
                        "amount": round(rate_paise / 100.0, 2),
                    }
                )

    return {
        "vendor": vendor,
        "gstin": gstin,
        "phone": phone,
        "address": address,
        "invoice_number": inv_num,
        "issue_date": issue_date,
        "due_date": due_date,
        "items": parsed_items,
        "subtotal_paise": subtotal_paise,
        "tax_paise": tax_paise,
        "discount_paise": discount_paise,
        "round_off": round_off,
        "total_paise": total_paise,
        "raw_text": text,
    }
