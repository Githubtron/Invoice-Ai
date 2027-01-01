"""Phase 3 tests: strict subtotal reconciliation, auto-create safety gate, undo, duplicate detection,
direction detection, image-hash caching, 3-step fallback chain, and batch queue with 429 backoff."""

import io
import json
import re
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from sqlalchemy import select

from app import create_app
from app.database import Base, SessionLocal, engine
from app.models import Customer, Invoice, Item, ScanExtractionCache, ScanRecord, User
from app.services.bill_extractor import (
    BillExtractionResult,
    ExtractedLineItem,
    extract_bill,
    reconcile_totals,
    sanitize_vendor_phone,
)
from app.services.invoice_service import parse_signed_round_off_to_paise
from app.services.scan_automation import (
    compute_saved_invoice_total_paise,
    detect_bill_direction,
    evaluate_auto_create,
    find_duplicate_invoice,
    process_scanned_bill,
    undo_auto_created_scan,
)
from app.services.scan_queue import create_batch_job, process_batch_job


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m
    return m.group(1)


def _make_bill_png(label: str = "DEMO BILL") -> bytes:
    img = Image.new("RGB", (600, 300), color="white")
    ImageDraw.Draw(img).text((20, 20), f"{label}\nItem 100.00", fill="black")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _reset_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def _mock_llm_response(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))]
    )


def _good_payload(party="Sharma Kirana Store", bill_no="SK-301", total=1180.0, subtotal=1000.0, tax=180.0, buyer="", buyer_gstin=""):
    return {
        "party_name": party,
        "gstin": "27AABCS1429B1Z5",
        "phone": "9845012345",
        "address": "MG Road, Bengaluru",
        "buyer_name": buyer,
        "buyer_gstin": buyer_gstin,
        "bill_number": bill_no,
        "issue_date": "2026-11-14",
        "due_date": "2026-11-29",
        "line_items": [
            {
                "description": "Basmati Rice 5kg",
                "qty": 2.0,
                "rate": 500.0,
                "gst_percent": 18.0,
                "amount": 1000.0,
                "confidence": 0.95,
            }
        ],
        "subtotal": subtotal,
        "tax": tax,
        "discount": 0.0,
        "total": total,
        "field_confidence": {
            "party_name": 0.96,
            "gstin": 0.95,
            "phone": 0.92,
            "address": 0.90,
            "bill_number": 0.94,
            "issue_date": 0.95,
            "due_date": 0.90,
            "line_items": 0.95,
            "total": 0.97,
        },
    }


def test_reconciliation_rejects_missing_item_against_printed_subtotal():
    # Missing item: items sum to 400, printed subtotal is 600, tax is 30, total is 630
    missing_item = BillExtractionResult(
        party_name="Annapurna Cafe",
        line_items=[
            ExtractedLineItem(description="Masala Dosa", qty=2, rate=90, gst_percent=5, amount=180),
            ExtractedLineItem(description="Veg Puff", qty=5, rate=44, gst_percent=5, amount=220),
        ],
        subtotal=600.0,
        tax=30.0,
        discount=0.0,
        total=630.0,
        field_confidence={"line_items": 0.95, "total": 0.95},
    )
    res = reconcile_totals(missing_item)
    assert res.totals_reconciled is False
    assert "Subtotal mismatch" in res.totals_mismatch_note
    assert res.field_confidence["line_items"] <= 0.40

    # Per-line math mismatch (qty * rate != amount)
    bad_line = BillExtractionResult(
        party_name="Test",
        line_items=[
            ExtractedLineItem(description="Widget", qty=2, rate=100, gst_percent=18, amount=250),
        ],
        subtotal=250.0,
        tax=45.0,
        total=295.0,
        field_confidence={"line_items": 0.95, "total": 0.95},
    )
    res2 = reconcile_totals(bad_line)
    assert res2.totals_reconciled is False
    assert "Line-item math mismatch" in res2.totals_mismatch_note

    # Valid printed subtotal + tax - discount == total
    valid = BillExtractionResult(
        party_name="Valid Store",
        line_items=[
            ExtractedLineItem(description="Rice", qty=2, rate=500, gst_percent=18, amount=1000),
        ],
        subtotal=1000.0,
        tax=180.0,
        discount=30.0,
        total=1150.0,
        field_confidence={"line_items": 0.95, "total": 0.95},
    )
    assert reconcile_totals(valid).totals_reconciled is True


