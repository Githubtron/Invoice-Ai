"""Vision-LLM bill extractor (via LiteLLM) with Pydantic validation, strict reconciliation, cache, and fallback chain."""

import base64
import hashlib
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
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import ScanExtractionCache, compute_slab_tax_paise
from app.services.invoice_service import parse_rupees_to_paise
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
  "party_name": "Seller/vendor business name (the issuer printed at the top of the bill)",
  "gstin": "15-character seller GSTIN uppercase, or empty string if absent",
  "phone": "Seller/vendor contact phone number (NEVER a customer, buyer, recipient, subscriber, or recharged mobile number), or empty string",
  "address": "Seller address, or empty string",
  "buyer_name": "Buyer / Bill To business name if printed, else empty string",
  "buyer_gstin": "15-character buyer GSTIN uppercase if printed, else empty string",
  "buyer_phone": "Customer/buyer/subscriber/recharged mobile number if printed, else empty string",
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
  "round_off": null,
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
    "tax": 0.9,
    "total": 0.95
  }
}

Rules:
- Convert Indian dates (DD/MM/YYYY, DD-MM-YYYY, DD/MM/YY, DD Mon YYYY) to YYYY-MM-DD.
- All monetary values must be plain numbers (no Rs, ₹, INR, or commas).
- Double-check every line item's qty, rate, and line amount carefully (e.g. 6 x 40 = 240, not 5 x 48).
- For multi-column GST tables with CGST + SGST (e.g. 9% + 9%), set gst_percent to their sum (18.0) and tax to the exact sum of ALL CGST + SGST + IGST rows (never include discount or subtotal in tax).
- Set round_off to the signed printed adjustment (e.g. -0.44 or 0.30) ONLY when an explicit "Round-off" / "Rounding" line is printed on the bill (within -1.00 to +1.00). Leave round_off as null when absent — NEVER compute or invent a round-off to force totals to match.
- Always extract printed subtotal when visible on the bill.
- For handwritten, faded thermal, or blurry bills, still extract your best reading and lower the confidence score for uncertain fields (0.0 to 1.0).
- If a field is not visible on the bill, use "" for strings, null for dates/missing totals, 0.0 for discount, and confidence 0.0.
- Do NOT invent items or copy Subtotal into total — always use Grand Total / Net Payable for total.
- If tax/GST is already included in a line item price (e.g. "inclusive of GST") and printed tax is 0 (no separate tax added to the total), set gst_percent to 0.0 and tax to 0.0 so GST is not double-counted.
- On mobile recharge, telecom, utility, or UPI/payment receipts, put any recharged/subscriber/customer mobile number in buyer_phone and leave phone as "" unless the merchant's own contact number is explicitly printed.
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
    buyer_name: str = ""
    buyer_gstin: str = ""
    buyer_phone: str = ""
    bill_number: str = ""
    issue_date: Optional[str] = None
    due_date: Optional[str] = None
    line_items: list[ExtractedLineItem] = Field(default_factory=list)
    subtotal: Optional[float] = None
    tax: Optional[float] = None
    discount: float = 0.0
    round_off: Optional[float] = None
    total: Optional[float] = None
    field_confidence: dict[str, float] = Field(default_factory=dict)
    totals_reconciled: bool = False
    totals_mismatch_note: str = ""
    direction: Literal["sales", "purchase"] = "purchase"
    extractor_used: Literal["vision_llm", "tesseract_fallback"] = "tesseract_fallback"
    model_used: str = ""
    cache_hit: bool = False
    image_hash: str = ""
    latency_ms: float = 0.0
    page_count: int = 1
    warnings: list[str] = Field(default_factory=list)
    raw_text: str = ""

    @field_validator(
        "party_name", "gstin", "phone", "address", "buyer_name", "buyer_gstin", "buyer_phone", "bill_number",
        mode="before",
    )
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

    @field_validator("subtotal", "tax", "round_off", "total", mode="before")
    @classmethod
    def _coerce_opt_float(cls, v):
        if v is None or v == "":
            return None
        if isinstance(v, str):
            v = (
                v.replace(",", "")
                .replace("₹", "")
                .replace("■", "")
                .replace("Rs.", "")
                .replace("Rs", "")
                .replace("\u2212", "-")
                .strip()
            )
            if not v:
                return None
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
            "buyer_name": self.buyer_name,
            "buyer_gstin": self.buyer_gstin,
            "buyer_phone": self.buyer_phone,
            "invoice_number": self.bill_number,
            "issue_date": self.issue_date or "",
            "due_date": self.due_date or "",
            "items": items_out,
            "subtotal": self.subtotal,
            "tax": self.tax,
            "discount": self.discount,
            "round_off": self.round_off,
            "total": self.total,
            "total_paise": int(round((self.total or 0.0) * 100)),
            "field_confidence": self.field_confidence,
            "totals_reconciled": self.totals_reconciled,
            "totals_mismatch_note": self.totals_mismatch_note,
            "direction": self.direction,
            "extractor_used": self.extractor_used,
            "model_used": self.model_used,
            "cache_hit": self.cache_hit,
            "image_hash": self.image_hash,
            "latency_ms": self.latency_ms,
            "page_count": self.page_count,
            "warnings": self.warnings,
            "raw_text": self.raw_text,
        }


