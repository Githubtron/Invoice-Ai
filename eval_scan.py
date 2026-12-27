"""Evaluate InvoiceAI Scan Bill extraction paths against ground-truth bill datasets.

Usage:
    python eval_scan.py                 # runs both Vision LLM (if configured) and Tesseract fallback
    python eval_scan.py --fallback-only # skips cloud Vision LLM calls
    python eval_scan.py --llm-only      # skips local Tesseract fallback calls
"""

import argparse
import json
import os
import re
import sys
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

from app.services.bill_extractor import (
    BillExtractionResult,
    extract_bill_with_fallback,
    extract_bill_with_vision_llm,
    is_vision_llm_configured,
)
from app.services.customer_matcher import name_similarity, normalize_gstin
from app.services.ocr_service import load_document_pages

SAMPLES_ROOT = ROOT / "tests" / "scan_samples"
BASELINE_PATH = SAMPLES_ROOT / "baseline_phase1.json"


def _norm_inv(val: str | None) -> str:
    if not val:
        return ""
    return re.sub(r"[^A-Z0-9]", "", val.upper())


def _match_party(pred: str, gt: str) -> bool:
    if not gt:
        return not pred
    if not pred:
        return False
    return name_similarity(pred, gt) >= 0.80


def _match_gstin(pred: str, gt: str) -> bool:
    if not gt:
        return True  # not applicable when absent in GT
    return normalize_gstin(pred) == normalize_gstin(gt)


def _match_inv_num(pred: str, gt: str) -> bool:
    if not gt:
        return not pred
    if not pred:
        return False
    np_, ng_ = _norm_inv(pred), _norm_inv(gt)
    if np_ == ng_:
        return True
    return SequenceMatcher(None, np_, ng_).ratio() >= 0.90


def _match_date(pred: str | None, gt: str) -> bool:
    if not gt:
        return True
    return (pred or "").strip() == gt.strip()


def _match_total(pred: float | None, gt: float | None) -> bool:
    if gt is None:
        return True
    if pred is None:
        return False
    return abs(float(pred) - float(gt)) <= 1.0


def _line_item_score(pred_items: list[dict], gt_items: list[dict]) -> tuple[int, int]:
    """Return (matched_gt_items, total_gt_items) checking description similarity + rate/qty match."""
    if not gt_items:
        return (0, 0)
    used: set[int] = set()
    matched = 0
    for gi in gt_items:
        g_desc = gi.get("description", "")
        g_qty = float(gi.get("qty", gi.get("quantity", 1.0)))
        g_rate = float(gi.get("rate", gi.get("unit_price", 0.0)))
        for idx, pi in enumerate(pred_items):
            if idx in used:
                continue
            p_desc = pi.get("description", "")
            p_qty = float(pi.get("qty", pi.get("quantity", 0.0)))
            p_rate = float(pi.get("rate", pi.get("unit_price", 0.0)))
            desc_ok = SequenceMatcher(None, p_desc.lower(), g_desc.lower()).ratio() >= 0.72
            qty_ok = abs(p_qty - g_qty) <= 0.05
            rate_ok = abs(p_rate - g_rate) <= max(1.0, 0.01 * g_rate)
            if desc_ok and qty_ok and rate_ok:
                used.add(idx)
                matched += 1
                break
    return matched, len(gt_items)


def _score_record(pred: dict[str, Any], gt: dict[str, Any]) -> dict[str, Any]:
    it_hit, it_tot = _line_item_score(pred.get("items", []), gt.get("items", []))
    return {
        "party_name": _match_party(pred.get("party_name", ""), gt.get("party_name", "")),
        "gstin_applicable": bool(gt.get("gstin")),
        "gstin": _match_gstin(pred.get("gstin", ""), gt.get("gstin", "")),
        "invoice_number": _match_inv_num(pred.get("bill_number", ""), gt.get("invoice_number", "")),
        "issue_date": _match_date(pred.get("issue_date", ""), gt.get("issue_date", "")),
        "total": _match_total(pred.get("total"), gt.get("total")),
        "items_matched": it_hit,
        "items_total": it_tot,
        "totals_reconciled": bool(pred.get("totals_reconciled", False)),
        "latency_ms": float(pred.get("latency_ms", 0.0)),
        "error": pred.get("error"),
    }


