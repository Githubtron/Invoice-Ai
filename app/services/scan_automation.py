"""Phase 3 scan automation: direction detection, catalogue match, duplicate check, auto-draft creation, and undo."""

import re
import secrets
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
from typing import Callable, Optional

from PIL import Image
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.models import Customer, Invoice, InvoiceItem, Item, ScanRecord, User, compute_slab_tax_paise
from app.services.bill_extractor import BillExtractionResult, extract_bill, sanitize_vendor_phone
from app.services.categorizer import predict_category
from app.services.customer_matcher import (
    match_customer,
    name_similarity,
    normalize_gstin,
)
from app.services.invoice_service import (
    generate_invoice_number,
    parse_rupees_to_paise,
    parse_signed_round_off_to_paise,
)
from app.services.ocr_service import load_document_pages

MAX_STORED_IMAGE_BYTES = 300 * 1024  # 300 KB cap for DB-stored bill previews


def compress_bill_image_for_db(
    raw_bytes: bytes,
    *,
    max_bytes: int = MAX_STORED_IMAGE_BYTES,
    max_dim: int = 1600,
) -> tuple[bytes, str]:
    """Downscale and JPEG-compress a bill image (or PDF page 1) to fit within max_bytes."""
    pages = load_document_pages(raw_bytes, max_pages=1)
    img = pages[0].convert("RGB")
    w, h = img.size
    if max(w, h) > max_dim:
        scale = max_dim / float(max(w, h))
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)

    data = b""
    for _resize_round in range(8):
        for quality in (82, 72, 62, 52, 42, 34):
            buf = BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
            data = buf.getvalue()
            if len(data) <= max_bytes:
                return data, "image/jpeg"
        w, h = img.size
        if max(w, h) <= 240:
            break
        img = img.resize((max(1, int(w * 0.78)), max(1, int(h * 0.78))), Image.Resampling.LANCZOS)

    # Final ultra-compact pass if image had extreme high-frequency noise
    for quality in (26, 20, 14):
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        data = buf.getvalue()
        if len(data) <= max_bytes:
            return data, "image/jpeg"
    return data, "image/jpeg"


def detect_bill_direction(result: BillExtractionResult, user: User) -> tuple[str, str, str]:
    """Detect whether bill is 'sales' (issued by user) or 'purchase' (received from vendor).

    Returns (direction, counterparty_name, counterparty_gstin).
    """
    user_gstin = normalize_gstin(user.gst_number)
    seller_gstin = normalize_gstin(result.gstin)
    buyer_gstin = normalize_gstin(result.buyer_gstin)

    user_biz = (user.business_name or user.name or "").strip()
    seller_is_user = False
    if user_gstin and len(user_gstin) == 15 and seller_gstin == user_gstin:
        seller_is_user = True
    elif user_biz and result.party_name and name_similarity(result.party_name, user_biz) >= 0.82:
        # Ensure we don't confuse a buyer-side match
        if not (buyer_gstin and buyer_gstin == user_gstin):
            seller_is_user = True

    if seller_is_user:
        counterparty = result.buyer_name or result.party_name
        cp_gstin = result.buyer_gstin or ""
        return "sales", counterparty, cp_gstin

    return "purchase", result.party_name, result.gstin


def match_catalogue_item(catalogue_items: list[Item], description: str, threshold: float = 0.78) -> Optional[Item]:
    if not description or not catalogue_items:
        return None
    best: Optional[Item] = None
    best_score = 0.0
    for it in catalogue_items:
        s1 = name_similarity(description, it.name)
        s2 = name_similarity(description, it.description or "") if it.description else 0.0
        sc = max(s1, s2)
        if sc > best_score:
            best_score = sc
            best = it
    return best if (best is not None and best_score >= threshold) else None


def _norm_bill_num(val: str | None) -> str:
    if not val:
        return ""
    return re.sub(r"[^A-Z0-9]", "", val.upper())


