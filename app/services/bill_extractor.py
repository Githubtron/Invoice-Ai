"""Vision-LLM bill extractor (via LiteLLM) with Pydantic validation, reconciliation, and Tesseract fallback."""

import base64
import json
import os
import re
import time
from typing import Callable, Literal, Optional

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import litellm
from dotenv import load_dotenv
from PIL import Image
from pydantic import BaseModel, Field, field_validator

from app.config import settings
from app.services.ocr_service import (
    extract_text_from_image,
    load_document_pages,
    parse_bill_text,
    preprocess_for_llm,
)

_SYSTEM_PROMPT = """You are an expert Indian GST invoice and receipt extraction engine.
Read the bill image(s) carefully and return ONLY a single valid JSON object (no markdown commentary outside JSON).

Use this exact JSON schema:
{
  "party_name": "Seller/vendor business name (the issuer of the bill, NOT 'Bill To' unless it's clearly the only name)",
  "gstin": "15-character seller GSTIN uppercase, or empty string if absent",
  "phone": "Seller phone number (digits/string), or empty string",
  "address": "Seller address, or empty string",
  "bill_number": "Exact invoice/bill number (e.g. SK-2026-108, PH/26-27/551), or empty string",
  "issue_date": "YYYY-MM-DD or null",
  "due_date": "YYYY-MM-DD or null",
  "line_items": [
    {
      "description": "Clean item/service name (exclude Sr no and HSN code)",
      "qty": 1.0,
      "rate": 0.0,
      "gst_percent": 0.0,
      "amount": 0.0,
      "confidence": 0.9
    }
  ],
  "subtotal": 0.0,
  "tax": 0.0,
  "discount": 0.0,
  "total": 0.0,
  "field_confidence": {
    "party_name": 0.9,
    "gstin": 0.9,
    "phone": 0.9,
    "address": 0.8,
    "bill_number": 0.9,
    "issue_date": 0.9,
    "due_date": 0.9,
    "line_items": 0.9,
    "total": 0.95
  }
}

Rules:
- Convert Indian dates (DD/MM/YYYY, DD-MM-YYYY, DD/MM/YY, DD Mon YYYY) to YYYY-MM-DD.
- All monetary values must be plain numbers (no Rs, ₹, INR, or commas).
- For multi-column GST tables with CGST + SGST (e.g. 9% + 9%), set gst_percent to their sum (18.0) and tax to the total tax amount (CGST + SGST + IGST).
- For handwritten or blurry bills, still extract your best reading and lower the confidence score for uncertain fields (0.0 to 1.0).
- If a field is not visible on the bill, use "" for strings, null for dates/missing totals, 0.0 for discount, and confidence 0.0.
- Do NOT invent items or copy Subtotal into total — always use Grand Total / Net Payable for total.
"""


class ExtractedLineItem(BaseModel):
    description: str = ""
    qty: float = 1.0
    rate: float = 0.0
    gst_percent: float = 0.0
    amount: float = 0.0
    confidence: float = 0.8

    @field_validator("qty", "rate", "gst_percent", "amount", "confidence", mode="before")
    @classmethod
    def _coerce_float(cls, v):
        if v is None or v == "":
            return 0.0
        if isinstance(v, str):
            v = v.replace(",", "").replace("₹", "").replace("Rs.", "").replace("Rs", "").strip()
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0

    @field_validator("confidence")
    @classmethod
    def _clamp_conf(cls, v: float) -> float:
        return round(max(0.0, min(1.0, v)), 3)