def _aggregate(scores: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(scores)
    if n == 0:
        return {}
    gstin_scores = [s for s in scores if s["gstin_applicable"]]
    it_matched = sum(s["items_matched"] for s in scores)
    it_total = sum(s["items_total"] for s in scores)
    return {
        "n": n,
        "party_name": (sum(s["party_name"] for s in scores), n),
        "gstin": (sum(s["gstin"] for s in gstin_scores), len(gstin_scores)),
        "invoice_number": (sum(s["invoice_number"] for s in scores), n),
        "issue_date": (sum(s["issue_date"] for s in scores), n),
        "line_items": (it_matched, it_total),
        "total": (sum(s["total"] for s in scores), n),
        "totals_reconciled": (sum(s["totals_reconciled"] for s in scores), n),
        "avg_ms": round(sum(s["latency_ms"] for s in scores) / n, 1),
    }


def _fmt_ratio(pair: tuple[int, int] | None) -> str:
    if not pair or pair[1] == 0:
        return "N/A"
    hit, tot = pair
    return f"{hit}/{tot} ({(hit / tot) * 100:.1f}%)"


def _load_samples() -> list[tuple[str, Path, dict]]:
    samples: list[tuple[str, Path, dict]] = []
    for subset in ("synthetic", "real"):
        sub_dir = SAMPLES_ROOT / subset
        gt_file = sub_dir / "ground_truth.json"
        if not gt_file.is_file():
            continue
        gt_list = json.loads(gt_file.read_text(encoding="utf-8"))
        for gt in gt_list:
            fp = sub_dir / gt["file"]
            if fp.is_file():
                samples.append((subset, fp, gt))
    return samples


def _load_phase1_baseline(valid_files: set[str]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not BASELINE_PATH.is_file():
        return {}, []
    data = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    scores = []
    rows = []
    for b in data.get("bills", []):
        if b["file"] not in valid_files:
            continue
        p = b["parsed"]
        pred = {
            "party_name": p.get("vendor", ""),
            "gstin": "",  # Phase 1 did not extract GSTIN
            "bill_number": p.get("invoice_number", ""),
            "issue_date": p.get("issue_date", ""),
            "total": (p.get("total_paise", 0) / 100.0) if p.get("total_paise") else None,
            "items": [
                {
                    "description": it.get("description", ""),
                    "qty": it.get("quantity", 0),
                    "rate": float(it.get("unit_price", 0) or 0),
                }
                for it in p.get("items", [])
            ],
            "totals_reconciled": False,
            "latency_ms": b.get("ocr_ms", 0.0),
        }
        sc = _score_record(pred, b["ground_truth"])
        sc["file"] = b["file"]
        scores.append(sc)
        rows.append({"file": b["file"], "pred": pred, "score": sc})
    return _aggregate(scores), rows


def _result_to_pred(res: BillExtractionResult) -> dict[str, Any]:
    return {
        "party_name": res.party_name,
        "gstin": res.gstin,
        "bill_number": res.bill_number,
        "issue_date": res.issue_date or "",
        "total": res.total,
        "items": [
            {"description": it.description, "qty": it.qty, "rate": it.rate, "amount": it.amount}
            for it in res.line_items
        ],
        "totals_reconciled": res.totals_reconciled,
        "latency_ms": res.latency_ms,
        "error": None,
        "model_used": res.model_used,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--fallback-only", action="store_true")
    parser.add_argument("--llm-only", action="store_true")
    args = parser.parse_args()

    samples = _load_samples()
    if not samples:
        print("No sample bills found under tests/scan_samples/.")
        return

    print(f"Discovered {len(samples)} sample bills:")
    for subset, fp, gt in samples:
        print(f"  - [{subset}] {fp.name}: {gt.get('type', '')}")

    syn_files = {fp.name for subset, fp, _ in samples if subset == "synthetic"}
    base_agg, _ = _load_phase1_baseline(syn_files)

    fb_scores, fb_rows = [], []
    llm_scores, llm_rows = [], []

    if not args.llm_only:
        print("\nRunning Tesseract + OpenCV + upgraded regex fallback...")
        for subset, fp, gt in samples:
            raw_bytes = fp.read_bytes()
            try:
                res = extract_bill_with_fallback(raw_bytes, default_tax_rate=18.0)
                pred = _result_to_pred(res)
            except Exception as exc:
                pred = {"error": f"{type(exc).__name__}: {exc}", "items": [], "latency_ms": 0.0}
            sc = _score_record(pred, gt)
            sc["file"] = f"{subset}/{fp.name}"
            fb_scores.append(sc)
            fb_rows.append({"file": f"{subset}/{fp.name}", "pred": pred, "score": sc})

    if not args.fallback_only and is_vision_llm_configured():
        import time as _time
        print("\nRunning Vision LLM extractor via LiteLLM (pacing requests for free-tier TPM limits)...")
        for idx, (subset, fp, gt) in enumerate(samples):
            raw_bytes = fp.read_bytes()
            pred = None
            for attempt in range(3):
                try:
                    pages = load_document_pages(raw_bytes, max_pages=5)
                    res = extract_bill_with_vision_llm(pages, default_tax_rate=18.0)
                    pred = _result_to_pred(res)
                    break
                except Exception as exc:
                    msg = str(exc)
                    m_wait = re.search(r"try again in ([0-9.]+)s", msg, re.IGNORECASE)
                    if ("rate_limit" in msg.lower() or "429" in msg) and attempt < 2:
                        wait_s = min(65.0, float(m_wait.group(1)) + 2.0) if m_wait else 25.0
                        print(f"  [rate limit] waiting {wait_s:.1f}s before retrying {fp.name}...")
                        _time.sleep(wait_s)
                        continue
                    pred = {"error": f"{type(exc).__name__}: {exc}", "items": [], "latency_ms": 0.0}
                    break
            sc = _score_record(pred, gt)
            sc["file"] = f"{subset}/{fp.name}"
            llm_scores.append(sc)
            llm_rows.append({"file": f"{subset}/{fp.name}", "pred": pred, "score": sc})
            if idx < len(samples) - 1:
                _time.sleep(4.0)
    elif not args.fallback_only:
        print("\nSkipping Vision LLM: no GROQ_API_KEY / VISION_API_KEY configured.")

    fb_agg = _aggregate(fb_scores)
    llm_agg = _aggregate(llm_scores)

    # Summary Markdown Table (paste-ready for report)
    print("\n## Scan Bill Evaluation Summary (Before vs After)\n")
    print("| Metric | Phase 1 Baseline (synthetic 6) | Phase 2 Fallback (Tesseract + OpenCV + Regex) | Phase 2 Vision LLM |")
    print("|---|---:|---:|---:|")
    metrics = [
        ("Party Name Accuracy", "party_name"),
        ("GSTIN Accuracy (when present)", "gstin"),
        ("Invoice / Bill # Accuracy", "invoice_number"),
        ("Issue Date Accuracy", "issue_date"),
        ("Line-Item Accuracy (exact desc+qty+rate)", "line_items"),
        ("Grand Total Accuracy (±₹1)", "total"),
        ("Totals Reconciled Rate", "totals_reconciled"),
    ]
    for label, key in metrics:
        b_str = _fmt_ratio(base_agg.get(key)) if base_agg else "N/A"
        f_str = _fmt_ratio(fb_agg.get(key)) if fb_agg else "Skipped"
        l_str = _fmt_ratio(llm_agg.get(key)) if llm_agg else "Skipped"
        print(f"| {label} | {b_str} | {f_str} | {l_str} |")
    b_ms = f"{base_agg['avg_ms']:.0f} ms" if base_agg else "N/A"
    f_ms = f"{fb_agg['avg_ms']:.0f} ms" if fb_agg else "Skipped"
    l_ms = f"{llm_agg['avg_ms']:.0f} ms" if llm_agg else "Skipped"
    print(f"| Avg Time per Bill | {b_ms} | {f_ms} | {l_ms} |")

    # Per-bill breakdown
    for title, rows in (("Phase 2 Fallback — Per-Bill", fb_rows), ("Phase 2 Vision LLM — Per-Bill", llm_rows)):
        if not rows:
            continue
        print(f"\n### {title}\n")
        print("| Bill | Party | GSTIN | Bill # | Date | Items | Total | Reconciled | Time | Notes |")
        print("|---|---|---|---|---|---:|---|---|---:|---|")
        for r in rows:
            s = r["score"]
            p = r["pred"]
            note = p.get("error") or ""
            gst_cell = "N/A" if not s["gstin_applicable"] else ("✓" if s["gstin"] else "✗")
            print(
                f"| `{r['file']}` "
                f"| {'✓' if s['party_name'] else '✗'} "
                f"| {gst_cell} "
                f"| {'✓' if s['invoice_number'] else '✗'} "
                f"| {'✓' if s['issue_date'] else '✗'} "
                f"| {s['items_matched']}/{s['items_total']} "
                f"| {'✓' if s['total'] else '✗'} "
                f"| {'✓' if s['totals_reconciled'] else '✗'} "
                f"| {s['latency_ms']:.0f} ms "
                f"| {note[:60]} |"
            )

    # Save machine-readable JSON
    out_json = SAMPLES_ROOT / "last_eval_results.json"
    out_json.write_text(
        json.dumps(
            {
                "phase1_baseline": base_agg,
                "phase2_fallback": {"summary": fb_agg, "bills": fb_rows},
                "phase2_vision_llm": {"summary": llm_agg, "bills": llm_rows},
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    print(f"\nSaved detailed results to {out_json}")


if __name__ == "__main__":
    main()