def find_duplicate_invoice(
    db: Session,
    user_id: int,
    *,
    party_name: str,
    gstin: str,
    bill_number: str,
    total_paise: int,
    matched_customer_id: int | None = None,
) -> Optional[Invoice]:
    """Return existing invoice if same party + bill number + total (±₹1) already exists."""
    norm_num = _norm_bill_num(bill_number)
    if not norm_num or total_paise <= 0:
        return None

    existing_invoices = db.scalars(
        select(Invoice)
        .where(Invoice.user_id == user_id)
        .options(
            selectinload(Invoice.customer),
            selectinload(Invoice.items),
            selectinload(Invoice.scan_records),
        )
    ).all()

    target_gstin = normalize_gstin(gstin)
    for inv in existing_invoices:
        # 1. Total match (±₹1)
        if abs(inv.total_paise - total_paise) > 100:
            continue
        # 2. Bill/invoice number match (invoice_number or linked ScanRecord.extracted_bill_number)
        num_match = _norm_bill_num(inv.invoice_number) == norm_num or any(
            _norm_bill_num(sr.extracted_bill_number) == norm_num for sr in inv.scan_records
        )
        if not num_match:
            continue
        # 3. Party match
        party_match = False
        if matched_customer_id is not None and inv.customer_id == matched_customer_id:
            party_match = True
        elif inv.customer and target_gstin and len(target_gstin) == 15:
            if normalize_gstin(inv.customer.gst_number) == target_gstin:
                party_match = True
        elif inv.customer and party_name and name_similarity(party_name, inv.customer.name) >= 0.80:
            party_match = True

        if party_match:
            return inv
    return None


def compute_overall_confidence(result: BillExtractionResult) -> float:
    keys = ("party_name", "issue_date", "line_items", "total")
    vals = [float(result.field_confidence.get(k, 0.0)) for k in keys]
    if not vals:
        return 0.0
    return round(min(vals) * 0.5 + (sum(vals) / len(vals)) * 0.5, 3)


def compute_saved_invoice_total_paise(result: BillExtractionResult) -> tuple[int, int, int]:
    """Compute (subtotal_paise, tax_paise, total_paise) exactly as the saved Invoice/InvoiceItem rows will."""
    discount_paise = parse_rupees_to_paise(result.discount or 0.0)
    round_off_paise = (
        parse_signed_round_off_to_paise(result.round_off) if result.round_off is not None else 0
    )
    subtotal_paise = 0
    slab_pairs: list[tuple[int, float]] = []
    for it in result.line_items:
        qty = max(0.01, float(it.qty))
        unit_price_paise = parse_rupees_to_paise(f"{it.rate:.2f}")
        tax_rate = max(0.0, min(100.0, float(it.gst_percent)))
        amt_paise = int(round(qty * unit_price_paise))
        subtotal_paise += amt_paise
        slab_pairs.append((amt_paise, tax_rate))
    tax_paise = compute_slab_tax_paise(slab_pairs)
    total_paise = max(0, subtotal_paise + tax_paise - discount_paise + round_off_paise)
    return subtotal_paise, tax_paise, total_paise