def test_auto_create_safety_gate_blocks_low_conf_and_mismatch():
    high_ok = reconcile_totals(BillExtractionResult.model_validate(_good_payload()))
    ok, reasons, _unc = evaluate_auto_create(high_ok, threshold=0.80)
    assert ok is True and reasons == []

    low_conf_payload = _good_payload()
    low_conf_payload["field_confidence"]["party_name"] = 0.60
    low_res = reconcile_totals(BillExtractionResult.model_validate(low_conf_payload))
    ok2, reasons2, unc2 = evaluate_auto_create(low_res, threshold=0.80)
    assert ok2 is False
    assert unc2["party_name"] is True
    assert any("Party name" in r for r in reasons2)

    mismatch_payload = _good_payload(total=1500.0)
    mm_res = reconcile_totals(BillExtractionResult.model_validate(mismatch_payload))
    ok3, _reasons3, unc3 = evaluate_auto_create(mm_res, threshold=0.80)
    assert ok3 is False
    assert unc3["total"] is True and unc3["line_items"] is True


def test_auto_create_end_to_end_draft_only_source_link_and_undo(monkeypatch):
    _reset_db()
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setattr(
        "app.services.bill_extractor.litellm.completion",
        lambda **_kw: _mock_llm_response(_good_payload()),
    )

    with SessionLocal() as db:
        user = User(name="Owner", email="auto@example.com", password_hash="x", business_name="My Shop")
        db.add(user)
        db.commit()
        db.refresh(user)

        raw = _make_bill_png("AUTO_OK")
        out = process_scanned_bill(
            db,
            user,
            raw_bytes=raw,
            filename="sharma_bill.png",
            content_type="image/png",
            allow_llm_in_tests=True,
        )
        assert out["outcome"] == "auto_created"
        inv = out["invoice"]
        sr = out["scan_record"]
        # Safety rule: ALWAYS draft!
        assert inv.is_draft is True
        assert inv.status == "draft"
        assert inv.auto_created is True
        assert inv.created_from_scan is True
        assert inv.direction == "purchase"
        assert sr.stored_path == ""
        assert sr.image_data is not None
        assert 0 < len(sr.image_data) <= 300 * 1024
        assert sr.image_size_bytes == len(sr.image_data)
        assert sr.auto_created_customer_id is not None

        # Undo deletes draft invoice & orphaned auto-created customer
        ok, msg = undo_auto_created_scan(db, user, sr.id)
        assert ok is True and "Undid" in msg
        assert db.get(Invoice, inv.id) is None
        assert db.get(Customer, sr.auto_created_customer_id) is None
        db.refresh(sr)
        assert sr.status == "undone"
        assert sr.invoice_id is None


def test_duplicate_detection_blocks_auto_create(monkeypatch):
    _reset_db()
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setattr(
        "app.services.bill_extractor.litellm.completion",
        lambda **_kw: _mock_llm_response(_good_payload(bill_no="DUP-777")),
    )

    with SessionLocal() as db:
        user = User(name="Owner", email="dup@example.com", password_hash="x", business_name="My Shop")
        db.add(user)
        db.commit()
        db.refresh(user)

        raw1 = _make_bill_png("DUP_ONE")
        out1 = process_scanned_bill(
            db, user, raw_bytes=raw1, filename="dup1.png", content_type="image/png", allow_llm_in_tests=True
        )
        assert out1["outcome"] == "auto_created"

        # Different image bytes, same party + bill_no + total -> duplicate blocks auto-create!
        raw2 = _make_bill_png("DUP_TWO_REPHOTO")
        out2 = process_scanned_bill(
            db, user, raw_bytes=raw2, filename="dup2.png", content_type="image/png", allow_llm_in_tests=True
        )
        assert out2["outcome"] == "needs_review"
        assert out2["duplicate_invoice"] is not None
        assert out2["duplicate_invoice"].id == out1["invoice"].id
        assert any("duplicate" in r.lower() for r in out2["blocking_reasons"])


