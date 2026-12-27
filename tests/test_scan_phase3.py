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
)
from app.services.scan_automation import (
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
        assert Path(sr.stored_path).is_file()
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