def evaluate_auto_create(
    result: BillExtractionResult,
    *,
    threshold: float = 0.80,
    duplicate_invoice: Invoice | None = None,
    max_total_diff_paise: int = 0,
) -> tuple[bool, list[str], dict[str, bool]]:
    """Enforce strict safety rules for auto-creating a DRAFT invoice from a scan."""
    reasons: list[str] = []
    uncertain: dict[str, bool] = {
        "party_name": False,
        "bill_number": False,
        "issue_date": False,
        "line_items": False,
        "tax": False,
        "total": False,
    }

    if duplicate_invoice is not None:
        reasons.append(f"Possible duplicate of existing invoice {duplicate_invoice.invoice_number}.")

    if result.round_off is not None and abs(result.round_off) > 1.0 + 1e-6:
        ro_msg = f"Printed round-off (₹{result.round_off:+.2f}) exceeds the ±₹1.00 limit."
        reasons.append(ro_msg)
        uncertain["total"] = True

    if not result.totals_reconciled:
        note = result.totals_mismatch_note or "Totals do not reconcile."
        if note not in reasons:
            reasons.append(note)
        if "tax mismatch" in note.lower():
            uncertain["tax"] = True
        else:
            uncertain["total"] = True
            uncertain["line_items"] = True

    fc = result.field_confidence
    if not result.party_name.strip() or fc.get("party_name", 0.0) < threshold:
        reasons.append(f"Party name confidence below threshold ({fc.get('party_name', 0.0):.0%} < {threshold:.0%}).")
        uncertain["party_name"] = True

    date_valid = False
    if result.issue_date:
        try:
            date.fromisoformat(result.issue_date)
            date_valid = True
        except ValueError:
            date_valid = False
    if not date_valid or fc.get("issue_date", 0.0) < threshold:
        reasons.append(f"Issue date missing or confidence below threshold ({fc.get('issue_date', 0.0):.0%} < {threshold:.0%}).")
        uncertain["issue_date"] = True

    if result.total is None or result.total <= 0 or fc.get("total", 0.0) < threshold:
        reasons.append(f"Grand total missing or confidence below threshold ({fc.get('total', 0.0):.0%} < {threshold:.0%}).")
        uncertain["total"] = True

    if not result.line_items:
        reasons.append("No line items extracted.")
        uncertain["line_items"] = True
    else:
        li_conf = fc.get("line_items", 0.0)
        min_item_conf = min(it.confidence for it in result.line_items)
        if li_conf < threshold or min_item_conf < threshold:
            reasons.append(
                f"Line-item confidence below threshold (min {min(li_conf, min_item_conf):.0%} < {threshold:.0%})."
            )
            uncertain["line_items"] = True

    if result.bill_number and fc.get("bill_number", 1.0) < threshold:
        uncertain["bill_number"] = True

    if result.line_items:
        _sub_p, saved_tax_paise, saved_total_paise = compute_saved_invoice_total_paise(result)
        if result.tax is not None:
            printed_tax_paise = int(round(result.tax * 100))
            if printed_tax_paise != saved_tax_paise:
                uncertain["tax"] = True
                tax_msg = (
                    f"Tax mismatch: printed tax (₹{result.tax:,.2f}) differs from "
                    f"sum of line taxes (₹{saved_tax_paise / 100:,.2f})."
                )
                if not any("tax mismatch" in r.lower() for r in reasons):
                    reasons.append(tax_msg)
        if result.total is not None and result.total > 0:
            scanned_total_paise = int(round(result.total * 100))
            if abs(saved_total_paise - scanned_total_paise) > max_total_diff_paise:
                reasons.append(
                    f"Saved invoice total (₹{saved_total_paise / 100:,.2f}) differs from "
                    f"scanned total (₹{scanned_total_paise / 100:,.2f})."
                )
                uncertain["total"] = True
                uncertain["line_items"] = True

    return (len(reasons) == 0), reasons, uncertain