def test_direction_detection_and_one_click_toggle():
    user = User(name="Aarav", email="a@example.com", password_hash="x", business_name="Aarav Enterprises", gst_number="27AABCA1234F1Z5")
    sales_res = BillExtractionResult(
        party_name="Aarav Enterprises",
        gstin="27AABCA1234F1Z5",
        buyer_name="Mehta Tech Solutions",
        buyer_gstin="27AACMM9812K1Z9",
    )
    d, cp, cp_gst = detect_bill_direction(sales_res, user)
    assert d == "sales" and cp == "Mehta Tech Solutions" and cp_gst == "27AACMM9812K1Z9"

    purch_res = BillExtractionResult(
        party_name="Patel Hardware",
        gstin="24AABPP7410D1Z2",
        buyer_name="Aarav Enterprises",
        buyer_gstin="27AABCA1234F1Z5",
    )
    d2, cp2, _ = detect_bill_direction(purch_res, user)
    assert d2 == "purchase" and cp2 == "Patel Hardware"

    # Toggle via route
    _reset_db()
    app = create_app()
    with TestClient(app) as client:
        sp = client.get("/signup")
        client.post(
            "/signup",
            data={"csrf_token": _csrf(sp.text), "name": "Toggle User", "email": "tog@example.com", "password": "password123"},
            follow_redirects=True,
        )
        with SessionLocal() as db:
            u = db.scalar(select(User).where(User.email == "tog@example.com"))
            c = Customer(user_id=u.id, name="Buyer Co")
            db.add(c)
            db.flush()
            inv = Invoice(user_id=u.id, customer_id=c.id, invoice_number="TOG-1", is_draft=True, direction="purchase")
            db.add(inv)
            db.commit()
            inv_id = inv.id

        det = client.get(f"/invoices/{inv_id}")
        assert "Purchase (Received)" in det.text
        toggled = client.post(f"/invoices/{inv_id}/toggle-direction", data={"csrf_token": _csrf(det.text)}, follow_redirects=True)
        assert "Sales (Issued)" in toggled.text


def test_image_hash_cache_avoids_second_model_call(monkeypatch):
    _reset_db()
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    calls = {"n": 0}

    def _fake(**_kw):
        calls["n"] += 1
        return _mock_llm_response(_good_payload(bill_no="CACHE-1"))

    monkeypatch.setattr("app.services.bill_extractor.litellm.completion", _fake)

    with SessionLocal() as db:
        user = User(name="Cache User", email="cache@example.com", password_hash="x")
        db.add(user)
        db.commit()
        db.refresh(user)

        raw = _make_bill_png("CACHE_IMG")
        r1 = extract_bill(raw, allow_cloud=True, allow_llm_in_tests=True, db=db, user_id=user.id)
        db.commit()
        assert calls["n"] == 1 and r1.cache_hit is False

        r2 = extract_bill(raw, allow_cloud=True, allow_llm_in_tests=True, db=db, user_id=user.id)
        assert calls["n"] == 1  # second call skipped!
        assert r2.cache_hit is True
        assert r2.bill_number == "CACHE-1"
        assert db.query(ScanExtractionCache).count() == 1