def compute_image_hash(file_bytes: bytes) -> str:
    return hashlib.sha256(file_bytes).hexdigest()


_RECHARGE_CONTEXT_RE = re.compile(
    r"\b(mobile\s+recharg\w*|recharg\w*\s+(?:amount|successful|plan|bill)|prepaid|postpaid|dth\s+recharg\w*|subscriber\s+(?:id|no|number)|recharged\s+(?:mobile|number))\b",
    re.IGNORECASE,
)
_VENDOR_CONTACT_RE = re.compile(
    r"\b(helpline|customer\s*care|support\s*(?:no|number|phone)|merchant\s*phone|seller\s*phone|toll[\s-]?free)\b",
    re.IGNORECASE,
)


def _phone_last10(val: str) -> str:
    digits = re.sub(r"\D", "", val or "")
    return digits[-10:] if len(digits) >= 10 else ""


def _normalize_inclusive_gst(result: BillExtractionResult, tolerance_rupees: float = 1.0) -> None:
    """When printed tax is 0 and line amounts already sum to the total, clear line gst_percent to avoid double-counting."""
    if (
        result.tax is not None
        and abs(result.tax) <= 0.01
        and result.line_items
        and result.total is not None
        and result.total > 0
    ):
        base_sum = sum(it.qty * it.rate for it in result.line_items)
        amt_sum = sum(it.amount for it in result.line_items)
        disc_val = result.discount or 0.0
        base_matches = abs((base_sum - disc_val) - result.total) <= tolerance_rupees
        amt_matches = (
            all(it.amount > 0 for it in result.line_items)
            and abs((amt_sum - disc_val) - result.total) <= tolerance_rupees
        )
        if base_matches or amt_matches:
            for it in result.line_items:
                it.gst_percent = 0.0


def sanitize_vendor_phone(result: BillExtractionResult) -> BillExtractionResult:
    """Ensure a customer/subscriber/recharged mobile number is never stored as the vendor's phone."""
    p_last = _phone_last10(result.phone)
    b_last = _phone_last10(result.buyer_phone)
    if p_last and b_last and p_last == b_last:
        result.phone = ""
        result.field_confidence["phone"] = 0.0
        return result

    if result.phone.strip():
        blob = " ".join(
            [result.party_name, *(it.description for it in result.line_items), result.raw_text or ""]
        )
        if (
            _RECHARGE_CONTEXT_RE.search(blob)
            and not result.gstin.strip()
            and not result.address.strip()
            and not _VENDOR_CONTACT_RE.search(result.raw_text or "")
        ):
            if not result.buyer_phone.strip():
                result.buyer_phone = result.phone.strip()
            result.phone = ""
            result.field_confidence["phone"] = 0.0
    return result