def process_scanned_bill(
    db: Session,
    user: User,
    *,
    raw_bytes: bytes,
    filename: str,
    content_type: str | None = None,
    ocr_fn: Callable[[bytes], str] | None = None,
    allow_llm_in_tests: bool = False,
    bypass_cache: bool = False,
    sleep_fn: Callable[[float], None] | None = None,
    max_rate_limit_retries: int = 1,
) -> dict:
    """Extract, match, duplicate-check, and either auto-create a DRAFT invoice or return review state."""
    result = extract_bill(
        raw_bytes,
        default_tax_rate=user.default_tax_rate,
        allow_cloud=bool(user.allow_cloud_extraction),
        ocr_fn=ocr_fn,
        allow_llm_in_tests=allow_llm_in_tests,
        db=db,
        user_id=user.id,
        bypass_cache=bypass_cache,
        sleep_fn=sleep_fn,
        max_rate_limit_retries=max_rate_limit_retries,
    )

    result = sanitize_vendor_phone(result)
    direction, cp_name, cp_gstin = detect_bill_direction(result, user)
    result.direction = direction  # type: ignore[assignment]
    if cp_name and not result.party_name:
        result.party_name = cp_name

    image_data, stored_content_type = compress_bill_image_for_db(raw_bytes)

    customers = db.scalars(
        select(Customer).where(Customer.user_id == user.id).order_by(Customer.name.asc())
    ).all()
    catalogue_items = db.scalars(
        select(Item).where(Item.user_id == user.id).order_by(Item.name.asc())
    ).all()

    matched_cust, match_reason, match_score = match_customer(
        customers,
        party_name=cp_name or result.party_name,
        gstin=cp_gstin or result.gstin,
        phone=result.phone if direction == "purchase" else result.buyer_phone,
    )

    # Enrich line items with catalogue match + ML category
    enriched_lines: list[dict] = []
    for it in result.line_items:
        cat_item = match_catalogue_item(catalogue_items, it.description)
        category = predict_category(it.description)
        enriched_lines.append(
            {
                "description": it.description,
                "quantity": it.qty,
                "unit_price": f"{it.rate:.2f}",
                "tax_rate": it.gst_percent,
                "amount": round(it.amount, 2),
                "confidence": it.confidence,
                "category": category,
                "matched_catalogue_id": cat_item.id if cat_item else None,
                "matched_catalogue_name": cat_item.name if cat_item else "",
            }
        )

    total_paise = int(round((result.total or 0.0) * 100))
    dup_inv = find_duplicate_invoice(
        db,
        user.id,
        party_name=cp_name or result.party_name,
        gstin=cp_gstin or result.gstin,
        bill_number=result.bill_number,
        total_paise=total_paise,
        matched_customer_id=matched_cust.id if matched_cust else None,
    )

    threshold = float(user.scan_confidence_threshold or 0.80)
    can_auto, blocking_reasons, uncertain_fields = evaluate_auto_create(
        result, threshold=threshold, duplicate_invoice=dup_inv
    )
    overall_conf = compute_overall_confidence(result)

    scan_record = ScanRecord(
        user_id=user.id,
        invoice_id=None,
        image_hash=result.image_hash,
        original_filename=filename or "bill.jpg",
        stored_path="",
        image_data=image_data,
        image_size_bytes=len(image_data),
        content_type=stored_content_type,
        direction=direction,
        extractor_used=result.extractor_used,
        model_used=result.model_used,
        cache_hit=result.cache_hit,
        overall_confidence=overall_conf,
        latency_ms=result.latency_ms,
        totals_reconciled=result.totals_reconciled,
        extracted_bill_number=result.bill_number or None,
        extracted_total_paise=total_paise,
        extraction_json=result.model_dump_json(),
        status="needs_review",
    )
    db.add(scan_record)
    user.onboarding_done = True
    db.flush()

    if can_auto:
        auto_cust_id: Optional[int] = None
        if matched_cust is None:
            new_cust = Customer(
                user_id=user.id,
                name=(cp_name or result.party_name).strip(),
                phone=(result.phone.strip() or None) if direction == "purchase" else (result.buyer_phone.strip() or None),
                address=(result.address.strip() or None) if direction == "purchase" else None,
                gst_number=(cp_gstin or result.gstin).strip().upper() or None,
            )
            db.add(new_cust)
            db.flush()
            matched_cust = new_cust
            auto_cust_id = new_cust.id

        # Use extracted bill number if unique; otherwise generate a unique INV-... number
        cand_num = (result.bill_number or "").strip()
        if cand_num:
            exists = db.scalar(select(Invoice.id).where(Invoice.invoice_number == cand_num))
            inv_num = generate_invoice_number(db, user.id) if exists else cand_num
        else:
            inv_num = generate_invoice_number(db, user.id)

        issue_d = date.fromisoformat(result.issue_date) if result.issue_date else date.today()
        if result.due_date:
            try:
                due_d = date.fromisoformat(result.due_date)
            except ValueError:
                due_d = issue_d + timedelta(days=15)
        else:
            due_d = issue_d + timedelta(days=15)

        # SAFETY RULE: ALWAYS SAVE AS DRAFT, NEVER UNPAID OR SENT
        inv = Invoice(
            user_id=user.id,
            customer_id=matched_cust.id,
            invoice_number=inv_num,
            issue_date=issue_d,
            due_date=due_d,
            discount_paise=parse_rupees_to_paise(result.discount or 0.0),
            round_off_paise=(
                parse_signed_round_off_to_paise(result.round_off) if result.round_off is not None else 0
            ),
            notes=(
                f"Auto-created from scan ({filename}). "
                f"Direction: {'Sales (Issued)' if direction == 'sales' else 'Purchase (Received)'}. "
                f"Original bill #: {result.bill_number or 'N/A'}."
            ),
            share_token=secrets.token_urlsafe(16),
            is_draft=True,
            direction=direction,
            created_from_scan=True,
            auto_created=True,
        )
        for ln in enriched_lines:
            inv.items.append(
                InvoiceItem(
                    description=ln["description"],
                    quantity=max(0.01, float(ln["quantity"])),
                    unit_price=parse_rupees_to_paise(ln["unit_price"]),
                    tax_rate=max(0.0, min(100.0, float(ln["tax_rate"]))),
                    category=ln["category"],
                )
            )
        db.add(inv)
        db.flush()

        scan_record.invoice_id = inv.id
        scan_record.status = "auto_created"
        scan_record.auto_created_customer_id = auto_cust_id
        from app.services.activity_service import log_activity

        log_activity(
            db,
            user.id,
            "scan_auto_created",
            f"Auto-created draft {inv.invoice_number} for {matched_cust.name}",
            detail=f"From scan {filename}",
            link_url=f"/invoices/{inv.id}",
        )
        db.commit()

        return {
            "outcome": "auto_created",
            "invoice": inv,
            "scan_record": scan_record,
            "result": result,
            "enriched_lines": enriched_lines,
            "matched_customer": matched_cust,
            "match_reason": match_reason or "auto_created",
            "match_score": match_score,
            "blocking_reasons": [],
            "uncertain_fields": {},
            "duplicate_invoice": None,
        }

    scan_record.status = "needs_review"
    db.commit()
    return {
        "outcome": "needs_review",
        "invoice": None,
        "scan_record": scan_record,
        "result": result,
        "enriched_lines": enriched_lines,
        "matched_customer": matched_cust,
        "match_reason": match_reason,
        "match_score": match_score,
        "blocking_reasons": blocking_reasons,
        "uncertain_fields": uncertain_fields,
        "duplicate_invoice": dup_inv,
    }


