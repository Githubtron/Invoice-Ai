"""Quick-add draft invoice from natural-language text (LLM via LiteLLM with Pydantic + offline regex fallback)."""

import json
import os
import re
import secrets
from datetime import date, timedelta
from typing import Literal, Optional

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import litellm
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Customer, Invoice, InvoiceItem, User, compute_slab_tax_paise
from app.services.activity_service import log_activity
from app.services.bill_extractor import _strip_json_response
from app.services.categorizer import predict_category
from app.services.customer_matcher import match_customer
from app.services.invoice_service import generate_invoice_number, parse_rupees_to_paise

_QUICK_ADD_SYSTEM_PROMPT = """You convert a short Indian business billing instruction into a strict JSON draft invoice object.
Return ONLY a single valid JSON object (no markdown outside JSON).

Schema:
{
  "customer_name": "Customer/party name",
  "line_items": [
    {
      "description": "Service or product description",
      "qty": 1.0,
      "rate": 15000.0,
      "gst_percent": 18.0,
      "amount": 15000.0
    }
  ],
  "issue_date": null,
  "due_days": 15,
  "discount": 0.0,
  "notes": "",
  "direction": "sales"
}

Rules:
- Monetary values must be plain numbers (no Rs, ₹, INR, or commas).
- If the prompt says "no GST" or "without GST", set gst_percent to 0.0.
- If a GST percentage is mentioned (e.g. "with 18% GST"), apply it to the line item(s).
- If qty is not specified, use 1.0 and set rate = amount.
- Always set direction to "sales" unless the text explicitly says it is a purchase/expense bill received.
"""


class QuickAddLineItem(BaseModel):
    description: str = ""
    qty: float = 1.0
    rate: float = 0.0
    gst_percent: float = 0.0
    amount: float = 0.0

    @field_validator("qty", "rate", "gst_percent", "amount", mode="before")
    @classmethod
    def _coerce_num(cls, v):
        if v is None or v == "":
            return 0.0
        if isinstance(v, str):
            v = v.replace(",", "").replace("₹", "").replace("Rs.", "").replace("Rs", "").strip()
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0


class QuickAddDraftSpec(BaseModel):
    customer_name: str = ""
    line_items: list[QuickAddLineItem] = Field(default_factory=list)
    issue_date: Optional[str] = None
    due_days: int = 15
    discount: float = 0.0
    notes: str = ""
    direction: Literal["sales", "purchase"] = "sales"
    extractor_used: Literal["llm", "regex_fallback"] = "regex_fallback"
    model_used: str = ""
    warnings: list[str] = Field(default_factory=list)

    @field_validator("customer_name", "notes", mode="before")
    @classmethod
    def _coerce_str(cls, v):
        return "" if v is None else str(v).strip()

    @field_validator("due_days", mode="before")
    @classmethod
    def _coerce_due_days(cls, v):
        try:
            return max(0, min(365, int(v)))
        except (TypeError, ValueError):
            return 15

    @field_validator("discount", mode="before")
    @classmethod
    def _coerce_disc(cls, v):
        try:
            return max(0.0, float(v or 0.0))
        except (TypeError, ValueError):
            return 0.0


def _get_text_llm_config() -> tuple[str, str]:
    if "PYTEST_CURRENT_TEST" not in os.environ:
        load_dotenv(override=True)
    model = os.getenv("LITELLM_MODEL", "").strip() or settings.litellm_model
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    return model, api_key


