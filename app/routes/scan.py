import base64
import json
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path

from fastapi import APIRouter, Depends, File, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import add_flash, get_current_user, require_csrf
from app.database import get_db
from app.models import Customer, Item, ScanRecord, User
from app.routes.dashboard import render_app_page
from app.services.bill_extractor import BillExtractionResult, is_vision_llm_configured
from app.services.categorizer import predict_category
from app.services.customer_matcher import match_customer
from app.services.invoice_service import generate_invoice_number
from app.services.ocr_service import extract_text_from_image, is_pdf_bytes, load_document_pages
from app.services.scan_automation import (
    detect_bill_direction,
    evaluate_auto_create,
    find_duplicate_invoice,
    match_catalogue_item,
    process_scanned_bill,
    undo_auto_created_scan,
)
from app.services.scan_queue import create_batch_job, get_batch_job, start_batch_job_async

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


def _base_scan_context(user: User, customers_data: list[dict] | None = None) -> dict:
    return {
        "breadcrumbs": [{"label": "Dashboard", "href": "/dashboard"}, {"label": "Scan Bill"}],
        "parsed": None,
        "image_data_uri": None,
        "error": None,
        "customers_json": json.dumps(customers_data or []),
        "lines_json": "[]",
        "invoice_number": "",
        "issue_date": date.today().isoformat(),
        "due_date": (date.today() + timedelta(days=15)).isoformat(),
        "vendor_guess": "",
        "direction": "purchase",
        "scan_record_id": "",
        "matched_customer_id": "",
        "matched_customer_reason": "",
        "matched_customer_score": 0,
        "blocking_reasons": [],
        "uncertain_fields": {},
        "duplicate_invoice": None,
        "batch_job": None,
        "cloud_enabled": bool(user.allow_cloud_extraction),
        "cloud_configured": is_vision_llm_configured(),
        "confidence_threshold": float(user.scan_confidence_threshold or 0.80),
    }


@router.get("", response_class=HTMLResponse)
def scan_page(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    recent_scans = db.scalars(
        select(ScanRecord)
        .where(ScanRecord.user_id == user.id)
        .order_by(ScanRecord.created_at.desc())
        .limit(8)
    ).all()
    ctx = _base_scan_context(user)
    ctx["recent_scans"] = recent_scans
    return render_app_page(request, "scan.html", user, active_nav="scan", context=ctx)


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
        ctx = _base_scan_context(user, customers_data)
        ctx["error"] = "Please choose or capture an image or PDF file before scanning."
        return render_app_page(request, "scan.html", user, active_nav="scan", context=ctx, status_code=400)

    image_data_uri = None
    error_msg = None
    parsed = None
    out = None
    try:
        image_data_uri = _build_preview_data_uri(raw_bytes, bill_image.content_type)
        out = process_scanned_bill(
            db,
            user,
            raw_bytes=raw_bytes,
            filename=bill_image.filename or "bill.jpg",
            content_type=bill_image.content_type,
            ocr_fn=extract_text_from_image,
        )
        if out["outcome"] == "auto_created":
            inv = out["invoice"]
            sr = out["scan_record"]
            cache_note = " (cached)" if sr.cache_hit else ""
            resp = RedirectResponse(url=f"/invoices/{inv.id}", status_code=303)
            add_flash(
                resp,
                f"Auto-created draft invoice {inv.invoice_number} from scan{cache_note}. Review before finalizing.",
                "success",
            )
            return resp
        parsed = out["result"].to_legacy_dict()
        lines = out["enriched_lines"]
    except ValueError as exc:
        error_msg = str(exc)
        image_data_uri = None
        lines = []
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
            "round_off": None,
            "total": None,
            "total_paise": 0,
            "field_confidence": {},
            "totals_reconciled": False,
            "totals_mismatch_note": "",
            "direction": "purchase",
            "extractor_used": "tesseract_fallback",
            "model_used": "tesseract+regex",
            "cache_hit": False,
            "latency_ms": 0.0,
            "page_count": 1,
            "warnings": [],
            "raw_text": "",
        }
        lines = []

    inv_num = (parsed.get("invoice_number") if parsed else "") or generate_invoice_number(db, user.id)
    issue_d = (parsed.get("issue_date") if parsed else "") or date.today().isoformat()
    due_d = (parsed.get("due_date") if parsed else "") or ""
    if not due_d:
        try:
            due_d = (date.fromisoformat(issue_d) + timedelta(days=15)).isoformat()
        except ValueError:
            due_d = (date.today() + timedelta(days=15)).isoformat()

    vendor_guess = parsed.get("vendor", "") if parsed else ""
    if out:
        matched_cust = out["matched_customer"]
        match_reason = out["match_reason"]
        match_score = out["match_score"]
        sr_id = str(out["scan_record"].id)
        direction = out["scan_record"].direction
        blocking_reasons = out["blocking_reasons"]
        uncertain_fields = out["uncertain_fields"]
        duplicate_invoice = out["duplicate_invoice"]
    else:
        matched_cust, match_reason, match_score = match_customer(customers, party_name=vendor_guess)
        sr_id = ""
        direction = "purchase"
        blocking_reasons = []
        uncertain_fields = {}
        duplicate_invoice = None

    ctx = _base_scan_context(user, customers_data)
    ctx.update(
        {
            "parsed": parsed,
            "image_data_uri": image_data_uri,
            "error": error_msg,
            "lines_json": json.dumps(lines),
            "invoice_number": inv_num,
            "issue_date": issue_d,
            "due_date": due_d,
            "vendor_guess": vendor_guess,
            "direction": direction,
            "scan_record_id": sr_id,
            "matched_customer_id": str(matched_cust.id) if matched_cust else "",
            "matched_customer_reason": match_reason,
            "matched_customer_score": int(round(match_score * 100)) if matched_cust else 0,
            "blocking_reasons": blocking_reasons,
            "uncertain_fields": uncertain_fields,
            "duplicate_invoice": duplicate_invoice,
        }
    )
    return render_app_page(
        request,
        "scan.html",
        user,
        active_nav="scan",
        context=ctx,
        status_code=400 if (error_msg and not parsed) else 200,
    )