class BillExtractionResult(BaseModel):
    party_name: str = ""
    gstin: str = ""
    phone: str = ""
    address: str = ""
    bill_number: str = ""
    issue_date: Optional[str] = None
    due_date: Optional[str] = None
    line_items: list[ExtractedLineItem] = Field(default_factory=list)
    subtotal: Optional[float] = None
    tax: Optional[float] = None
    discount: float = 0.0
    total: Optional[float] = None
    field_confidence: dict[str, float] = Field(default_factory=dict)
    totals_reconciled: bool = False
    totals_mismatch_note: str = ""
    extractor_used: Literal["vision_llm", "tesseract_fallback"] = "tesseract_fallback"
    model_used: str = ""
    latency_ms: float = 0.0
    page_count: int = 1
    warnings: list[str] = Field(default_factory=list)
    raw_text: str = ""

    @field_validator("party_name", "gstin", "phone", "address", "bill_number", mode="before")
    @classmethod
    def _coerce_str(cls, v):
        return "" if v is None else str(v).strip()

    @field_validator("discount", mode="before")
    @classmethod
    def _coerce_discount(cls, v):
        if v is None or v == "":
            return 0.0
        try:
            return max(0.0, float(v))
        except (TypeError, ValueError):
            return 0.0

    @field_validator("subtotal", "tax", "total", mode="before")
    @classmethod
    def _coerce_opt_float(cls, v):
        if v is None or v == "":
            return None
        if isinstance(v, str):
            v = v.replace(",", "").replace("₹", "").replace("Rs.", "").replace("Rs", "").strip()
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    @field_validator("field_confidence", mode="before")
    @classmethod
    def _clamp_conf_dict(cls, v):
        if not isinstance(v, dict):
            return {}
        out: dict[str, float] = {}
        for k, val in v.items():
            try:
                out[str(k)] = round(max(0.0, min(1.0, float(val))), 3)
            except (TypeError, ValueError):
                continue
        return out

    def to_legacy_dict(self) -> dict:
        """Convert to dict shape expected by scan.html template."""
        items_out = []
        for it in self.line_items:
            items_out.append(
                {
                    "description": it.description,
                    "quantity": it.qty,
                    "unit_price": f"{it.rate:.2f}",
                    "tax_rate": it.gst_percent,
                    "amount": round(it.amount, 2),
                    "confidence": it.confidence,
                }
            )
        return {
            "vendor": self.party_name,
            "gstin": self.gstin,
            "phone": self.phone,
            "address": self.address,
            "invoice_number": self.bill_number,
            "issue_date": self.issue_date or "",
            "due_date": self.due_date or "",
            "items": items_out,
            "subtotal": self.subtotal,
            "tax": self.tax,
            "discount": self.discount,
            "total": self.total,
            "total_paise": int(round((self.total or 0.0) * 100)),
            "field_confidence": self.field_confidence,
            "totals_reconciled": self.totals_reconciled,
            "totals_mismatch_note": self.totals_mismatch_note,
            "extractor_used": self.extractor_used,
            "model_used": self.model_used,
            "latency_ms": self.latency_ms,
            "page_count": self.page_count,
            "warnings": self.warnings,
            "raw_text": self.raw_text,
        }


def reconcile_totals(result: BillExtractionResult, tolerance_rupees: float = 1.0) -> BillExtractionResult:
    """Validate that line items + tax - discount == total within tolerance (default ₹1.00)."""
    base_sum = sum(it.qty * it.rate for it in result.line_items)
    amt_sum = sum(it.amount for it in result.line_items)
    tax_val = (
        result.tax
        if result.tax is not None
        else sum(it.qty * it.rate * (it.gst_percent / 100.0) for it in result.line_items)
    )
    disc_val = result.discount or 0.0
    total_val = result.total

    if not result.line_items and (total_val is None or total_val <= 0):
        result.totals_reconciled = False
        result.totals_mismatch_note = "No line items or grand total could be extracted."
        result.field_confidence["total"] = min(result.field_confidence.get("total", 0.0), 0.3)
        result.field_confidence["line_items"] = min(result.field_confidence.get("line_items", 0.0), 0.3)
        return result

    if total_val is None or total_val <= 0:
        result.totals_reconciled = False
        result.totals_mismatch_note = f"Grand total missing (line items sum to ₹{base_sum:,.2f} + tax ₹{tax_val:,.2f})."
        result.field_confidence["total"] = 0.0
        result.warnings.append(result.totals_mismatch_note)
        return result

    if not result.line_items:
        result.totals_reconciled = False
        result.totals_mismatch_note = f"No line items extracted to reconcile against grand total ₹{total_val:,.2f}."
        result.field_confidence["line_items"] = 0.0
        result.warnings.append(result.totals_mismatch_note)
        return result

    expected_from_base = base_sum + tax_val - disc_val
    # Some bills store tax-inclusive amount on each line item
    expected_from_amt_incl = amt_sum - disc_val
    expected_from_amt_excl = amt_sum + tax_val - disc_val

    matched = (
        abs(expected_from_base - total_val) <= tolerance_rupees
        or (amt_sum > 0 and abs(expected_from_amt_incl - total_val) <= tolerance_rupees)
        or (amt_sum > 0 and abs(expected_from_amt_excl - total_val) <= tolerance_rupees)
    )

    if matched:
        result.totals_reconciled = True
        result.totals_mismatch_note = ""
        # Fill subtotal if missing
        if result.subtotal is None and base_sum > 0:
            result.subtotal = round(base_sum, 2)
    else:
        result.totals_reconciled = False
        diff = total_val - expected_from_base
        result.totals_mismatch_note = (
            f"Totals mismatch: items (₹{base_sum:,.2f}) + tax (₹{tax_val:,.2f}) - "
            f"discount (₹{disc_val:,.2f}) = ₹{expected_from_base:,.2f}, "
            f"but extracted total is ₹{total_val:,.2f} (diff ₹{diff:+,.2f})."
        )
        result.warnings.append(result.totals_mismatch_note)
        result.field_confidence["total"] = min(result.field_confidence.get("total", 0.5), 0.45)
        result.field_confidence["line_items"] = min(result.field_confidence.get("line_items", 0.5), 0.45)

    return result