def _parse_amount(raw: str) -> float:
    cleaned = (raw or "").replace(",", "").replace("₹", "").replace("Rs.", "").replace("Rs", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def parse_quick_add_fallback(text: str, *, default_tax_rate: float = 18.0) -> QuickAddDraftSpec:
    """Deterministic offline parser for natural billing text."""
    raw = re.sub(r"\s+", " ", (text or "").strip())
    if not raw:
        raise ValueError("Please enter a short billing instruction.")

    working = raw

    # Detect GST clause
    gst_percent = 0.0
    no_gst = re.search(r"\b(?:no|without|0%?)\s*gst\b", working, re.IGNORECASE)
    gst_match = re.search(
        r"(?:(?:with|\+|plus|incl(?:uding)?|@)?\s*)(\d+(?:\.\d+)?)\s*%\s*gst\b",
        working,
        re.IGNORECASE,
    )
    if no_gst:
        gst_percent = 0.0
        working = working[: no_gst.start()] + " " + working[no_gst.end() :]
    elif gst_match:
        gst_percent = max(0.0, min(100.0, float(gst_match.group(1))))
        working = working[: gst_match.start()] + " " + working[gst_match.end() :]
    elif re.search(r"\b(?:with|\+|plus)\s*gst\b", working, re.IGNORECASE):
        gst_percent = float(default_tax_rate or 18.0)
        working = re.sub(r"\b(?:with|\+|plus)\s*gst\b", " ", working, flags=re.IGNORECASE)

    # Remove trailing "with" / "+" leftovers
    working = re.sub(r"\s+", " ", working).strip(" ,.;+")

    # Remove leading billing verbs
    direction: Literal["sales", "purchase"] = "sales"
    if re.search(r"\b(?:expense|purchase\s+bill\s+from|paid\s+to)\b", working, re.IGNORECASE):
        direction = "purchase"
    cleaned = re.sub(
        r"^(?:please\s+)?(?:bill|invoice|charge|create\s+(?:an?\s+)?invoice\s+for|send\s+(?:a\s+)?bill\s+to|add\s+(?:a\s+)?bill\s+for)\s+",
        "",
        working,
        flags=re.IGNORECASE,
    ).strip()

    # Main pattern: "<Customer> [Rs/₹] <Amount> for <Description>"
    m = re.match(
        r"^(?P<cust>.+?)\s+(?:rs\.?|inr|₹)?\s*(?P<amt>\d[\d,]*(?:\.\d{1,2})?)\s+(?:for|towards|on)\s+(?P<desc>.+)$",
        cleaned,
        re.IGNORECASE,
    )
    customer_name = ""
    amount = 0.0
    desc = ""
    if m:
        customer_name = m.group("cust").strip(" ,:-")
        amount = _parse_amount(m.group("amt"))
        desc = m.group("desc").strip(" ,.;")
    else:
        # Alternate pattern: "<Customer> for <Description> [Rs/₹] <Amount>"
        m2 = re.match(
            r"^(?P<cust>.+?)\s+(?:for|towards)\s+(?P<desc>.+?)\s+(?:at|@|for|rs\.?|inr|₹)?\s*(?P<amt>\d[\d,]*(?:\.\d{1,2})?)$",
            cleaned,
            re.IGNORECASE,
        )
        if m2:
            customer_name = m2.group("cust").strip(" ,:-")
            desc = m2.group("desc").strip(" ,.;")
            amount = _parse_amount(m2.group("amt"))

    if not customer_name or amount <= 0:
        raise ValueError(
            "Could not parse billing text. Try: \"Bill Mehta Tech 15000 for website maintenance with 18% GST\"."
        )

    # Check if description specifies "<qty> <item> @ <rate>" or "<qty> x <rate>"
    qty = 1.0
    rate = amount
    qm = re.match(
        r"^(?P<q>\d+(?:\.\d+)?)\s+(?P<item>.+?)\s*(?:@|at)\s*(?:rs\.?|₹)?\s*(?P<r>\d[\d,]*(?:\.\d{1,2})?)$",
        desc,
        re.IGNORECASE,
    )
    if qm:
        parsed_q = float(qm.group("q"))
        parsed_r = _parse_amount(qm.group("r"))
        if parsed_q > 0 and parsed_r > 0 and abs(parsed_q * parsed_r - amount) <= 1.0:
            qty = parsed_q
            rate = parsed_r
            desc = qm.group("item").strip()

    item_desc = desc[:1].upper() + desc[1:] if desc else "Services"
    return QuickAddDraftSpec(
        customer_name=customer_name,
        line_items=[
            QuickAddLineItem(
                description=item_desc,
                qty=qty,
                rate=rate,
                gst_percent=gst_percent,
                amount=round(qty * rate, 2),
            )
        ],
        due_days=15,
        direction=direction,
        extractor_used="regex_fallback",
        model_used="offline-regex",
    )


def parse_quick_add_text(
    text: str,
    *,
    default_tax_rate: float = 18.0,
    allow_llm_in_tests: bool = False,
) -> QuickAddDraftSpec:
    """Parse natural-language invoice prompt via LLM (strict Pydantic JSON) with offline regex fallback."""
    clean = (text or "").strip()
    if not clean:
        raise ValueError("Please enter a short billing instruction.")

    in_pytest = "PYTEST_CURRENT_TEST" in os.environ
    model, api_key = _get_text_llm_config()
    if api_key and (not in_pytest or allow_llm_in_tests):
        try:
            resp = litellm.completion(
                model=model,
                api_key=api_key,
                messages=[
                    {"role": "system", "content": _QUICK_ADD_SYSTEM_PROMPT},
                    {
                        "role": "user",
                        "content": (
                            f"Convert this billing instruction into JSON (default GST if unspecified "
                            f"and tax implied: {default_tax_rate}%):\n{clean}"
                        ),
                    },
                ],
                max_tokens=700,
                temperature=0.0,
                timeout=25,
            )
            raw_content = resp.choices[0].message.content or ""
            payload = json.loads(_strip_json_response(raw_content))
            spec = QuickAddDraftSpec.model_validate(payload)
            if spec.customer_name and spec.line_items:
                for it in spec.line_items:
                    if it.qty <= 0:
                        it.qty = 1.0
                    if it.rate <= 0 and it.amount > 0:
                        it.rate = round(it.amount / it.qty, 2)
                    if it.amount <= 0 and it.rate > 0:
                        it.amount = round(it.qty * it.rate, 2)
                spec.extractor_used = "llm"
                spec.model_used = model
                return spec
        except Exception as exc:
            fb = parse_quick_add_fallback(clean, default_tax_rate=default_tax_rate)
            fb.warnings.append(f"AI quick-add unavailable ({exc}); used offline parser.")
            return fb

    fb = parse_quick_add_fallback(clean, default_tax_rate=default_tax_rate)
    if not api_key:
        fb.warnings.append("No Groq API key configured; used offline parser.")
    return fb


def preview_draft_from_text(
    db: Session,
    user: User,
    text: str,
    *,
    allow_llm_in_tests: bool = False,
) -> dict:
    """Parse text and return a non-persisted preview dict for user confirmation before saving."""
    spec = parse_quick_add_text(
        text,
        default_tax_rate=user.default_tax_rate,
        allow_llm_in_tests=allow_llm_in_tests,
    )
    customers = db.scalars(
        select(Customer).where(Customer.user_id == user.id).order_by(Customer.name.asc())
    ).all()
    matched_cust, match_reason, match_score = match_customer(customers, party_name=spec.customer_name)

    issue_d = date.today()
    if spec.issue_date:
        try:
            issue_d = date.fromisoformat(spec.issue_date)
        except ValueError:
            issue_d = date.today()
    due_d = issue_d + timedelta(days=spec.due_days)

    lines: list[dict] = []
    subtotal_paise = 0
    slab_pairs: list[tuple[int, float]] = []
    for it in spec.line_items:
        desc = it.description.strip() or "Services"
        qty = max(0.01, float(it.qty))
        rate_paise = parse_rupees_to_paise(f"{it.rate:.2f}")
        tax_rate = max(0.0, min(100.0, float(it.gst_percent)))
        amt_paise = int(round(qty * rate_paise))
        subtotal_paise += amt_paise
        slab_pairs.append((amt_paise, tax_rate))
        lines.append(
            {
                "description": desc,
                "quantity": qty,
                "unit_price": f"{rate_paise / 100:.2f}",
                "tax_rate": tax_rate,
                "amount_paise": amt_paise,
                "category": predict_category(desc),
            }
        )
    tax_paise = compute_slab_tax_paise(slab_pairs)
    discount_paise = parse_rupees_to_paise(spec.discount)
    total_paise = max(0, subtotal_paise + tax_paise - discount_paise)

    return {
        "prompt_text": text.strip(),
        "spec": spec,
        "customers": customers,
        "matched_customer": matched_cust,
        "match_reason": match_reason,
        "match_score": int(round(match_score * 100)) if matched_cust else 0,
        "lines": lines,
        "issue_date": issue_d.isoformat(),
        "due_date": due_d.isoformat(),
        "subtotal_paise": subtotal_paise,
        "tax_paise": tax_paise,
        "discount_paise": discount_paise,
        "total_paise": total_paise,
    }


def create_draft_from_text(
    db: Session,
    user: User,
    text: str,
    *,
    allow_llm_in_tests: bool = False,
) -> tuple[Invoice, QuickAddDraftSpec, bool]:
    """Parse text and create a DRAFT invoice (matching or creating customer)."""
    spec = parse_quick_add_text(
        text,
        default_tax_rate=user.default_tax_rate,
        allow_llm_in_tests=allow_llm_in_tests,
    )

    customers = db.scalars(
        select(Customer).where(Customer.user_id == user.id).order_by(Customer.name.asc())
    ).all()
    matched_cust, _reason, _score = match_customer(customers, party_name=spec.customer_name)
    created_customer = False
    if matched_cust is None:
        matched_cust = Customer(
            user_id=user.id,
            name=spec.customer_name.strip(),
        )
        db.add(matched_cust)
        db.flush()
        created_customer = True

    issue_d = date.today()
    if spec.issue_date:
        try:
            issue_d = date.fromisoformat(spec.issue_date)
        except ValueError:
            issue_d = date.today()
    due_d = issue_d + timedelta(days=spec.due_days)

    inv = Invoice(
        user_id=user.id,
        customer_id=matched_cust.id,
        invoice_number=generate_invoice_number(db, user.id),
        issue_date=issue_d,
        due_date=due_d,
        discount_paise=parse_rupees_to_paise(spec.discount),
        notes=spec.notes or f'Created as draft from quick-add: "{text.strip()}"',
        share_token=secrets.token_urlsafe(16),
        is_draft=True,  # Always create as draft for confirmation
        direction=spec.direction,
    )
    for it in spec.line_items:
        desc = it.description.strip() or "Services"
        inv.items.append(
            InvoiceItem(
                description=desc,
                quantity=max(0.01, float(it.qty)),
                unit_price=parse_rupees_to_paise(f"{it.rate:.2f}"),
                tax_rate=max(0.0, min(100.0, float(it.gst_percent))),
                category=predict_category(desc),
            )
        )
    db.add(inv)
    db.flush()

    log_activity(
        db,
        user.id,
        "quick_add_created",
        f"Quick-add draft {inv.invoice_number} created for {matched_cust.name}",
        detail=f'From text: "{text.strip()[:120]}"',
        link_url=f"/invoices/{inv.id}",
    )
    db.commit()
    db.refresh(inv)
    return inv, spec, created_customer