def reconcile_totals(result: BillExtractionResult, tolerance_rupees: float = 1.0) -> BillExtractionResult:
    """Strictly validate printed round-off bounds, per-line math, printed tax vs line taxes, printed subtotal, and grand total."""
    # Clear any prior reconciliation note so repeated calls stay idempotent
    if result.totals_mismatch_note and result.totals_mismatch_note in result.warnings:
        result.warnings = [w for w in result.warnings if w != result.totals_mismatch_note]
    result.totals_mismatch_note = ""

    # 0. Printed round-off must be within ±₹1.00 (never derived to force totals to match)
    if result.round_off is not None and abs(result.round_off) > 1.0 + 1e-6:
        result.totals_reconciled = False
        result.totals_mismatch_note = (
            f"Printed round-off (₹{result.round_off:+.2f}) exceeds the ±₹1.00 limit."
        )
        result.warnings.append(result.totals_mismatch_note)
        result.field_confidence["total"] = min(result.field_confidence.get("total", 0.5), 0.40)
        return result

    round_off_val = result.round_off if result.round_off is not None else 0.0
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
        result.totals_mismatch_note = (
            f"Grand total missing (line items sum to ₹{base_sum:,.2f} + tax ₹{tax_val:,.2f})."
        )
        result.field_confidence["total"] = 0.0
        result.warnings.append(result.totals_mismatch_note)
        return result

    if not result.line_items:
        result.totals_reconciled = False
        result.totals_mismatch_note = (
            f"No line items extracted to reconcile against grand total ₹{total_val:,.2f}."
        )
        result.field_confidence["line_items"] = 0.0
        result.warnings.append(result.totals_mismatch_note)
        return result

    # 1. Per-line arithmetic check: qty * rate == amount (tax-excl OR tax-incl)
    line_issues: list[str] = []
    for idx, it in enumerate(result.line_items, start=1):
        if it.amount and it.amount > 0:
            excl = it.qty * it.rate
            incl = excl * (1.0 + (it.gst_percent or 0.0) / 100.0)
            tol = max(tolerance_rupees, 0.01 * it.amount)
            if abs(excl - it.amount) > tol and abs(incl - it.amount) > tol:
                line_issues.append(
                    f"Line {idx} ({it.description or 'item'}): {it.qty} × ₹{it.rate:.2f} = ₹{excl:.2f} ≠ ₹{it.amount:.2f}"
                )
    if line_issues:
        result.totals_reconciled = False
        result.totals_mismatch_note = "Line-item math mismatch: " + "; ".join(line_issues)
        result.warnings.append(result.totals_mismatch_note)
        result.field_confidence["line_items"] = min(result.field_confidence.get("line_items", 0.5), 0.40)
        result.field_confidence["total"] = min(result.field_confidence.get("total", 0.5), 0.45)
        return result

    # 1b. Inclusive-GST check (only clears line gst_percent when printed tax == 0 and lines already sum to total)
    _normalize_inclusive_gst(result, tolerance_rupees)

    # 2. Printed subtotal check (CRITICAL: check BEFORE tax sum so a missing item reports Subtotal mismatch!)
    if result.subtotal is not None and result.subtotal > 0:
        subtotal_ok = abs(base_sum - result.subtotal) <= tolerance_rupees
        total_from_subtotal_ok = (
            abs((result.subtotal + tax_val - disc_val + round_off_val) - total_val) <= tolerance_rupees
        )
        if not subtotal_ok:
            result.totals_reconciled = False
            diff = result.subtotal - base_sum
            result.totals_mismatch_note = (
                f"Subtotal mismatch: extracted items sum to ₹{base_sum:,.2f}, "
                f"but printed subtotal is ₹{result.subtotal:,.2f} (diff ₹{diff:+,.2f} — possible missing item)."
            )
            result.warnings.append(result.totals_mismatch_note)
            result.field_confidence["line_items"] = min(result.field_confidence.get("line_items", 0.5), 0.40)
            result.field_confidence["total"] = min(result.field_confidence.get("total", 0.5), 0.45)
            return result

    # 2b. Strict printed tax vs sum-of-line-taxes check (flag tax field; never silently overwrite it)
    if result.tax is not None and result.line_items:
        slab_pairs = [
            (
                int(round(max(0.01, float(it.qty)) * parse_rupees_to_paise(f"{it.rate:.2f}"))),
                max(0.0, min(100.0, float(it.gst_percent))),
            )
            for it in result.line_items
        ]
        line_tax_paise = compute_slab_tax_paise(slab_pairs)
        printed_tax_paise = int(round(result.tax * 100))
        if printed_tax_paise != line_tax_paise:
            result.totals_reconciled = False
            result.field_confidence["tax"] = min(result.field_confidence.get("tax", 0.5), 0.35)
            result.totals_mismatch_note = (
                f"Tax mismatch: printed tax (₹{result.tax:,.2f}) differs from "
                f"sum of line taxes (₹{line_tax_paise / 100:,.2f})."
            )
            result.warnings.append(result.totals_mismatch_note)
            return result

    if result.subtotal is not None and result.subtotal > 0:
        if not total_from_subtotal_ok:
            result.totals_reconciled = False
            expected = result.subtotal + tax_val - disc_val + round_off_val
            diff = total_val - expected
            ro_part = f" + round-off (₹{round_off_val:+,.2f})" if round_off_val else ""
            result.totals_mismatch_note = (
                f"Totals mismatch: printed subtotal (₹{result.subtotal:,.2f}) + tax (₹{tax_val:,.2f}) - "
                f"discount (₹{disc_val:,.2f}){ro_part} = ₹{expected:,.2f}, "
                f"but printed total is ₹{total_val:,.2f} (diff ₹{diff:+,.2f})."
            )
            result.warnings.append(result.totals_mismatch_note)
            result.field_confidence["total"] = min(result.field_confidence.get("total", 0.5), 0.40)
            result.field_confidence["line_items"] = min(result.field_confidence.get("line_items", 0.5), 0.45)
            return result
        _normalize_inclusive_gst(result, tolerance_rupees)
        result.totals_reconciled = True
        return result

    # 3. No printed subtotal: verify base_sum + tax - discount + round_off == total (or tax-inclusive line amounts)
    expected_from_base = base_sum + tax_val - disc_val + round_off_val
    all_have_amount = all(it.amount > 0 for it in result.line_items)
    expected_from_amt_incl = amt_sum - disc_val + round_off_val

    matched = abs(expected_from_base - total_val) <= tolerance_rupees or (
        all_have_amount and abs(expected_from_amt_incl - total_val) <= tolerance_rupees
    )
    if matched:
        _normalize_inclusive_gst(result, tolerance_rupees)
        result.totals_reconciled = True
        if result.subtotal is None and base_sum > 0:
            result.subtotal = round(base_sum, 2)
    else:
        result.totals_reconciled = False
        diff = total_val - expected_from_base
        ro_part = f" + round-off (₹{round_off_val:+,.2f})" if round_off_val else ""
        result.totals_mismatch_note = (
            f"Totals mismatch: items (₹{base_sum:,.2f}) + tax (₹{tax_val:,.2f}) - "
            f"discount (₹{disc_val:,.2f}){ro_part} = ₹{expected_from_base:,.2f}, "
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


def _get_vision_config() -> tuple[str, str, str]:
    if "PYTEST_CURRENT_TEST" not in os.environ:
        load_dotenv(override=True)
    primary = (
        os.getenv("LITELLM_VISION_MODEL", "").strip()
        or os.getenv("LITELLM_MODEL", "").strip()
        or settings.litellm_vision_model
    )
    secondary = os.getenv("LITELLM_VISION_FALLBACK", settings.litellm_vision_fallback).strip()
    api_key = os.getenv("VISION_API_KEY", "").strip() or os.getenv("GROQ_API_KEY", "").strip()
    return primary, secondary, api_key


def is_vision_llm_configured() -> bool:
    _primary, _secondary, api_key = _get_vision_config()
    return bool(api_key)


def _is_rate_limit_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "rate_limit" in msg or "ratelimit" in msg or "429" in msg or "too many requests" in msg


def _extract_retry_after_seconds(exc: Exception, default_wait: float = 10.0) -> float:
    m = re.search(r"try again in ([0-9.]+)s", str(exc), re.IGNORECASE)
    if m:
        return min(65.0, max(1.0, float(m.group(1)) + 1.5))
    return default_wait


def extract_bill_with_vision_llm(
    pages: list[Image.Image],
    *,
    default_tax_rate: float = 18.0,
    model: str | None = None,
    api_key: str | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    max_rate_limit_retries: int = 1,
) -> BillExtractionResult:
    """Send preprocessed page image(s) to a vision LLM and validate strict JSON output."""
    cfg_primary, _cfg_secondary, cfg_key = _get_vision_config()
    use_model = model or cfg_primary
    use_key = api_key or cfg_key
    sleeper = sleep_fn or time.sleep
    if not use_key:
        raise RuntimeError("No vision LLM API key configured (set GROQ_API_KEY or VISION_API_KEY in .env).")

    t0 = time.perf_counter()
    content: list[dict] = [
        {
            "type": "text",
            "text": (
                f"Extract all fields from this {len(pages)}-page bill/invoice as strict JSON. "
                f"If tax rate is missing on a line item that clearly has separate (exclusive) tax added to the total, "
                f"default GST percent is {default_tax_rate}; if tax is already included in the price or printed tax is 0, "
                f"set gst_percent to 0.0."
            ),
        }
    ]
    for page in pages:
        jpg_bytes = preprocess_for_llm(page, max_dim=1152)
        b64 = base64.b64encode(jpg_bytes).decode("ascii")
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})

    last_exc: Exception | None = None
    attempts_left = max(1, 1 + max_rate_limit_retries)
    json_retried = False
    while attempts_left > 0:
        attempts_left -= 1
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
            return sanitize_vendor_phone(reconcile_totals(result))
        except Exception as exc:
            last_exc = exc
            if _is_rate_limit_error(exc) and attempts_left > 0:
                sleeper(_extract_retry_after_seconds(exc, default_wait=12.0))
                continue
            if not json_retried and not _is_rate_limit_error(exc):
                json_retried = True
                sleeper(0.5)
                continue
            break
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
            amount=float(
                it.get("amount", 0.0)
                or (float(it.get("quantity", 1.0)) * float(it.get("unit_price", 0.0) or 0.0))
            ),
            confidence=0.65,
        )
        for it in parsed.get("items", [])
    ]

    total = round(parsed["total_paise"] / 100.0, 2) if parsed.get("total_paise") else None
    subtotal = round(parsed["subtotal_paise"] / 100.0, 2) if parsed.get("subtotal_paise") else None
    tax = round(parsed["tax_paise"] / 100.0, 2) if parsed.get("tax_paise") else None
    discount = round(parsed["discount_paise"] / 100.0, 2) if parsed.get("discount_paise") else 0.0
    round_off = parsed.get("round_off")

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
        round_off=round_off,
        total=total,
        field_confidence=conf,
        extractor_used="tesseract_fallback",
        model_used="tesseract+regex",
        latency_ms=round((time.perf_counter() - t0) * 1000.0, 1),
        page_count=page_count,
        raw_text=raw_text,
    )
    return sanitize_vendor_phone(reconcile_totals(result))