@router.get("/review/{scan_record_id}", response_class=HTMLResponse)
def scan_review_record(
    request: Request,
    scan_record_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    sr = db.scalar(
        select(ScanRecord).where(ScanRecord.id == scan_record_id, ScanRecord.user_id == user.id)
    )
    if not sr:
        return request.app.state.templates.TemplateResponse(request=request, name="errors/404.html", status_code=404)

    try:
        result = BillExtractionResult.model_validate_json(sr.extraction_json)
    except Exception:
        result = BillExtractionResult(extractor_used="tesseract_fallback", model_used=sr.model_used)

    customers = db.scalars(
        select(Customer).where(Customer.user_id == user.id).order_by(Customer.name.asc())
    ).all()
    catalogue_items = db.scalars(
        select(Item).where(Item.user_id == user.id).order_by(Item.name.asc())
    ).all()
    customers_data = [
        {"id": c.id, "name": c.name, "gst_number": c.gst_number or "", "phone": c.phone or ""}
        for c in customers
    ]

    direction, cp_name, cp_gstin = detect_bill_direction(result, user)
    matched_cust, match_reason, match_score = match_customer(
        customers,
        party_name=cp_name or result.party_name,
        gstin=cp_gstin or result.gstin,
        phone=result.phone if direction == "purchase" else "",
    )
    dup_inv = find_duplicate_invoice(
        db,
        user.id,
        party_name=cp_name or result.party_name,
        gstin=cp_gstin or result.gstin,
        bill_number=result.bill_number,
        total_paise=int(round((result.total or 0.0) * 100)),
        matched_customer_id=matched_cust.id if matched_cust else None,
    )
    _can_auto, blocking_reasons, uncertain_fields = evaluate_auto_create(
        result, threshold=float(user.scan_confidence_threshold or 0.80), duplicate_invoice=dup_inv
    )

    lines = []
    for it in result.line_items:
        cat_item = match_catalogue_item(catalogue_items, it.description)
        lines.append(
            {
                "description": it.description,
                "quantity": it.qty,
                "unit_price": f"{it.rate:.2f}",
                "tax_rate": it.gst_percent,
                "amount": round(it.amount, 2),
                "confidence": it.confidence,
                "category": predict_category(it.description),
                "matched_catalogue_id": cat_item.id if cat_item else None,
                "matched_catalogue_name": cat_item.name if cat_item else "",
            }
        )

    image_data_uri = None
    if sr.image_data:
        image_data_uri = _build_preview_data_uri(sr.image_data, sr.content_type)
    elif sr.stored_path:
        src_path = Path(sr.stored_path)
        if src_path.is_file():
            image_data_uri = _build_preview_data_uri(src_path.read_bytes(), sr.content_type)

    parsed = result.to_legacy_dict()
    inv_num = parsed.get("invoice_number") or generate_invoice_number(db, user.id)
    issue_d = parsed.get("issue_date") or date.today().isoformat()
    due_d = parsed.get("due_date") or ""
    if not due_d:
        try:
            due_d = (date.fromisoformat(issue_d) + timedelta(days=15)).isoformat()
        except ValueError:
            due_d = (date.today() + timedelta(days=15)).isoformat()

    ctx = _base_scan_context(user, customers_data)
    ctx.update(
        {
            "parsed": parsed,
            "image_data_uri": image_data_uri,
            "lines_json": json.dumps(lines),
            "invoice_number": inv_num,
            "issue_date": issue_d,
            "due_date": due_d,
            "vendor_guess": parsed.get("vendor", ""),
            "direction": sr.direction or direction,
            "scan_record_id": str(sr.id),
            "matched_customer_id": str(matched_cust.id) if matched_cust else "",
            "matched_customer_reason": match_reason,
            "matched_customer_score": int(round(match_score * 100)) if matched_cust else 0,
            "blocking_reasons": blocking_reasons,
            "uncertain_fields": uncertain_fields,
            "duplicate_invoice": dup_inv,
        }
    )
    return render_app_page(request, "scan.html", user, active_nav="scan", context=ctx)


@router.get("/records/{scan_record_id}/source")
def scan_source_file(
    scan_record_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    sr = db.scalar(
        select(ScanRecord).where(ScanRecord.id == scan_record_id, ScanRecord.user_id == user.id)
    )
    if not sr:
        return HTMLResponse("Source bill not found.", status_code=404)
    if sr.image_data:
        return Response(
            content=sr.image_data,
            media_type=sr.content_type or "image/jpeg",
            headers={
                "Cache-Control": "private, max-age=3600",
                "Content-Disposition": f'inline; filename="scan_{sr.id}.jpg"',
            },
        )
    if sr.stored_path:
        path = Path(sr.stored_path)
        if path.is_file():
            return FileResponse(path=str(path), media_type=sr.content_type or "application/octet-stream")
    return HTMLResponse("Source bill image is not available.", status_code=404)


@router.post("/records/{scan_record_id}/undo", dependencies=[Depends(require_csrf)])
def scan_undo(
    scan_record_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ok, msg = undo_auto_created_scan(db, user, scan_record_id)
    resp = RedirectResponse(url="/scan", status_code=303)
    add_flash(resp, msg, "success" if ok else "warning")
    return resp


@router.post("/batch", response_class=HTMLResponse, dependencies=[Depends(require_csrf)])
async def scan_batch_upload(
    request: Request,
    bill_files: list[UploadFile] = File(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    staged: list[tuple[str, str, bytes]] = []
    for f in bill_files:
        data = await f.read()
        staged.append((f.filename or "bill.jpg", f.content_type or "image/jpeg", data))

    ctx = _base_scan_context(user)
    if not staged:
        ctx["error"] = "Please select one or more bill photos or PDFs to upload."
        return render_app_page(request, "scan.html", user, active_nav="scan", context=ctx, status_code=400)

    job = create_batch_job(user.id, staged)
    start_batch_job_async(job.job_id)
    ctx["batch_job"] = job
    return render_app_page(request, "scan.html", user, active_nav="scan", context=ctx)


@router.get("/batch/{job_id}/status", response_class=HTMLResponse)
def scan_batch_status(
    request: Request,
    job_id: str,
    user: User = Depends(get_current_user),
):
    job = get_batch_job(user.id, job_id)
    if not job:
        return HTMLResponse("<p class='form-hint'>Batch job not found or expired.</p>", status_code=404)
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="partials/batch_status.html",
        context={"job": job},
    )
