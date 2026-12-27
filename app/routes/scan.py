import base64
import json
from datetime import date, timedelta
from io import BytesIO

from fastapi import APIRouter, Depends, File, Request, UploadFile
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import get_current_user, require_csrf
from app.database import get_db
from app.models import Customer, User
from app.routes.dashboard import render_app_page
from app.services.bill_extractor import extract_bill, is_vision_llm_configured
from app.services.categorizer import predict_category
from app.services.customer_matcher import match_customer
from app.services.invoice_service import generate_invoice_number
from app.services.ocr_service import extract_text_from_image, is_pdf_bytes, load_document_pages

router = APIRouter(prefix="/scan", tags=["scan"])


def _build_preview_data_uri(raw_bytes: bytes, content_type: str | None) -> str:
    """Return a browser-renderable data URI (renders page 1 of PDF as PNG preview)."""
    if is_pdf_bytes(raw_bytes):
        pages = load_document_pages(raw_bytes, max_pages=1)
        buf = BytesIO()
        pages[0].save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/png;base64,{b64}"
    mime = content_type or "image/png"
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    return f"data:{mime};base64,{b64}"


@router.get("", response_class=HTMLResponse)
def scan_page(request: Request, user: User = Depends(get_current_user)):
    return render_app_page(
        request,
        "scan.html",
        user,
        active_nav="scan",
        context={
            "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}, {"label": "Scan Bill"}],
            "parsed": None,
            "image_data_uri": None,
            "error": None,
            "customers_json": "[]",
            "lines_json": "[]",
            "invoice_number": "",
            "issue_date": date.today().isoformat(),
            "due_date": (date.today() + timedelta(days=15)).isoformat(),
            "cloud_enabled": bool(user.allow_cloud_extraction),
            "cloud_configured": is_vision_llm_configured(),
        },
    )


@router.post("", response_class=HTMLResponse, dependencies=[Depends(require_csrf)])
async def scan_upload(
    request: Request,
    bill_image: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    raw_bytes = await bill_image.read()
    customers = db.scalars(
        select(Customer).where(Customer.user_id == user.id).order_by(Customer.name.asc())
    ).all()
    customers_data = [
        {"id": c.id, "name": c.name, "gst_number": c.gst_number or "", "phone": c.phone or ""}
        for c in customers
    ]

    if not raw_bytes:
        return render_app_page(
            request,
            "scan.html",
            user,
            active_nav="scan",
            context={
                "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}, {"label": "Scan Bill"}],
                "parsed": None,
                "image_data_uri": None,
                "error": "Please choose or capture an image or PDF file before scanning.",
                "customers_json": json.dumps(customers_data),
                "lines_json": "[]",
                "invoice_number": "",
                "issue_date": date.today().isoformat(),
                "due_date": (date.today() + timedelta(days=15)).isoformat(),
                "cloud_enabled": bool(user.allow_cloud_extraction),
                "cloud_configured": is_vision_llm_configured(),
            },
            status_code=400,
        )

    image_data_uri = None
    error_msg = None
    parsed = None
    try:
        image_data_uri = _build_preview_data_uri(raw_bytes, bill_image.content_type)
        result = extract_bill(
            raw_bytes,
            default_tax_rate=user.default_tax_rate,
            allow_cloud=bool(user.allow_cloud_extraction),
            ocr_fn=extract_text_from_image,
        )
        parsed = result.to_legacy_dict()
        user.onboarding_done = True
        db.commit()
    except ValueError as exc:
        error_msg = str(exc)
        image_data_uri = None
    except RuntimeError as exc:
        # Tesseract missing: show clear instructions + still allow manual entry beside valid image
        error_msg = str(exc)
        parsed = {
            "vendor": "",
            "gstin": "",
            "phone": "",
            "address": "",
            "invoice_number": "",
            "issue_date": date.today().isoformat(),
            "due_date": "",
            "items": [],
            "subtotal": None,
            "tax": None,
            "discount": 0.0,
            "total": None,
            "total_paise": 0,
            "field_confidence": {},
            "totals_reconciled": False,
            "totals_mismatch_note": "",
            "extractor_used": "tesseract_fallback",
            "model_used": "tesseract+regex",
            "latency_ms": 0.0,
            "page_count": 1,
            "warnings": [],
            "raw_text": "",
        }

    inv_num = (parsed.get("invoice_number") if parsed else "") or generate_invoice_number(db, user.id)
    issue_d = (parsed.get("issue_date") if parsed else "") or date.today().isoformat()
    due_d = (parsed.get("due_date") if parsed else "") or ""
    if not due_d:
        try:
            due_d = (date.fromisoformat(issue_d) + timedelta(days=15)).isoformat()
        except ValueError:
            due_d = (date.today() + timedelta(days=15)).isoformat()

    lines = list(parsed.get("items") or []) if parsed else []
    for ln in lines:
        if not ln.get("category"):
            ln["category"] = predict_category(ln.get("description", ""))

    vendor_guess = parsed.get("vendor", "") if parsed else ""
    matched_cust, match_reason, match_score = match_customer(
        customers,
        party_name=vendor_guess,
        gstin=(parsed.get("gstin", "") if parsed else ""),
        phone=(parsed.get("phone", "") if parsed else ""),
    )

    return render_app_page(
        request,
        "scan.html",
        user,
        active_nav="scan",
        context={
            "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}, {"label": "Scan Bill"}],
            "parsed": parsed,
            "image_data_uri": image_data_uri,
            "error": error_msg,
            "customers_json": json.dumps(customers_data),
            "lines_json": json.dumps(lines),
            "invoice_number": inv_num,
            "issue_date": issue_d,
            "due_date": due_d,
            "vendor_guess": vendor_guess,
            "matched_customer_id": str(matched_cust.id) if matched_cust else "",
            "matched_customer_reason": match_reason,
            "matched_customer_score": int(round(match_score * 100)) if matched_cust else 0,
            "cloud_enabled": bool(user.allow_cloud_extraction),
            "cloud_configured": is_vision_llm_configured(),
        },
        status_code=400 if (error_msg and not parsed) else 200,
    )