def _strip_json_response(text: str) -> str:
    """Strip <think>...</think> blocks and markdown fences before JSON parsing."""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()
    if not cleaned.startswith("{"):
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            cleaned = cleaned[start : end + 1]
    return cleaned


def _get_vision_config() -> tuple[str, str]:
    if "PYTEST_CURRENT_TEST" not in os.environ:
        load_dotenv(override=True)
    model = (
        os.getenv("LITELLM_VISION_MODEL", "").strip()
        or os.getenv("LITELLM_MODEL", "").strip()
        or settings.litellm_vision_model
    )
    api_key = os.getenv("VISION_API_KEY", "").strip() or os.getenv("GROQ_API_KEY", "").strip()
    return model, api_key


def is_vision_llm_configured() -> bool:
    _model, api_key = _get_vision_config()
    return bool(api_key)


def extract_bill_with_vision_llm(
    pages: list[Image.Image],
    *,
    default_tax_rate: float = 18.0,
    model: str | None = None,
    api_key: str | None = None,
) -> BillExtractionResult:
    """Send preprocessed page image(s) to the configured vision LLM and validate strict JSON output."""
    cfg_model, cfg_key = _get_vision_config()
    use_model = model or cfg_model
    use_key = api_key or cfg_key
    if not use_key:
        raise RuntimeError("No vision LLM API key configured (set GROQ_API_KEY or VISION_API_KEY in .env).")

    t0 = time.perf_counter()
    content: list[dict] = [
        {
            "type": "text",
            "text": (
                f"Extract all fields from this {len(pages)}-page bill/invoice as strict JSON. "
                f"If tax rate is missing on a line item that clearly has tax, default GST percent is {default_tax_rate}."
            ),
        }
    ]
    for page in pages:
        jpg_bytes = preprocess_for_llm(page, max_dim=1152)
        b64 = base64.b64encode(jpg_bytes).decode("ascii")
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})

    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            resp = litellm.completion(
                model=use_model,
                api_key=use_key,
                messages=[
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": content},
                ],
                max_tokens=1500,
                temperature=0.0,
                timeout=35,
            )
            raw_content = resp.choices[0].message.content or ""
            json_str = _strip_json_response(raw_content)
            payload = json.loads(json_str)
            result = BillExtractionResult.model_validate(payload)
            result.extractor_used = "vision_llm"
            result.model_used = use_model
            result.page_count = len(pages)
            result.latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            result.raw_text = json.dumps(payload, indent=2)
            return reconcile_totals(result)
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(0.6)
                continue
    raise RuntimeError(f"Vision LLM extraction failed ({use_model}): {last_exc}") from last_exc