def test_three_step_fallback_chain_primary_secondary_tesseract(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("LITELLM_VISION_MODEL", "model-primary")
    monkeypatch.setenv("LITELLM_VISION_FALLBACK", "model-secondary")
    tried: list[str] = []

    def _secondary_wins(**kw):
        tried.append(kw["model"])
        if kw["model"] == "model-primary":
            raise RuntimeError("primary down")
        return _mock_llm_response(_good_payload(bill_no="SEC-2"))

    monkeypatch.setattr("app.services.bill_extractor.litellm.completion", _secondary_wins)
    res = extract_bill(_make_bill_png("FB1"), allow_cloud=True, allow_llm_in_tests=True, sleep_fn=lambda _s: None)
    assert list(dict.fromkeys(tried)) == ["model-primary", "model-secondary"]
    assert res.extractor_used == "vision_llm"
    assert res.model_used == "model-secondary"

    # Both fail -> falls back to Tesseract
    tried.clear()
    def _both_fail(**kw):
        tried.append(kw["model"])
        raise RuntimeError("boom")

    monkeypatch.setattr("app.services.bill_extractor.litellm.completion", _both_fail)
    res2 = extract_bill(
        _make_bill_png("FB2"),
        allow_cloud=True,
        allow_llm_in_tests=True,
        sleep_fn=lambda _s: None,
        ocr_fn=lambda _b: "Sharma Store\nInvoice No: TESS-9\nRice 1 x 100.00\nGrand Total: 100.00",
    )
    assert list(dict.fromkeys(tried)) == ["model-primary", "model-secondary"]
    assert res2.extractor_used == "tesseract_fallback"
    assert res2.bill_number == "TESS-9"
    assert any("reduced" in w.lower() for w in res2.warnings)


def test_batch_queue_statuses_progress_and_429_backoff(monkeypatch):
    _reset_db()
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    sleeps: list[float] = []
    attempts = {"rl": 0}

    def _fake_completion(**kw):
        # First bill hits 429 once, then succeeds; second bill returns low-confidence for review
        attempts["rl"] += 1
        if attempts["rl"] == 1:
            raise RuntimeError("RateLimitError: 429 rate_limit_exceeded. Please try again in 3.5s")
        if attempts["rl"] == 2:
            return _mock_llm_response(_good_payload(bill_no="BATCH-1"))
        low = _good_payload(bill_no="BATCH-2")
        low["field_confidence"]["total"] = 0.40
        return _mock_llm_response(low)

    monkeypatch.setattr("app.services.bill_extractor.litellm.completion", _fake_completion)

    with SessionLocal() as db:
        user = User(name="Batch User", email="batch@example.com", password_hash="x")
        db.add(user)
        db.commit()
        db.refresh(user)
        uid = user.id

    staged = [
        ("ok_bill.png", "image/png", _make_bill_png("B1")),
        ("review_bill.png", "image/png", _make_bill_png("B2")),
        ("corrupt.png", "image/png", b"not-an-image"),
    ]
    job = create_batch_job(uid, staged)
    process_batch_job(
        job.job_id,
        db_factory=SessionLocal,
        sleep_fn=sleeps.append,
        inter_item_delay=2.0,
        allow_llm_in_tests=True,
    )
    assert job.done is True
    assert job.completed == 3
    assert job.total == 3
    assert job.items[0].status == "created"
    assert job.items[1].status == "needs_review"
    assert job.items[2].status == "failed"
    # Backed off on 429 (~5.0s = 3.5 + 1.5) and paced between cloud items (2.0s)
    assert any(s >= 4.0 for s in sleeps)
    assert 2.0 in sleeps


def test_inclusive_gst_zero_printed_tax_clears_line_gst_and_reconciles(monkeypatch):
    # Direct unit test: tax=0, line amounts sum to total=458, one line mistakenly carries gst_percent=18
    res = BillExtractionResult(
        party_name="Demo Telecom Prepaid",
        bill_number="TXN-INCL-001",
        issue_date="2026-11-15",
        line_items=[
            ExtractedLineItem(description="Mobile Recharge", qty=1, rate=455.0, gst_percent=0.0, amount=455.0, confidence=0.95),
            ExtractedLineItem(description="Platform fee (inclusive of GST)", qty=1, rate=3.0, gst_percent=18.0, amount=3.0, confidence=0.95),
        ],
        subtotal=458.0,
        tax=0.0,
        discount=0.0,
        total=458.0,
        field_confidence={"party_name": 0.92, "issue_date": 0.95, "line_items": 0.95, "total": 0.95},
    )
    reconcile_totals(res)
    assert res.totals_reconciled is True
    assert all(it.gst_percent == 0.0 for it in res.line_items)
    assert compute_saved_invoice_total_paise(res) == (45800, 0, 45800)

    # End-to-end via process_scanned_bill
    _reset_db()
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    payload = {
        "party_name": "Demo Telecom Prepaid",
        "gstin": "",
        "phone": "",
        "buyer_phone": "9000012345",
        "address": "",
        "buyer_name": "",
        "buyer_gstin": "",
        "bill_number": "TXN-INCL-002",
        "issue_date": "2026-11-15",
        "due_date": None,
        "line_items": [
            {"description": "Mobile Recharge", "qty": 1.0, "rate": 455.0, "gst_percent": 0.0, "amount": 455.0, "confidence": 0.95},
            {"description": "Platform fee", "qty": 1.0, "rate": 3.0, "gst_percent": 18.0, "amount": 3.0, "confidence": 0.95},
        ],
        "subtotal": 458.0,
        "tax": 0.0,
        "discount": 0.0,
        "total": 458.0,
        "field_confidence": {
            "party_name": 0.92, "gstin": 0.0, "phone": 0.0, "address": 0.0,
            "bill_number": 0.95, "issue_date": 0.95, "due_date": 0.0, "line_items": 0.95, "total": 0.95,
        },
    }
    monkeypatch.setattr("app.services.bill_extractor.litellm.completion", lambda **_kw: _mock_llm_response(payload))

    with SessionLocal() as db:
        user = User(name="Owner", email="incl@example.com", password_hash="x", business_name="My Shop")
        db.add(user)
        db.commit()
        db.refresh(user)

        out = process_scanned_bill(
            db, user, raw_bytes=_make_bill_png("INCL_GST"), filename="incl.png", content_type="image/png", allow_llm_in_tests=True
        )
        assert out["outcome"] == "auto_created"
        inv = out["invoice"]
        assert inv.is_draft is True
        assert inv.subtotal_paise == 45800
        assert inv.tax_paise == 0
        assert inv.total_paise == 45800


def test_safety_gate_blocks_when_saved_invoice_total_differs_from_scanned_total(monkeypatch):
    # Case A: Reconciled extraction with tax=180 & total=1180, but line item has gst_percent=0.0 (saved total = 1000)
    res_a = BillExtractionResult(
        party_name="Tax Gap Store",
        bill_number="GAP-1",
        issue_date="2026-11-15",
        line_items=[
            ExtractedLineItem(description="Widget", qty=1, rate=1000.0, gst_percent=0.0, amount=1000.0, confidence=0.95),
        ],
        subtotal=1000.0,
        tax=180.0,
        discount=0.0,
        total=1180.0,
        totals_reconciled=True,
        field_confidence={"party_name": 0.95, "issue_date": 0.95, "line_items": 0.95, "total": 0.95},
    )
    ok_a, reasons_a, unc_a = evaluate_auto_create(res_a, threshold=0.80)
    assert ok_a is False
    assert unc_a["total"] is True and unc_a["line_items"] is True
    assert any("saved invoice total" in r.lower() and "scanned total" in r.lower() for r in reasons_a)

    # Case B: Scanned total 458.00 with un-normalized line gst_percent=18 on 3.00 -> saved 458.54 != 458.00
    res_b = BillExtractionResult(
        party_name="Fee Gap Telecom",
        bill_number="GAP-2",
        issue_date="2026-11-15",
        line_items=[
            ExtractedLineItem(description="Recharge", qty=1, rate=455.0, gst_percent=0.0, amount=455.0, confidence=0.95),
            ExtractedLineItem(description="Platform fee", qty=1, rate=3.0, gst_percent=18.0, amount=3.0, confidence=0.95),
        ],
        subtotal=458.0,
        tax=0.0,
        discount=0.0,
        total=458.0,
        totals_reconciled=True,
        field_confidence={"party_name": 0.95, "issue_date": 0.95, "line_items": 0.95, "total": 0.95},
    )
    ok_b, reasons_b, _unc_b = evaluate_auto_create(res_b, threshold=0.80)
    assert ok_b is False
    assert any("458.54" in r and "458.00" in r for r in reasons_b)

    # Case C: End-to-end process_scanned_bill blocks auto-create when line gst_percent=0 disagrees with tax=180
    _reset_db()
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    gap_payload = _good_payload(bill_no="GAP-3", subtotal=1000.0, tax=180.0, total=1180.0)
    gap_payload["line_items"][0]["gst_percent"] = 0.0
    monkeypatch.setattr("app.services.bill_extractor.litellm.completion", lambda **_kw: _mock_llm_response(gap_payload))

    with SessionLocal() as db:
        user = User(name="Owner", email="gap@example.com", password_hash="x", business_name="My Shop")
        db.add(user)
        db.commit()
        db.refresh(user)

        out = process_scanned_bill(
            db, user, raw_bytes=_make_bill_png("GAP_E2E"), filename="gap.png", content_type="image/png", allow_llm_in_tests=True
        )
        assert out["outcome"] == "needs_review"
        assert out["invoice"] is None
        assert any("saved invoice total" in r.lower() for r in out["blocking_reasons"])


def test_recharge_receipt_does_not_save_recharged_mobile_as_vendor_phone(monkeypatch):
    _reset_db()
    monkeypatch.setenv("GROQ_API_KEY", "test-key")

    # Case A: LLM mistakenly puts recharged mobile (dummy 9000012345) into `phone`
    recharge_payload = {
        "party_name": "Demo Telecom Prepaid",
        "gstin": "",
        "phone": "9000012345",
        "buyer_phone": "",
        "address": "",
        "buyer_name": "",
        "buyer_gstin": "",
        "bill_number": "RCH-101",
        "issue_date": "2026-11-15",
        "due_date": None,
        "line_items": [
            {"description": "Mobile Recharge", "qty": 1.0, "rate": 455.0, "gst_percent": 0.0, "amount": 455.0, "confidence": 0.95},
            {"description": "Platform fee", "qty": 1.0, "rate": 3.0, "gst_percent": 0.0, "amount": 3.0, "confidence": 0.95},
        ],
        "subtotal": 458.0,
        "tax": 0.0,
        "discount": 0.0,
        "total": 458.0,
        "field_confidence": {
            "party_name": 0.92, "gstin": 0.0, "phone": 0.90, "address": 0.0,
            "bill_number": 0.95, "issue_date": 0.95, "due_date": 0.0, "line_items": 0.95, "total": 0.95,
        },
    }
    monkeypatch.setattr("app.services.bill_extractor.litellm.completion", lambda **_kw: _mock_llm_response(recharge_payload))

    with SessionLocal() as db:
        user = User(name="Owner", email="rch@example.com", password_hash="x", business_name="My Shop")
        db.add(user)
        db.commit()
        db.refresh(user)

        out_a = process_scanned_bill(
            db, user, raw_bytes=_make_bill_png("RCH_A"), filename="rch_a.png", content_type="image/png", allow_llm_in_tests=True
        )
        assert out_a["outcome"] == "auto_created"
        assert out_a["result"].phone == ""
        assert out_a["result"].buyer_phone == "9000012345"
        assert out_a["matched_customer"].phone is None

        # Case B: LLM correctly places recharged mobile in buyer_phone and leaves phone empty
        recharge_payload_b = dict(recharge_payload, bill_number="RCH-102", phone="", buyer_phone="9000012345")
        monkeypatch.setattr("app.services.bill_extractor.litellm.completion", lambda **_kw: _mock_llm_response(recharge_payload_b))
        out_b = process_scanned_bill(
            db, user, raw_bytes=_make_bill_png("RCH_B"), filename="rch_b.png", content_type="image/png", allow_llm_in_tests=True
        )
        assert out_b["outcome"] == "auto_created"
        assert out_b["matched_customer"].phone is None

        # Case C: Regular vendor invoice keeps vendor phone (dummy 9000099999)
        vendor_payload = _good_payload(party="Sharma Kirana Store", bill_no="SK-900")
        vendor_payload["phone"] = "9000099999"
        monkeypatch.setattr("app.services.bill_extractor.litellm.completion", lambda **_kw: _mock_llm_response(vendor_payload))
        out_c = process_scanned_bill(
            db, user, raw_bytes=_make_bill_png("VEND_C"), filename="vend_c.png", content_type="image/png", allow_llm_in_tests=True
        )
        assert out_c["outcome"] == "auto_created"
        assert out_c["result"].phone == "9000099999"
        assert out_c["matched_customer"].phone == "9000099999"

    # Direct unit test: matching phone & buyer_phone clears vendor phone
    dup_phone = sanitize_vendor_phone(
        BillExtractionResult(party_name="Any Vendor", phone="+91 9000012345", buyer_phone="9000012345")
    )
    assert dup_phone.phone == ""


def test_cgst_sgst_slab_tax_and_printed_round_off_exact_total_and_ui_pdf(monkeypatch):
    _reset_db()
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    payload = {
        "party_name": "Demo General Stores",
        "gstin": "29ABCDE1234F1Z5",
        "phone": "080-5550-0100",
        "buyer_phone": "",
        "address": "12 Market Road, Mysuru",
        "buyer_name": "Demo Buyer",
        "buyer_gstin": "",
        "bill_number": "DGS/2026/0148",
        "issue_date": "2026-12-29",
        "due_date": None,
        "line_items": [
            {"description": "A4 Notebook", "qty": 2.0, "rate": 55.0, "gst_percent": 12.0, "amount": 110.0, "confidence": 0.98},
            {"description": "Ball Pen (Blue)", "qty": 3.0, "rate": 10.0, "gst_percent": 12.0, "amount": 30.0, "confidence": 0.98},
            {"description": "USB Cable", "qty": 1.0, "rate": 180.0, "gst_percent": 18.0, "amount": 180.0, "confidence": 0.98},
            {"description": "Tea Pack 250 g", "qty": 1.0, "rate": 145.0, "gst_percent": 5.0, "amount": 145.0, "confidence": 0.98},
        ],
        "subtotal": 465.0,
        "tax": 56.44,
        "discount": 20.0,
        "round_off": -0.44,
        "total": 501.0,
        "field_confidence": {
            "party_name": 0.98, "gstin": 0.98, "phone": 0.98, "address": 0.98,
            "bill_number": 0.98, "issue_date": 0.98, "due_date": 0.0,
            "line_items": 0.98, "tax": 0.98, "total": 0.98,
        },
    }
    monkeypatch.setattr("app.services.bill_extractor.litellm.completion", lambda **_kw: _mock_llm_response(payload))

    res = reconcile_totals(BillExtractionResult.model_validate(payload))
    assert res.totals_reconciled is True
    assert compute_saved_invoice_total_paise(res) == (46500, 5644, 50100)

    app = create_app()
    with TestClient(app) as client:
        sp = client.get("/signup")
        client.post(
            "/signup",
            data={"csrf_token": _csrf(sp.text), "name": "RO User", "email": "ro@example.com", "password": "password123"},
            follow_redirects=True,
        )
        with SessionLocal() as db:
            u = db.scalar(select(User).where(User.email == "ro@example.com"))
            out = process_scanned_bill(
                db, u, raw_bytes=_make_bill_png("RO_EXACT"), filename="ro.png", content_type="image/png", allow_llm_in_tests=True
            )
            assert out["outcome"] == "auto_created"
            inv = out["invoice"]
            assert inv.is_draft is True
            assert inv.subtotal_paise == 46500
            assert inv.tax_paise == 5644
            assert inv.discount_paise == 2000
            assert inv.round_off_paise == -44
            assert inv.total_paise == 50100
            inv_id = inv.id
            cust_id = inv.customer_id

        det = client.get(f"/invoices/{inv_id}")
        assert det.status_code == 200
        assert "Round-off" in det.text
        assert "-₹0.44" in det.text
        assert "₹501.00" in det.text

        edit_page = client.get(f"/invoices/{inv_id}/edit")
        assert edit_page.status_code == 200
        assert 'name="round_off_rupees"' in edit_page.text
        assert "-0.44" in edit_page.text

        pdf_resp = client.get(f"/invoices/{inv_id}/pdf")
        assert pdf_resp.status_code == 200
        assert pdf_resp.content.startswith(b"%PDF-")

        # Update round-off to +0.30 via edit screen
        upd = client.post(
            f"/invoices/{inv_id}/edit",
            data={
                "csrf_token": _csrf(edit_page.text),
                "customer_id": str(cust_id),
                "invoice_number": "DGS/2026/0148",
                "issue_date": "2026-12-29",
                "due_date": "2027-01-13",
                "discount_rupees": "20.00",
                "round_off_rupees": "0.30",
                "item_description": ["A4 Notebook", "Ball Pen (Blue)", "USB Cable", "Tea Pack 250 g"],
                "item_quantity": ["2", "3", "1", "1"],
                "item_price": ["55.00", "10.00", "180.00", "145.00"],
                "item_tax": ["12", "12", "18", "5"],
                "item_category": ["Other", "Other", "Equipment", "Other"],
                "action": "draft",
            },
            follow_redirects=True,
        )
        assert upd.status_code == 200
        assert "+₹0.30" in upd.text
        with SessionLocal() as db:
            inv2 = db.get(Invoice, inv_id)
            assert inv2.round_off_paise == 30
            assert inv2.total_paise == 50174


def test_round_off_never_derived_and_limited_to_one_rupee():
    # Missing printed round-off: must NOT derive -0.44 to force 501.44 -> 501.00
    no_ro = BillExtractionResult(
        party_name="Demo Store",
        bill_number="NORO-1",
        issue_date="2026-12-29",
        line_items=[
            ExtractedLineItem(description="A4 Notebook", qty=2, rate=55.0, gst_percent=12.0, amount=110.0, confidence=0.98),
            ExtractedLineItem(description="Ball Pen", qty=3, rate=10.0, gst_percent=12.0, amount=30.0, confidence=0.98),
            ExtractedLineItem(description="USB Cable", qty=1, rate=180.0, gst_percent=18.0, amount=180.0, confidence=0.98),
            ExtractedLineItem(description="Tea Pack", qty=1, rate=145.0, gst_percent=5.0, amount=145.0, confidence=0.98),
        ],
        subtotal=465.0,
        tax=56.44,
        discount=20.0,
        round_off=None,
        total=501.0,
        field_confidence={"party_name": 0.98, "issue_date": 0.98, "line_items": 0.98, "tax": 0.98, "total": 0.98},
    )
    reconcile_totals(no_ro)
    assert no_ro.round_off is None
    ok, reasons, _unc = evaluate_auto_create(no_ro, threshold=0.80)
    assert ok is False
    assert any("501.44" in r and "501.00" in r for r in reasons)

    # Exceeds ±₹1.00 limit: rejected by both reconcile_totals and evaluate_auto_create
    big_ro = BillExtractionResult(
        party_name="Big Round Store",
        bill_number="BIGRO-1",
        issue_date="2026-12-29",
        line_items=[
            ExtractedLineItem(description="Item", qty=1, rate=100.0, gst_percent=0.0, amount=100.0, confidence=0.98),
        ],
        subtotal=100.0,
        tax=0.0,
        round_off=-1.50,
        total=98.50,
        field_confidence={"party_name": 0.98, "issue_date": 0.98, "line_items": 0.98, "tax": 0.98, "total": 0.98},
    )
    reconcile_totals(big_ro)
    assert big_ro.totals_reconciled is False
    assert "±₹1.00" in big_ro.totals_mismatch_note
    ok2, reasons2, _unc2 = evaluate_auto_create(big_ro, threshold=0.80)
    assert ok2 is False
    assert any("±₹1.00" in r for r in reasons2)

    # Parser clamps strictly to [-100, 100]
    assert parse_signed_round_off_to_paise("-1.50") == -100
    assert parse_signed_round_off_to_paise("+2.75") == 100
    assert parse_signed_round_off_to_paise("-0.44") == -44
    assert parse_signed_round_off_to_paise("0.30") == 30
    assert parse_signed_round_off_to_paise("") == 0


def test_printed_tax_mismatch_flags_tax_field_without_silently_correcting(monkeypatch):
    bad_tax = BillExtractionResult(
        party_name="Demo General Stores",
        bill_number="TAX-BAD-1",
        issue_date="2026-12-29",
        line_items=[
            ExtractedLineItem(description="A4 Notebook", qty=2, rate=55.0, gst_percent=12.0, amount=110.0, confidence=0.98),
            ExtractedLineItem(description="Ball Pen", qty=3, rate=10.0, gst_percent=12.0, amount=30.0, confidence=0.98),
            ExtractedLineItem(description="USB Cable", qty=1, rate=180.0, gst_percent=18.0, amount=180.0, confidence=0.98),
            ExtractedLineItem(description="Tea Pack", qty=1, rate=145.0, gst_percent=5.0, amount=145.0, confidence=0.98),
        ],
        subtotal=465.0,
        tax=80.44,
        discount=20.0,
        round_off=-0.44,
        total=501.0,
        field_confidence={"party_name": 0.98, "issue_date": 0.98, "line_items": 0.98, "tax": 0.98, "total": 0.98},
    )
    reconcile_totals(bad_tax)
    assert bad_tax.tax == 80.44  # NEVER silently overwritten!
    assert bad_tax.totals_reconciled is False
    assert bad_tax.field_confidence["tax"] <= 0.35
    assert "Tax mismatch" in bad_tax.totals_mismatch_note

    ok, reasons, unc = evaluate_auto_create(bad_tax, threshold=0.80)
    assert ok is False
    assert unc["tax"] is True
    assert any("tax mismatch" in r.lower() for r in reasons)

    # End-to-end via process_scanned_bill
    _reset_db()
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    bad_payload = {
        "party_name": "Demo General Stores",
        "gstin": "29ABCDE1234F1Z5",
        "phone": "080-5550-0100",
        "buyer_phone": "",
        "address": "Mysuru",
        "buyer_name": "",
        "buyer_gstin": "",
        "bill_number": "TAX-BAD-2",
        "issue_date": "2026-12-29",
        "due_date": None,
        "line_items": [
            {"description": "A4 Notebook", "qty": 2.0, "rate": 55.0, "gst_percent": 12.0, "amount": 110.0, "confidence": 0.98},
            {"description": "Ball Pen", "qty": 3.0, "rate": 10.0, "gst_percent": 12.0, "amount": 30.0, "confidence": 0.98},
            {"description": "USB Cable", "qty": 1.0, "rate": 180.0, "gst_percent": 18.0, "amount": 180.0, "confidence": 0.98},
            {"description": "Tea Pack", "qty": 1.0, "rate": 145.0, "gst_percent": 5.0, "amount": 145.0, "confidence": 0.98},
        ],
        "subtotal": 465.0,
        "tax": 80.44,
        "discount": 20.0,
        "round_off": -0.44,
        "total": 501.0,
        "field_confidence": {
            "party_name": 0.98, "gstin": 0.98, "phone": 0.98, "address": 0.98,
            "bill_number": 0.98, "issue_date": 0.98, "due_date": 0.0,
            "line_items": 0.98, "tax": 0.98, "total": 0.98,
        },
    }
    monkeypatch.setattr("app.services.bill_extractor.litellm.completion", lambda **_kw: _mock_llm_response(bad_payload))
    with SessionLocal() as db:
        user = User(name="Owner", email="taxbad@example.com", password_hash="x")
        db.add(user)
        db.commit()
        db.refresh(user)
        out = process_scanned_bill(
            db, user, raw_bytes=_make_bill_png("TAX_BAD"), filename="bad.png", content_type="image/png", allow_llm_in_tests=True
        )
        assert out["outcome"] == "needs_review"
        assert out["invoice"] is None
        assert out["result"].tax == 80.44
        assert out["uncertain_fields"]["tax"] is True
