import base64
import json
from datetime import date, timedelta

from fastapi import APIRouter, Depends, File, Request, UploadFile
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import get_current_user, require_csrf
from app.database import get_db
from app.models import Customer, User
from app.routes.dashboard import render_app_page
from app.services.categorizer import predict_category
from app.services.customer_matcher import match_customer
from app.services.invoice_service import generate_invoice_number
from app.services.ocr_service import extract_text_from_image, parse_bill_text

router = APIRouter(prefix="/scan", tags=["scan"])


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
                "error": "Please choose or capture an image file before scanning.",
                "customers_json": json.dumps(customers_data),
                "lines_json": "[]",
                "invoice_number": "",
                "issue_date": date.today().isoformat(),
                "due_date": (date.today() + timedelta(days=15)).isoformat(),
            },
            status_code=400,
        )

    mime = bill_image.content_type or "image/png"
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    image_data_uri = f"data:{mime};base64,{b64}"

    error_msg = None
    parsed = None
    try:
        raw_text = extract_text_from_image(raw_bytes)
        parsed = parse_bill_text(raw_text, default_tax_rate=user.default_tax_rate)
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
            "invoice_number": "",
            "issue_date": date.today().isoformat(),
            "items": [],
            "total_paise": 0,
            "raw_text": "",
        }

    inv_num = (parsed.get("invoice_number") if parsed else "") or generate_invoice_number(db, user.id)
    issue_d = (parsed.get("issue_date") if parsed else "") or date.today().isoformat()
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
        },
        status_code=400 if (error_msg and not parsed) else 200,
    )