def undo_auto_created_scan(db: Session, user: User, scan_record_id: int) -> tuple[bool, str]:
    """Delete an auto-created draft invoice (and orphan auto-created customer) and mark scan undone."""
    sr = db.scalar(
        select(ScanRecord).where(ScanRecord.id == scan_record_id, ScanRecord.user_id == user.id)
    )
    if not sr:
        return False, "Scan record not found."
    if not sr.invoice_id:
        return False, "No invoice is linked to this scan."

    inv = db.scalar(
        select(Invoice)
        .where(Invoice.id == sr.invoice_id, Invoice.user_id == user.id)
        .options(selectinload(Invoice.payment_orders))
    )
    if not inv:
        sr.invoice_id = None
        sr.status = "undone"
        db.commit()
        return True, "Scan link cleared."
    if not inv.is_draft or inv.captured_paise > 0:
        return False, "Cannot undo a finalized or paid invoice."

    inv_num = inv.invoice_number
    auto_cust_id = sr.auto_created_customer_id
    sr.invoice_id = None
    sr.status = "undone"
    db.delete(inv)
    db.flush()

    if auto_cust_id:
        remaining = (
            db.scalar(select(func.count(Invoice.id)).where(Invoice.customer_id == auto_cust_id)) or 0
        )
        if remaining == 0:
            cust = db.scalar(
                select(Customer).where(Customer.id == auto_cust_id, Customer.user_id == user.id)
            )
            if cust:
                db.delete(cust)

    db.commit()
    return True, f"Undid auto-created draft invoice {inv_num}."