def _lookup_cache(
    db: Session,
    user_id: int,
    image_hash: str,
    extractor_mode: str,
) -> BillExtractionResult | None:
    row = db.scalar(
        select(ScanExtractionCache)
        .where(
            ScanExtractionCache.user_id == user_id,
            ScanExtractionCache.image_hash == image_hash,
            ScanExtractionCache.extractor_mode == extractor_mode,
        )
        .order_by(ScanExtractionCache.id.desc())
    )
    if not row:
        return None
    try:
        cached = BillExtractionResult.model_validate_json(row.result_json)
    except Exception:
        return None
    cached.cache_hit = True
    cached.latency_ms = 0.0
    cached.image_hash = image_hash
    return sanitize_vendor_phone(reconcile_totals(cached))


def _store_cache(
    db: Session,
    user_id: int,
    image_hash: str,
    extractor_mode: str,
    result: BillExtractionResult,
) -> None:
    entry = ScanExtractionCache(
        user_id=user_id,
        image_hash=image_hash,
        extractor_mode=extractor_mode,
        extractor_used=result.extractor_used,
        model_used=result.model_used,
        result_json=result.model_dump_json(),
    )
    db.add(entry)
    db.flush()


def extract_bill(
    file_bytes: bytes,
    *,
    default_tax_rate: float = 18.0,
    allow_cloud: bool = True,
    ocr_fn: Callable[[bytes], str] | None = None,
    allow_llm_in_tests: bool = False,
    db: Session | None = None,
    user_id: int | None = None,
    bypass_cache: bool = False,
    sleep_fn: Callable[[float], None] | None = None,
    max_rate_limit_retries: int = 1,
) -> BillExtractionResult:
    """Unified extractor: cache -> primary vision LLM -> secondary vision LLM -> Tesseract fallback."""
    image_hash = compute_image_hash(file_bytes)
    in_pytest = "PYTEST_CURRENT_TEST" in os.environ
    primary_model, secondary_model, _api_key = _get_vision_config()
    use_cloud = allow_cloud and is_vision_llm_configured() and (not in_pytest or allow_llm_in_tests)
    extractor_mode = "cloud" if use_cloud else "local"

    # 1. Image-hash cache lookup
    if db is not None and user_id is not None and not bypass_cache:
        cached = _lookup_cache(db, user_id, image_hash, extractor_mode)
        if cached is not None:
            return cached

    pages = load_document_pages(file_bytes, max_pages=5)

    # 2. Fallback chain: primary vision model -> optional secondary vision model -> Tesseract
    errors: list[str] = []
    if use_cloud:
        model_chain = [primary_model]
        if secondary_model and secondary_model != primary_model:
            model_chain.append(secondary_model)

        for m in model_chain:
            try:
                res = extract_bill_with_vision_llm(
                    pages,
                    default_tax_rate=default_tax_rate,
                    model=m,
                    sleep_fn=sleep_fn,
                    max_rate_limit_retries=max_rate_limit_retries,
                )
                res.image_hash = image_hash
                if db is not None and user_id is not None:
                    _store_cache(db, user_id, image_hash, extractor_mode, res)
                return res
            except Exception as exc:
                errors.append(str(exc))

        fallback_reason = "Cloud vision AI failed (" + " -> ".join(errors) + "). "
    elif not allow_cloud:
        fallback_reason = "Cloud extraction is disabled in Business Settings. "
    elif not is_vision_llm_configured():
        fallback_reason = "No cloud vision API key is configured. "
    else:
        fallback_reason = ""

    result = extract_bill_with_fallback(
        file_bytes,
        default_tax_rate=default_tax_rate,
        ocr_fn=ocr_fn,
        page_count=len(pages),
    )
    result.image_hash = image_hash
    if fallback_reason:
        result.warnings.insert(
            0,
            fallback_reason
            + "Using local Tesseract OCR fallback — accuracy may be reduced on photos, receipts, or handwriting.",
        )
    if db is not None and user_id is not None:
        _store_cache(db, user_id, image_hash, extractor_mode, result)
    return result