def extract_bill_with_fallback(
    file_bytes: bytes,
    *,
    default_tax_rate: float = 18.0,
    ocr_fn: Callable[[bytes], str] | None = None,
    page_count: int = 1,
) -> BillExtractionResult:
    """Run Tesseract + upgraded regex fallback and wrap in validated BillExtractionResult."""
    t0 = time.perf_counter()
    runner = ocr_fn or extract_text_from_image
    raw_text = runner(file_bytes)
    parsed = parse_bill_text(raw_text, default_tax_rate=default_tax_rate)

    items = [
        ExtractedLineItem(
            description=it.get("description", ""),
            qty=float(it.get("quantity", 1.0)),
            rate=float(it.get("unit_price", 0.0) or 0.0),
            gst_percent=float(it.get("tax_rate", default_tax_rate) or 0.0),
            amount=float(it.get("amount", 0.0) or (float(it.get("quantity", 1.0)) * float(it.get("unit_price", 0.0) or 0.0))),
            confidence=0.65,
        )
        for it in parsed.get("items", [])
    ]

    total = round(parsed["total_paise"] / 100.0, 2) if parsed.get("total_paise") else None
    subtotal = round(parsed["subtotal_paise"] / 100.0, 2) if parsed.get("subtotal_paise") else None
    tax = round(parsed["tax_paise"] / 100.0, 2) if parsed.get("tax_paise") else None
    discount = round(parsed["discount_paise"] / 100.0, 2) if parsed.get("discount_paise") else 0.0

    conf = {
        "party_name": 0.65 if parsed.get("vendor") else 0.0,
        "gstin": 0.80 if parsed.get("gstin") else 0.0,
        "phone": 0.75 if parsed.get("phone") else 0.0,
        "address": 0.50 if parsed.get("address") else 0.0,
        "bill_number": 0.70 if parsed.get("invoice_number") else 0.0,
        "issue_date": 0.70 if parsed.get("issue_date") else 0.0,
        "due_date": 0.70 if parsed.get("due_date") else 0.0,
        "line_items": 0.65 if items else 0.0,
        "total": 0.70 if total else 0.0,
    }

    result = BillExtractionResult(
        party_name=parsed.get("vendor", ""),
        gstin=parsed.get("gstin", ""),
        phone=parsed.get("phone", ""),
        address=parsed.get("address", ""),
        bill_number=parsed.get("invoice_number", ""),
        issue_date=parsed.get("issue_date") or None,
        due_date=parsed.get("due_date") or None,
        line_items=items,
        subtotal=subtotal,
        tax=tax,
        discount=discount,
        total=total,
        field_confidence=conf,
        extractor_used="tesseract_fallback",
        model_used="tesseract+regex",
        latency_ms=round((time.perf_counter() - t0) * 1000.0, 1),
        page_count=page_count,
        raw_text=raw_text,
    )
    return reconcile_totals(result)


def extract_bill(
    file_bytes: bytes,
    *,
    default_tax_rate: float = 18.0,
    allow_cloud: bool = True,
    ocr_fn: Callable[[bytes], str] | None = None,
    allow_llm_in_tests: bool = False,
) -> BillExtractionResult:
    """Unified extraction entrypoint: Vision LLM first, graceful Tesseract fallback with clear warning."""
    pages = load_document_pages(file_bytes, max_pages=5)
    in_pytest = "PYTEST_CURRENT_TEST" in os.environ
    use_cloud = allow_cloud and is_vision_llm_configured() and (not in_pytest or allow_llm_in_tests)

    fallback_reason = ""
    if use_cloud:
        try:
            return extract_bill_with_vision_llm(pages, default_tax_rate=default_tax_rate)
        except Exception as exc:
            fallback_reason = f"Cloud vision AI was unavailable ({exc}). "
    elif not allow_cloud:
        fallback_reason = "Cloud extraction is disabled in Business Settings. "
    elif not is_vision_llm_configured():
        fallback_reason = "No cloud vision API key is configured. "

    result = extract_bill_with_fallback(
        file_bytes,
        default_tax_rate=default_tax_rate,
        ocr_fn=ocr_fn,
        page_count=len(pages),
    )
    if fallback_reason:
        result.warnings.insert(
            0,
            fallback_reason + "Using local Tesseract OCR fallback — accuracy may be reduced on photos, receipts, or handwriting.",
        )
    return result
